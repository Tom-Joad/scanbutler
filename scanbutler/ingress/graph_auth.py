"""Sign-in at Microsoft for the Graph sources: requests, tokens and the device login.

Two ways in: an app with its own secret (Exchange Online), and a person who
signs in once with a code in their browser (Outlook.com, OneDrive), after which
a refresh token keeps the access. Access tokens stay in memory only.
"""

from __future__ import annotations

import json
import logging
import math
import re
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from .model import TIMEOUT, Account, AuthFailed, ItemError, SaveSecret, SourceError, Unavailable

log = logging.getLogger(__name__)

LOGIN = "https://login.microsoftonline.com"
# offline_access brings the refresh token. User.Read isn't needed: nothing reads the profile.
SCOPES = {
    "outlook": "https://graph.microsoft.com/Mail.Read offline_access",
    "onedrive": "https://graph.microsoft.com/Files.Read offline_access",
}
# The authority for personal Microsoft accounts.
CONSUMERS = "consumers"

# Longest wait a request sleeps through itself (once); longer ones are the fetcher's.
MAX_NAP = 10
MAX_ANSWER_BYTES = 64 * 2**20
# An access token is renewed this many seconds before it expires.
EARLY = 120

_GUID = re.compile(r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
_DOMAIN = re.compile(r"(?=.{1,253}\Z)([A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]([A-Za-z0-9-]{0,61}[A-Za-z0-9])")
_CODE = re.compile(r"[A-Za-z][A-Za-z0-9_.]{0,59}")


# ---- settings that become part of an address -------------------------------


def client_id(account: Account) -> str:
    value = account.settings.get("client_id", "").strip()
    if not _GUID.fullmatch(value):
        raise SourceError("The client ID must look like 00000000-0000-0000-0000-000000000000 (Application (client) ID on the app's overview page)")
    return value


def tenant(account: Account) -> str:
    """The tenant part of the sign-in address; personal accounts unless the account names a tenant."""
    value = account.settings.get("tenant", "").strip()
    if account.kind == "outlook" or (account.kind == "onedrive" and not value):
        return CONSUMERS
    if value.lower() in ("consumers", "organizations") and account.kind == "onedrive":
        return value.lower()
    if not (_GUID.fullmatch(value) or _DOMAIN.fullmatch(value)):
        raise SourceError("The tenant must be a directory (tenant) ID or a domain such as example.onmicrosoft.com")
    return value


# ---- requests ---------------------------------------------------------------


@dataclass(frozen=True)
class Reply:
    status: int
    headers: Mapping[str, str]
    content: bytes

    def json(self) -> dict[str, Any]:
        """The answer's JSON object; empty for anything else."""
        try:
            found = json.loads(self.content)
        except (ValueError, RecursionError):
            return {}
        return found if isinstance(found, dict) else {}


def new_client(transport: httpx.BaseTransport | None = None) -> httpx.Client:
    # Redirects are never followed by httpx: the token must not travel along.
    return httpx.Client(transport=transport, timeout=TIMEOUT, follow_redirects=False)


def retry_after(headers: Mapping[str, str]) -> float | None:
    """Seconds from a Retry-After header, which holds a number or a date."""
    value = headers.get("retry-after", "").strip()
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            when = parsedate_to_datetime(value)
        except (ValueError, TypeError, OverflowError):
            return None
        seconds = (when if when.tzinfo else when.replace(tzinfo=UTC)).timestamp() - time.time()
    return max(0.0, seconds) if math.isfinite(seconds) else None


def send(http: httpx.Client, method: str, url: str | httpx.URL, *, limit: int = MAX_ANSWER_BYTES, **options: Any) -> Reply:
    """One request, its answer read up to `limit` bytes.

    A busy server's short wait is slept through once; otherwise, and when the
    server can't be reached, Unavailable. Other statuses are the caller's."""
    for napped in (False, True):
        try:
            with http.stream(method, url, **options) as response:
                if response.status_code in (429, 502, 503, 504):
                    wait = retry_after(response.headers)
                    if napped or wait is None or wait > MAX_NAP:
                        raise Unavailable(f"Microsoft is busy or has a problem (HTTP {response.status_code})", wait)
                else:
                    return Reply(response.status_code, response.headers, _read(response, limit))
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            # The type only: the text may contain the address, which can hold a download token.
            raise Unavailable(f"Microsoft can't be reached ({type(exc).__name__})") from None
        time.sleep(wait)
    raise AssertionError("unreachable")


def _read(response: httpx.Response, limit: int) -> bytes:
    too_large = ItemError(f"Larger than {limit // 2**20} MB")
    declared = response.headers.get("content-length", "")
    if declared.isdecimal() and int(declared) > limit:
        raise too_large
    content = bytearray()
    for chunk in response.iter_bytes():
        content += chunk
        if len(content) > limit:
            raise too_large
    return bytes(content)


def error_code(value: Any) -> str:
    """An error code from an answer, for messages. The texts next to it name accounts and request ids."""
    return value if isinstance(value, str) and _CODE.fullmatch(value) else "no error code"


# ---- answers of the sign-in server -------------------------------------------

_NO_PUBLIC_CLIENT = 'The app registration doesn\'t allow this sign-in: set "Allow public client flows" to Yes under Authentication'
_REASONS = {
    7000215: "The client secret is wrong. Enter the secret's value, not its ID",
    7000222: "The client secret has expired. Create a new one in Microsoft Entra and enter it here",
    700016: "Microsoft doesn't know this client ID in this tenant. Check the client ID, the tenant and the supported account types",
    90002: "Microsoft doesn't know this tenant. Check the tenant",
    7000218: _NO_PUBLIC_CLIENT,
    70002: _NO_PUBLIC_CLIENT,
    53003: "Your organisation's Conditional Access policy blocks this sign-in. Many organisations block the sign-in with a code",
    65001: "The app has no consent for this permission. Sign in again and accept it, or ask your administrator",
}


def _sts_code(answer: dict[str, Any]) -> int | None:
    codes = answer.get("error_codes")
    if isinstance(codes, list) and codes and isinstance(codes[0], int):
        return codes[0]
    found = re.search(r"AADSTS(\d{1,9})\b", str(answer.get("error_description", ""))[:500])
    return int(found[1]) if found else None


def _refused(reply: Reply, otherwise: str) -> AuthFailed:
    answer = reply.json()
    number = _sts_code(answer)
    code = f"AADSTS{number}" if number else error_code(answer.get("error"))
    return AuthFailed(f"{_REASONS.get(number or 0, otherwise)} ({code})")


def _login_post(http: httpx.Client, account: Account, endpoint: str, form: dict[str, str]) -> Reply:
    reply = send(http, "POST", f"{LOGIN}/{tenant(account)}/oauth2/v2.0/{endpoint}", data={"client_id": client_id(account), **form})
    if reply.status >= 500 or (reply.status != 200 and reply.json().get("error") == "temporarily_unavailable"):
        raise Unavailable("Microsoft's sign-in is temporarily unavailable")
    if 300 <= reply.status < 400:
        raise SourceError(f"Unexpected answer from Microsoft's sign-in (HTTP {reply.status})")
    return reply


# ---- tokens -------------------------------------------------------------------


class Tokens:
    """An account's access token, renewed as needed: by the app's secret, or by the refresh token of a person's sign-in."""

    def __init__(self, http: httpx.Client, account: Account, save_secret: SaveSecret) -> None:
        self._http, self._account, self._save_secret = http, account, save_secret
        self._token = ""
        self._until = 0.0

    def get(self, renew: bool = False) -> str:
        if renew or not self._token or time.monotonic() >= self._until:
            self._token = ""
            answer = self._by_secret() if self._account.kind == "exchange-online" else self._by_refresh_token()
            token, seconds = answer.get("access_token"), answer.get("expires_in")
            if not isinstance(token, str) or not token:
                raise SourceError("Microsoft's sign-in answered without an access token")
            lifetime = seconds if isinstance(seconds, (int, float)) and math.isfinite(seconds) else 0
            self._token, self._until = token, time.monotonic() + max(0, lifetime - EARLY)
        return self._token

    def _by_secret(self) -> dict[str, Any]:
        secret = self._account.secrets.get("client_secret", "")
        if not secret:
            raise AuthFailed("The client secret is missing")
        form = {"client_secret": secret, "grant_type": "client_credentials", "scope": "https://graph.microsoft.com/.default"}
        reply = _login_post(self._http, self._account, "token", form)
        if reply.status != 200:
            raise _refused(reply, "Microsoft refuses the app's sign-in. Check the tenant, the client ID and the client secret")
        return reply.json()

    def _by_refresh_token(self) -> dict[str, Any]:
        current = self._account.secrets.get("refresh_token", "")
        if not current:
            raise AuthFailed("Not signed in. Please sign in with Microsoft")
        form = {"refresh_token": current, "grant_type": "refresh_token", "scope": SCOPES[self._account.kind]}
        reply = _login_post(self._http, self._account, "token", form)
        if reply.status != 200:
            raise _refused(reply, "The Microsoft sign-in has expired or was revoked. Please sign in again")
        answer = reply.json()
        renewed = answer.get("refresh_token")
        if isinstance(renewed, str) and renewed and renewed != current:
            # Every use brings a new one; the old one keeps its own end date.
            self._account.secrets["refresh_token"] = renewed
            self._save_secret("refresh_token", renewed)
        return answer


# ---- device login ---------------------------------------------------------------


@dataclass(frozen=True)
class DeviceLogin:
    """`user_code` is typed in at `verification_uri`; `device_code` is a secret for poll_login()."""

    user_code: str
    verification_uri: str
    device_code: str
    interval: int  # seconds between two polls
    expires_at: datetime  # with a time zone


@dataclass
class _Poll:
    interval: float
    next: float
    expires: float


# When each login may be asked about again (monotonic time), by device code. It
# lives here because poll_login() is called afresh for every poll of the page.
_polls: dict[str, _Poll] = {}
_polls_lock = threading.Lock()
# RFC 8628: 5 s when the server names no interval, and 5 s more after each slow_down.
_INTERVAL = 5


def _number(value: Any, default: int, low: int, high: int) -> int:
    return min(high, max(low, int(value))) if isinstance(value, (int, float)) and math.isfinite(value) else default


def start_login(account: Account, *, transport: httpx.BaseTransport | None = None) -> DeviceLogin:
    """Ask Microsoft for a code the person enters in their browser. For the kinds "outlook" and "onedrive"."""
    with new_client(transport) as http:
        reply = _login_post(http, account, "devicecode", {"scope": SCOPES[account.kind]})
    if reply.status != 200:
        raise _refused(reply, "Microsoft refuses the sign-in. Check the client ID and the app's supported account types")
    answer = reply.json()
    user_code, address, device_code = (answer.get(name) for name in ("user_code", "verification_uri", "device_code"))
    if not all(isinstance(value, str) and value for value in (user_code, address, device_code)) or not address.startswith("https://"):
        raise SourceError("Unexpected answer from Microsoft's sign-in")
    interval = _number(answer.get("interval"), _INTERVAL, 1, 60)
    seconds = _number(answer.get("expires_in"), 900, 60, 3600)
    now = time.monotonic()
    with _polls_lock:
        for old in [code for code, poll in _polls.items() if poll.expires < now]:
            del _polls[old]
        _polls[device_code] = _Poll(interval, now + interval, now + seconds)
    return DeviceLogin(user_code[:40], address, device_code, interval, datetime.now(UTC) + timedelta(seconds=seconds))


def poll_login(account: Account, device_code: str, *, transport: httpx.BaseTransport | None = None) -> dict[str, str] | None:
    """The secrets to store once the person has signed in, None until then.

    May be called at any pace: Microsoft is asked at most once per interval,
    which a slow_down makes 5 s longer (RFC 8628, section 3.5). AuthFailed when
    the person declined or the code has expired."""
    now = time.monotonic()
    with _polls_lock:
        # Unknown after a restart; Microsoft then says whether the code is still good.
        poll = _polls.setdefault(device_code, _Poll(_INTERVAL, now, now + 900))
        if now < poll.next:
            return None
        poll.next = now + poll.interval
    form = {"grant_type": "urn:ietf:params:oauth:grant-type:device_code", "device_code": device_code}
    with new_client(transport) as http:
        reply = _login_post(http, account, "token", form)
    answer = reply.json()
    error = answer.get("error")
    if reply.status != 200 and error in ("authorization_pending", "slow_down"):
        if error == "slow_down":
            with _polls_lock:
                poll.interval += 5
                poll.next = time.monotonic() + poll.interval
        return None
    with _polls_lock:
        _polls.pop(device_code, None)
    if reply.status != 200:
        if error in ("authorization_declined", "access_denied"):
            raise AuthFailed("The sign-in was declined. Please start again")
        if error in ("expired_token", "code_expired", "bad_verification_code"):
            raise AuthFailed("The code has expired. Please start again")
        raise _refused(reply, "Microsoft refuses the sign-in. Please start again")
    token = answer.get("refresh_token")
    if not isinstance(token, str) or not token:
        raise AuthFailed("Microsoft granted no lasting access. Please sign in again")
    return {"refresh_token": token}
