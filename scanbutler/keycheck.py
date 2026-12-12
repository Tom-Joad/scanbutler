"""Check the API keys once at start, free of charge.

Listing models costs no tokens, yet answers whether the key is accepted and
the configured model exists. A rejected key or an unknown model would fail
every file the same way, so the service stops instead (`main` returns 2 and
the service's finish script stops the container). Anything else (no network,
a busy service) only warns: the service starts, and files wait as they do
during an outage. Whether the account has credit left only shows on the first
paid request.

Never logged: the key, and response bodies, which might echo it.
"""

from __future__ import annotations

import logging
import time
from urllib.parse import quote

import httpx

from . import __version__, openai
from .config import Settings
from .provider import ApiClient, Providers

log = logging.getLogger("scanbutler")

TIMEOUT = 10.0
RETRY_DELAY = 2.0


class _Unchecked(Exception):
    """No verdict on the key; the reason is a short word, never the key."""


class _Rejected(Exception):
    """The key was refused (logged already)."""


def _get(client: ApiClient, path: str) -> httpx.Response:
    """One attempt, and one more after a connect or DNS error. A timeout is
    not repeated, so a dead network costs one timeout at start."""
    get = lambda: client._http.get(path, timeout=TIMEOUT, headers={"User-Agent": f"Scanbutler/{__version__}"})  # noqa: E731
    try:
        try:
            response = get()
        except httpx.ConnectError:
            time.sleep(RETRY_DELAY)
            response = get()
    except httpx.ConnectError:
        raise _Unchecked("connect_error") from None
    except httpx.TimeoutException:
        raise _Unchecked("timeout") from None
    except httpx.TransportError:
        raise _Unchecked("network_error") from None
    if response.status_code in (401, 403):
        log.error("api_key_invalid", extra={"provider": client.provider, "status": response.status_code})
        raise _Rejected
    return response


def _json(response: httpx.Response):
    try:
        return response.json()
    except ValueError:
        raise _Unchecked("unexpected_answer") from None


def _claude_model(client: ApiClient, model: str) -> bool:
    response = _get(client, f"/models/{quote(model, safe='')}")
    if response.status_code == 404:
        # Only Anthropic's own answer says the model doesn't exist; a proxy
        # behind ANTHROPIC_API_BASE that lacks /models answers 404 as well.
        try:
            unknown = response.json()["error"]["type"] == "not_found_error"
        except (ValueError, KeyError, TypeError):
            unknown = False
        if not unknown:
            raise _Unchecked("http_404")
        log.error("model_unknown", extra={"provider": "claude", "model": model})
        return False
    if response.status_code != 200:
        raise _Unchecked(f"http_{response.status_code}")
    info = _json(response)
    if not isinstance(info, dict):
        raise _Unchecked("unexpected_answer")
    lifecycle = info.get("lifecycle")
    if lifecycle == "retired":
        # Still listed for the record, but every request naming it fails.
        log.error("model_unknown", extra={"provider": "claude", "model": model, "lifecycle": "retired"})
        return False
    log.info("api_key_ok", extra={"provider": "claude", "model": model})
    if lifecycle == "deprecated":
        extra = {"provider": "claude", "model": model}
        if info.get("retires_at"):
            extra["retires_at"] = info["retires_at"]
        log.warning("model_deprecated", extra=extra)
    return True


def _each_model(check_model):
    """A check that asks about each model in turn (Claude, OpenAI)."""

    def check(client: ApiClient, models: list[str]) -> bool:
        ok = True
        for model in models:
            try:
                ok = check_model(client, model) and ok
            except _Unchecked as exc:
                # A model found wrong before still stops; the next one would
                # only meet the same trouble.
                _unchecked(client.provider, exc)
                break
        return ok

    return check


def _check_mistral(client: ApiClient, models: list[str]) -> bool:
    response = _get(client, "/models")
    if response.status_code != 200:
        raise _Unchecked(f"http_{response.status_code}")
    body = _json(response)
    # The reference documents {"object": "list", "data": [...]}; its example
    # shows a bare list.
    cards = body.get("data") if isinstance(body, dict) else body
    if not isinstance(cards, list):
        raise _Unchecked("unexpected_answer")
    known = set()
    for card in cards:
        if isinstance(card, dict):
            known.add(card.get("id"))
            aliases = card.get("aliases")
            if isinstance(aliases, list):
                known.update(aliases)
    ok = True
    for model in models:
        if model in known:
            log.info("api_key_ok", extra={"provider": "mistral", "model": model})
        else:
            log.error("model_unknown", extra={"provider": "mistral", "model": model})
            ok = False
    return ok


def _openai_model(client: ApiClient, model: str) -> bool:
    response = _get(client, f"/models/{quote(model, safe='')}")
    # Gemini's compatibility answers a wrong key with a 400 naming it.
    if openai.is_key_rejected(response):
        log.error("api_key_invalid", extra={"provider": client.provider, "status": 400})
        raise _Rejected
    if response.status_code == 404:
        # Only an answer that names the model as unknown stops (OpenAI's
        # `model_not_found`; Ollama: "model '<name>' not found"): a compatible
        # server may lack this path, and answers 404 as well.
        error = openai.error_of(response)
        message = str(error.get("message", ""))
        unknown = error.get("code") == "model_not_found" or (model in message and "not found" in message.lower())
        if not unknown:
            raise _Unchecked("http_404")
        log.error("model_unknown", extra={"provider": client.provider, "model": model})
        return False
    if response.status_code != 200:
        raise _Unchecked(f"http_{response.status_code}")
    if not isinstance(_json(response), dict):
        raise _Unchecked("unexpected_answer")
    log.info("api_key_ok", extra={"provider": client.provider, "model": model})
    return True


def _unchecked(provider: str, exc: _Unchecked) -> None:
    log.warning("api_key_unchecked", extra={"provider": provider, "reason": str(exc)})


CHECKS = {"mistral": _check_mistral, "claude": _each_model(_claude_model), "openai": _each_model(_openai_model)}


def check(settings: Settings, clients: Providers) -> bool:
    """Check each provider in use that is set up; False when the service must not start."""
    models: dict[str, list[str]] = {}
    for provider, role in settings.calls:
        if provider in clients:
            model = getattr(clients[provider], f"{role}_model")
            if model not in models.setdefault(provider, []):
                models[provider].append(model)
    ok = True
    for provider, names in models.items():
        try:
            ok = CHECKS[provider](clients[provider], names) and ok
        except _Rejected:
            ok = False
        except _Unchecked as exc:
            _unchecked(provider, exc)
    return ok
