"""What the clients of the cloud services (Mistral, Claude, OpenAI) share.

Each client talks plain HTTP to one account. The account's limits apply to
all worker threads together, and in the HTTP API also to ocrmypdf's worker
processes, so the throttle, the cooldown after a 429 and the backoff live
here once, per client.
"""

from __future__ import annotations

import fcntl
import json
import logging
import random
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any

import httpx

from . import priority, usage

log = logging.getLogger(__name__)

# 529 is Anthropic's "overloaded".
_RETRY_STATUS = {408, 409, 425, 429, 500, 502, 503, 504, 529}
# Still failing after every retry, these say the service is down or busy, not
# that this file is bad. A 500 can be the answer to one unreadable document,
# so it keeps failing the file (as do 409 and 425).
_OUTAGE_STATUS = {408, 429, 502, 503, 504, 529}
# The only answers taken to mean the request was turned away before any work:
# the rate limit and Anthropic's overload (the providers' documentation names
# both as "try again later", but doesn't promise it in so many words). Uploads
# and job creation are repeated only after these. A 500, 502 or 504 can come from a gateway after
# the server created the batch, and a repeat would create (and bill) a second
# one. 503 is left out too: proxies such as Envoy answer 503 when the
# upstream connection dropped before the reply, after it may have acted.
_NOT_PROCESSED_STATUS = {429, 529}

# A longer Retry-After than this is not waited out inside one request.
_MAX_RETRY_AFTER = 120.0
# Retrying these cannot create a second copy on the server: the request never
# reached it. After any other transport error (a read timeout, say) the server
# may have acted already, so uploads and job creation are not repeated.
_NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout)


# How the log and error messages name each provider.
NAMES = {"mistral": "Mistral", "claude": "Claude", "openai": "OpenAI"}


class ApiError(RuntimeError):
    """Raised when the API returns an unusable answer after all retries."""

    def __init__(
        self, message: str, provider: str = "mistral", status: int | None = None, maybe_processed: bool = True
    ) -> None:
        super().__init__(message)
        self.provider = provider
        # The HTTP status of a refused request, if there was one.
        self.status = status
        # False only when the request surely did nothing on the server: never
        # sent, or turned away (a 4xx, the rate limit, overload, a spending
        # limit). Whoever sent a job creation can then forget about it.
        self.maybe_processed = maybe_processed


class ApiUnavailable(ApiError):
    """The service could not be reached or kept failing (network, 5xx, rate limit) for all attempts.

    Not the file's fault: the watcher keeps the file in the inbox and tries
    again later, like for an unreachable Paperless.
    """


class ApiLimitError(ApiError):
    """The account cannot be used right now: spending limit, exhausted quota or a rejected key.

    Retrying the next file would fail the same way, so the watcher pauses
    instead of moving file after file to failed/.
    """


def http_client(base_url: str, **options: Any) -> httpx.Client:
    """An httpx client; with an address httpx can't parse, one whose every request fails.

    Such an address is named in a warning at start (config._http_url). It
    must not end the service, whose other inputs may work: requests fail with
    UnsupportedProtocol, as for an address without http://, and files wait.
    """
    try:
        return httpx.Client(base_url=base_url, **options)
    except httpx.InvalidURL:
        return httpx.Client(**options)


class ApiClient:
    """Throttled, retrying HTTP access to one provider account."""

    # Lower case, as in the settings (`*_TEXT_SOURCE`, `LLM_PROVIDER`).
    provider = "mistral"
    ocr_model = ""
    llm_model = ""

    def __init__(
        self,
        api_base: str,
        headers: dict[str, str],
        timeout: float,
        max_attempts: int,
        max_rps: float,
        rate_file: Path | None,
    ) -> None:
        self._http = http_client(
            api_base,
            timeout=httpx.Timeout(timeout, connect=30.0),
            headers={"Accept": "application/json", **headers},
        )
        self.max_attempts = max_attempts
        # Shared by all worker threads: after a 429 nobody sends until the
        # cooldown is over, instead of each thread hammering the limit alone.
        self._lock = threading.Lock()
        self._cooldown_until = 0.0
        # Account limits are only visible in the provider's console, so the
        # request rate is a setting; 0 disables the throttle.
        self._min_interval = 1.0 / max_rps if max_rps > 0 else 0.0
        self._next_slot = 0.0
        # Shared with other processes (the API's OCR runs in ocrmypdf's
        # workers): they all keep to the same `*_MAX_RPS` through it.
        self._rate_file = rate_file
        # Slots are handed out one at a time, so a scan's request can go
        # ahead of a stack's requests that are already waiting.
        self._slot = threading.Condition()
        self._priority_waiting = 0

    def close(self) -> None:
        self._http.close()

    def is_limit_response(self, response: httpx.Response) -> bool:
        raise NotImplementedError

    @staticmethod
    def usage_of(result: dict[str, Any]) -> dict[str, int]:
        """The counts for usage.record in one answer; empty for answers that carry none (a batch job)."""
        raise NotImplementedError

    def count(self, results: list[Any], model: Any, mode: str = "direct") -> None:
        """Add the usage of answers to the shared counts (usage.py): a batch's in one write."""
        total: Counter[str] = Counter()
        for result in results:
            if isinstance(result, dict):
                total.update(self.usage_of(result))
        if total:
            usage.record(self.provider, model if isinstance(model, str) else "", mode, **total)

    def _error(
        self, kind: type[ApiError], message: str, status: int | None = None, maybe_processed: bool = True
    ) -> ApiError:
        return kind(message, self.provider, status, maybe_processed)

    def _wait_for_cooldown(self) -> None:
        while True:
            with self._lock:
                remaining = self._cooldown_until - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(remaining)
        if self._min_interval:
            first = priority.current()
            with self._slot:
                if first:
                    self._priority_waiting += 1
                try:
                    while True:
                        now = time.monotonic()
                        if now >= self._next_slot and (first or not self._priority_waiting):
                            break
                        self._slot.wait(max(0.01, self._next_slot - now))
                finally:
                    if first:
                        self._priority_waiting -= 1
                self._next_slot = now + self._min_interval
                self._slot.notify_all()
            if self._rate_file is not None:
                self._shared_slot()

    def _shared_slot(self) -> None:
        """Wait for the next request slot of all processes using the rate file."""
        self._rate_file.parent.mkdir(parents=True, exist_ok=True)
        # "a+" creates the file; after truncate(0) appending writes at 0.
        with open(self._rate_file, "a+", encoding="ascii") as handle:
            # Held while waiting: the processes queue up on the lock.
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                handle.seek(0)
                try:
                    slot = float(handle.read().strip() or 0)
                except ValueError:
                    slot = 0.0
                now = time.time()
                # Never longer than one interval: a clock jump or a stale
                # file must not stall every request.
                wait = min(max(0.0, slot - now), self._min_interval)
                if wait:
                    time.sleep(wait)
                handle.seek(0)
                handle.truncate()
                handle.write(f"{time.time() + self._min_interval:.3f}")
                handle.flush()
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

    def _back_off(self, attempt: int, retry_after: str | None, path: str, reason: object) -> None:
        delay = min(60.0, 2.0**attempt) + random.uniform(0, 1)
        if retry_after:
            try:
                delay = max(delay, min(float(retry_after), _MAX_RETRY_AFTER))
            except ValueError:
                pass
        with self._lock:
            self._cooldown_until = max(self._cooldown_until, time.monotonic() + delay)
        log.warning(
            "api retry",
            extra={"provider": self.provider, "path": path, "reason": reason, "attempt": attempt, "delay_s": round(delay, 1)},
        )

    def _request(self, method: str, path: str, *, repeatable: bool = True, **kwargs: Any) -> httpx.Response:
        """Send with retries. `repeatable=False` (uploads, job creation) is not
        repeated after a transport error or an HTTP status that may have
        followed the server acting on it: such a request ends in
        ApiUnavailable, so the file waits and is sent again as a whole later."""
        retry_status = _RETRY_STATUS if repeatable else _NOT_PROCESSED_STATUS
        for attempt in range(1, self.max_attempts + 1):
            self._wait_for_cooldown()
            try:
                response = self._http.request(method, path, **kwargs)
            except httpx.TransportError as exc:
                not_sent = isinstance(exc, _NOT_SENT)
                if attempt == self.max_attempts or not (repeatable or not_sent):
                    raise self._error(
                        ApiUnavailable, f"{path}: transport error: {exc}", maybe_processed=not not_sent
                    ) from exc
                self._back_off(attempt, None, path, type(exc).__name__)
                continue

            code = response.status_code
            if code < 400:
                return response
            # A 5xx may have come after the server acted; Anthropic's 529
            # (overloaded) and every 4xx turned the request away.
            processed = code >= 500 and code not in _NOT_PROCESSED_STATUS

            if self.is_limit_response(response):
                raise self._error(ApiLimitError, f"{path}: HTTP {code}: {response.text[:300]}", maybe_processed=False)

            if code in retry_status and attempt < self.max_attempts:
                self._back_off(attempt, response.headers.get("retry-after"), path, code)
                continue

            # Not repeated only because it may have been acted on: the
            # provider may be having a bad moment, so the file waits.
            if code in _OUTAGE_STATUS or (not repeatable and code in _RETRY_STATUS):
                raise self._error(
                    ApiUnavailable,
                    f"{path}: HTTP {code} after {attempt} attempts: {response.text[:300]}",
                    code,
                    maybe_processed=processed,
                )
            # The error body describes the request problem; it never contains
            # document text, so it is safe to surface.
            raise self._error(ApiError, f"{path}: HTTP {code}: {response.text[:500]}", code, maybe_processed=processed)

        raise self._error(ApiUnavailable, f"{path}: giving up after {self.max_attempts} attempts")

    def _object(self, text: str, path: str, require: str | None = None) -> dict[str, Any]:
        """A successful answer's JSON object, with the string field `require` if given.

        Anything else (an HTML page from a proxy or captive portal in front of
        the server, a cut-off body) says nothing about the file: unavailable,
        so it waits. The body is not quoted, as it may hold document text.
        """
        try:
            body = json.loads(text)
        except ValueError:
            body = None
        if not isinstance(body, dict) or (require and not isinstance(body.get(require), str)):
            kind = "JSON object" if require is None else f"JSON object with {require!r}"
            raise self._error(ApiUnavailable, f"{path}: answer is not a {kind}")
        return body

    def _post(self, path: str, body: dict[str, Any], *, repeatable: bool = True, require: str | None = None) -> dict[str, Any]:
        result = self._object(self._request("POST", path, repeatable=repeatable, json=body).text, path, require)
        # Counted under the model asked for: the name the user set and prices.
        self.count([result], body.get("model"))
        return result


class Providers(dict):
    """The clients in use, by provider name ("mistral", "claude", "openai")."""

    def close(self) -> None:
        for client in self.values():
            client.close()


def pick(backend, provider: str):
    """The client for `provider`; a single client (tests, the API) serves every provider."""
    if isinstance(backend, Providers):
        try:
            return backend[provider]
        except KeyError:
            raise RuntimeError(f"{provider} is needed here, but its API key is not set") from None
    return backend
