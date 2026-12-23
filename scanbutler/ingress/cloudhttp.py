"""HTTP as the cloud folders need it: one request, bounded answers, errors as the ingress names them."""

from __future__ import annotations

import io
import json
import re
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlsplit

import httpx

from . import tls
from .model import TIMEOUT, AuthFailed, ItemError, SourceError, Unavailable

# An error page is only looked at for its reason.
_MAX_ERROR_BYTES = 64 * 2**10
# A server that sends a byte now and then never runs into the timeout.
_MAX_SECONDS = 30 * 60
_MAX_RETRY_AFTER = 24 * 3600.0
_BUSY = {408, 423, 425, 429}


class TooLarge(ItemError):
    """The answer is larger than allowed; the rest of it wasn't read."""


class Failed(Unavailable):
    """An internal error (HTTP 5xx) without a time to come back: may be about this one request only."""


@dataclass(frozen=True)
class Answer:
    status: int
    headers: Mapping[str, str]
    body: bytes

    def json(self) -> dict[str, Any]:
        """The body as a JSON object, {} when it is none."""
        try:
            value = json.loads(self.body)
        except (ValueError, RecursionError):
            return {}
        return value if isinstance(value, dict) else {}


def make_client(ca_pem: str = "", auth: httpx.Auth | None = None, transport: httpx.BaseTransport | None = None) -> httpx.Client:
    """`transport` is for tests."""
    return httpx.Client(
        verify=tls.context(ca_pem),
        auth=auth,
        transport=transport,
        # The login must not travel to wherever a server points.
        follow_redirects=False,
        timeout=httpx.Timeout(TIMEOUT, connect=15.0),
        # Unpacked, a small answer could become a huge one.
        headers={"Accept-Encoding": "identity", "User-Agent": "Documentbutler"},
    )


def send(client: httpx.Client, server: str, method: str, url: str, limit: int, **options: Any) -> Answer:
    """One request. Raises Unavailable when `server` (its name for messages) is
    away or busy, TooLarge above `limit` bytes, SourceError for a redirect;
    every other status is the caller's."""
    started = time.monotonic()
    body = io.BytesIO()
    try:
        with client.stream(method, url, **options) as response:
            failed = not response.is_success
            for chunk in response.iter_bytes(2**16):
                body.write(chunk)
                if failed and body.tell() > _MAX_ERROR_BYTES:
                    break
                if body.tell() > limit:
                    raise TooLarge(f"larger than {limit // 2**20} MB")
                if time.monotonic() - started > _MAX_SECONDS:
                    raise Unavailable(f"{server} sends too slowly")
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        if "CERTIFICATE_VERIFY_FAILED" in str(exc):
            raise Unavailable(f"{server}'s certificate can't be verified: {exc}") from None
        raise Unavailable(f"{server} can't be reached: {type(exc).__name__}: {exc}") from None
    finally:
        # Every request logs in by itself; a session would only be one more thing to go stale.
        client.cookies.clear()
    if 300 <= response.status_code < 400:
        raise SourceError(f"{server} redirects{_target(response)} (HTTP {response.status_code}); enter the address it redirects to")
    if response.status_code in _BUSY or response.status_code >= 500:
        wait = retry_after(response.headers)
        kind = Failed if response.status_code >= 500 and wait is None else Unavailable
        raise kind(f"{server} is busy or down (HTTP {response.status_code})", wait)
    return Answer(response.status_code, response.headers, body.getvalue())


@contextmanager
def one_file() -> Iterator[None]:
    """Around a download: what may be about this file only becomes an ItemError."""
    try:
        yield
    except Failed as exc:
        raise ItemError(str(exc)) from None  # the listing worked a moment ago
    except (AuthFailed, Unavailable, ItemError):
        raise
    except SourceError as exc:
        # The file may be protected, or gone by now.
        raise ItemError(f"the file can't be downloaded: {exc}") from None


def _target(response: httpx.Response) -> str:
    """Only the server's name: the rest of a login page's address may carry a token."""
    try:
        target = urlsplit(response.headers.get("Location", ""))
        origin = f"{target.scheme}://{target.hostname}" + (f":{target.port}" if target.port else "")
    except ValueError:
        return ""
    return f" to {origin}" if re.fullmatch(r"https?://[A-Za-z0-9.-]{1,253}(:\d+)?", origin) else ""


def retry_after(headers: Mapping[str, str]) -> float | None:
    """Seconds from a Retry-After header, which holds seconds or a date."""
    value = headers.get("Retry-After", "").strip()
    if re.fullmatch(r"[0-9]{1,9}", value):
        seconds = float(value)
    else:
        until = http_date(value)
        if until is None:
            return None
        seconds = (until - datetime.now(timezone.utc)).total_seconds()
    return min(max(seconds, 0.0), _MAX_RETRY_AFTER)


def http_date(value: str) -> datetime | None:
    try:
        parsed = parsedate_to_datetime(value)
        return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
    except (ValueError, TypeError, IndexError, OverflowError):
        return None


def iso_date(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value)
        return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
    except (ValueError, TypeError, OverflowError):
        return None


def latest(*dates: datetime | None) -> datetime:
    """The latest one known; now without any, so the file isn't taken for an old one."""
    return max((date for date in dates if date), default=None) or datetime.now(timezone.utc)
