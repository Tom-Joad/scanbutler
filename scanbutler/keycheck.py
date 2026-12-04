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

from . import __version__
from .claude import ANTHROPIC_VERSION
from .config import Settings

log = logging.getLogger("scanbutler")

TIMEOUT = 10.0
RETRY_DELAY = 2.0


def models_in_use(settings: Settings) -> dict[str, list[str]]:
    """The models each provider is called with, for the inputs and the API that are on."""
    models = {"mistral": (settings.ocr_model, settings.llm_model), "claude": (settings.anthropic_ocr_model, settings.anthropic_llm_model)}
    used: dict[str, list[str]] = {}

    def add(provider: str, which: int) -> None:
        model = models[provider][which]
        if model not in used.setdefault(provider, []):
            used[provider].append(model)

    for profile in settings.profiles:
        if profile.text_source in models:
            add(profile.text_source, 0)
        if not profile.upload and profile.naming:
            add(profile.chat, 1)
    if settings.api_enabled:
        # The API reads text with the provider's OCR model (Claude: line corrections).
        add(settings.api_provider, 0)
    return used


class _Unchecked(Exception):
    """No verdict on the key; the reason is short and never holds the key."""


def _get(http: httpx.Client, path: str) -> httpx.Response:
    """One attempt, and one more after a connect or DNS error. A timeout is
    not repeated, so a dead network costs one timeout at start."""
    for attempt in (1, 2):
        try:
            return http.get(path)
        except httpx.ConnectError:
            if attempt == 2:
                raise _Unchecked("connect_error") from None
            time.sleep(RETRY_DELAY)
        except httpx.TimeoutException:
            raise _Unchecked("timeout") from None
        except httpx.TransportError:
            raise _Unchecked("network_error") from None
    raise AssertionError("unreachable")


def _rejected(response: httpx.Response, provider: str) -> bool:
    if response.status_code in (401, 403):
        log.error("api_key_invalid", extra={"provider": provider, "status": response.status_code})
        return True
    return False


def _json(response: httpx.Response):
    try:
        return response.json()
    except ValueError:
        raise _Unchecked("unexpected_answer") from None


def _claude_model(http: httpx.Client, model: str) -> bool | None:
    """True: usable; False: unknown or retired; None: the key was rejected."""
    response = _get(http, f"/models/{quote(model, safe='')}")
    if _rejected(response, "claude"):
        return None
    if response.status_code == 404:
        # Only Anthropic's own answer says the model doesn't exist; a proxy
        # behind ANTHROPIC_API_BASE that lacks /models answers 404 as well.
        try:
            body = response.json()
        except ValueError:
            body = None
        error = body.get("error") if isinstance(body, dict) else None
        if not (isinstance(error, dict) and error.get("type") == "not_found_error"):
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


def _unchecked(provider: str, exc: _Unchecked) -> None:
    log.warning("api_key_unchecked", extra={"provider": provider, "reason": str(exc)})


def _check_claude(http: httpx.Client, models: list[str]) -> bool:
    ok = True
    for model in models:
        try:
            verdict = _claude_model(http, model)
        except _Unchecked as exc:
            # A model found wrong before still stops; the next one would
            # only meet the same trouble.
            _unchecked("claude", exc)
            return ok
        if verdict is None:
            return False
        ok = verdict and ok
    return ok


def _check_mistral(http: httpx.Client, models: list[str]) -> bool:
    response = _get(http, "/models")
    if _rejected(response, "mistral"):
        return False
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


def check(settings: Settings, transport: httpx.BaseTransport | None = None) -> bool:
    """Check each provider in use; False when the service must not start."""
    ok = True
    for provider, models in models_in_use(settings).items():
        if provider == "claude":
            key, base, headers = settings.anthropic_api_key, settings.anthropic_api_base, {"x-api-key": settings.anthropic_api_key, "anthropic-version": ANTHROPIC_VERSION}
            run = _check_claude
        else:
            key, base, headers = settings.api_key, settings.api_base, {"Authorization": f"Bearer {settings.api_key}"}
            run = _check_mistral
        if not key:
            continue
        headers["User-Agent"] = f"Scanbutler/{__version__}"
        with httpx.Client(base_url=base, timeout=TIMEOUT, headers=headers, transport=transport) as http:
            try:
                ok = run(http, models) and ok
            except _Unchecked as exc:
                _unchecked(provider, exc)
    return ok
