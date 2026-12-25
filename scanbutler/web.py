"""The web interface: login (password and passkeys), status, log, settings, account.

It runs on the HTTP API's server and port (api.py). Every page and every
JSON route needs a login, except the login page itself, /health and
GET /api/status, which shows counts only, like the queue webhook. Users are
made with `docker exec <container> documentbutler user add NAME` (accounts.py).

Every request that changes something carries the header `X-Scanbutler: 1`;
a form or a script on another site can't set it, which is what stops
cross-site requests. The SameSite cookie is the second line. The check sits
on every route here that reads the session cookie or makes a session; the
API under /api/v1 authenticates with a Bearer token only and never reads
the cookie.
"""

import functools
import html
import logging
import secrets
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from string import Template
from typing import Annotated, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, StringConstraints

from . import __version__, backfill, fill, keycheck, logging_setup, passkeys, settings_file
from .accounts import MAX_PASSWORD_LENGTH, PASSKEY_NAME_MAX, AccountError, Accounts, Busy, LoginThrottle, StoreUnreadable, User
from .config import ConfigError, Profile, Settings
from .ingress import routes as ingress_routes
from .ingress.deliver import active_targets
from .ingress.fetcher import Fetcher
from .ingress.upload import LABELS, Uploads
from .naming import readable
from .paperless import PaperlessUnavailable
from .provider import ApiError, pick
from .notify import COUNTS, QueueReporter

log = logging.getLogger(__name__)

PACKAGE = Path(__file__).parent
STATIC = PACKAGE / "static"
PAGES = PACKAGE / "pages"
COOKIE = "scanbutler_session"
CSRF_HEADER = "x-scanbutler"
# The newest error files the status page lists.
ERRORS_SHOWN = 10
ERROR_TEXT_MAX = 600
# The public counts are cached this long: a flood of requests must not walk
# the input folders over and over.
STATUS_CACHE_SECONDS = 2.0
# The counts per input, as the queue webhook sends them.

SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; "
        "connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": (
        "camera=(), microphone=(), geolocation=(), "
        "publickey-credentials-create=(self), publickey-credentials-get=(self)"
    ),
    "Cross-Origin-Opener-Policy": "same-origin",
}

# The navigation: (page id, address, label, admin only).
NAV = (
    ("status", "/", "Status", False),
    ("upload", "/upload", "Upload", False),
    ("sources", "/sources", "Sources", True),
    ("log", "/log", "Log", True),
    ("fill", "/fill", "Fill", True),
    ("settings", "/settings", "Settings", False),
    ("account", "/account", "Account", False),
)


# ---- what the pages show -------------------------------------------------


def recent_errors(profiles: tuple[Profile, ...], limit: int = ERRORS_SHOWN) -> list[dict]:
    """The newest error notes from the inputs' failed/ folders, newest first.

    File names are shown behind the login only: names of scanned documents
    can be as revealing as their content.
    """
    found = []
    for profile in profiles:
        try:
            for note in profile.failed.rglob("*.error.txt"):
                if note.is_file() and not note.is_relative_to(profile.duplicates):
                    found.append((note.stat().st_mtime, profile, note))
        except OSError:
            continue  # the share can be away for a moment
    found.sort(key=lambda item: item[0], reverse=True)
    errors = []
    for mtime, profile, note in found[:limit]:
        try:
            text = note.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        # The first paragraph is "Type: message"; the traceback follows.
        message = text.split("\n\n", 1)[0].strip()[:ERROR_TEXT_MAX]
        errors.append(
            {
                "profile": profile.name,
                "file": readable(note.relative_to(profile.failed).as_posix().removesuffix(".error.txt")),
                "time": datetime.fromtimestamp(mtime, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
                "message": message,
            }
        )
    return errors


class _Cached:
    """A value computed at most once per STATUS_CACHE_SECONDS: a flood of
    requests, or many open status pages, must not walk the folders over and over."""

    def __init__(self, compute, clock) -> None:
        self._compute = compute
        self._clock = clock
        self._lock = threading.Lock()
        self._value, self._at = None, None

    def get(self):
        with self._lock:
            moment = self._clock()
            if self._at is None or moment - self._at >= STATUS_CACHE_SECONDS:
                self._value, self._at = self._compute(), moment
            return self._value


class StatusSource:
    """The live queue from the watcher's QueueReporter (counts and pause state)
    and the newest error notes of its inputs."""

    def __init__(self, reporter: QueueReporter | None = None, clock=time.monotonic) -> None:
        # Without one (tests, the API alone) there is nothing to count.
        self.reporter = reporter or QueueReporter("", ())
        self._snapshot = _Cached(self.reporter.snapshot, clock)
        self._errors = _Cached(lambda: recent_errors(self.reporter.profiles), clock)

    def snapshot(self) -> dict:
        return self._snapshot.get()

    def errors(self) -> list[dict]:
        return self._errors.get()

    def public(self) -> dict:
        """Numbers only: no file names, no settings, no error texts."""
        state = self.snapshot()
        return {
            "version": __version__,
            **{key: state[key] for key in ("queued", *COUNTS)},
            "paused": state["paused"],
            "paused_since": state["paused_since"],
            "profiles": {name: {k: counts[k] for k in COUNTS} for name, counts in state["profiles"].items()},
        }

    def paused_profiles(self) -> dict[str, bool]:
        gates = self.reporter.gate
        return {p.name: gates is not None and any(g.paused for g in gates.of(p.providers)) for p in self.reporter.profiles}


# ---- request shapes ------------------------------------------------------


Password = Annotated[str, Field(max_length=MAX_PASSWORD_LENGTH)]
Ticket = Annotated[str, Field(min_length=20, max_length=100)]


class Login(BaseModel):
    username: str = Field(max_length=64)
    password: Password


class PasskeyAnswer(BaseModel):
    ticket: Ticket
    credential: dict


class PasswordConfirm(BaseModel):
    password: Password


class PasswordChange(BaseModel):
    current: Password
    new: Password


class PasswordLogin(PasswordConfirm):
    enabled: bool


class PasskeyIn(PasskeyAnswer):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=PASSKEY_NAME_MAX)]


SettingName = Annotated[str, Field(max_length=64)]
SettingValue = Annotated[str, Field(max_length=2 * settings_file.MAX_TEXT_FILE)]


class SettingsChange(PasswordConfirm):
    # A value, or null to remove the stored one (the default; for a secret: none).
    changes: dict[SettingName, SettingValue | None] = Field(max_length=len(settings_file.FIELDS))


Short = Annotated[str, Field(max_length=200)]


class FillRequest(BaseModel):
    """The documents and changes of a fill run, as `documentbutler fill` takes them."""

    profile: Short
    ids: Short = ""
    tag: Short = ""
    created_from: Short = ""
    created_to: Short = ""
    added_from: Short = ""
    added_to: Short = ""
    all: bool = False
    limit: Annotated[int, Field(ge=1, le=1_000_000)] | None = None
    fields: list[Short] | None = Field(default=None, max_length=20)
    mode: Literal["only_empty", "overwrite"] | None = None
    progress_tag: Short = backfill.PROGRESS_TAG


class FillStart(FillRequest, PasswordConfirm):
    pass


class FillProfile(PasswordConfirm):
    profile: Short


class FillRetag(FillProfile):
    old: Short
    new: Short


# ---- pages ---------------------------------------------------------------


@dataclass(frozen=True)
class Page:
    id: str
    title: str
    template: str
    admin_only: bool = False


@functools.cache
def _template(name: str) -> Template:
    return Template((PAGES / name).read_text(encoding="utf-8"))


def render(page: Page, signed_in: User | None, **values: str) -> str:
    """A page in the layout; every value is escaped, the templates are ours."""
    nav = ""
    if signed_in is not None:
        current = ' aria-current="page"'
        links = "".join(
            f'<a href="{href}"{current if pid == page.id else ""}>{label}</a>'
            for pid, href, label, admin_only in NAV
            if signed_in.admin or not admin_only
        )
        nav = f'<nav aria-label="Main">{links}</nav>'
    body = _template(page.template).substitute(
        {key: html.escape(value) for key, value in {"version": __version__, **values}.items()}
    )
    return _template("layout.html").substitute(
        title=html.escape(page.title),
        page=page.id,
        version=html.escape(__version__),
        nav=nav,
        body=body,
    )


LOGIN = Page("login", "Log in · Documentbutler", "login.html")
STATUS = Page("status", "Status · Documentbutler", "status.html")
UPLOAD = Page("upload", "Upload · Documentbutler", "upload.html")
SETTINGS = Page("settings", "Settings · Documentbutler", "settings.html")
ACCOUNT = Page("account", "Account · Documentbutler", "account.html")
SOURCES = Page("sources", "Sources · Documentbutler", "sources.html", admin_only=True)
LOG = Page("log", "Log · Documentbutler", "log.html", admin_only=True)
FILL = Page("fill", "Fill · Documentbutler", "fill.html", admin_only=True)


class WebUI:
    """The routes of the web interface, added to the server's app by install()."""

    def __init__(
        self,
        settings: Settings,
        accounts: Accounts,
        status: StatusSource,
        stored: settings_file.SettingsFile | None = None,
        restart: Callable[[], None] | None = None,
        verify: Callable[[Settings], list[str]] | None = None,
        ingress: Fetcher | None = None,
    ) -> None:
        self.settings = settings
        self.accounts = accounts
        self.status = status
        # The settings page: what it saves, how the service restarts with it
        # (None: it takes effect at the next start), and the key check run
        # before saving (keycheck.verify; None skips it).
        self.stored = stored or settings_file.SettingsFile(
            settings.work_dir / settings_file.FILE_NAME, settings_file.container_environ()
        )
        self.restart = restart
        self.verify = verify
        # The accounts documents are fetched from (None: without the watcher).
        self.ingress = ingress
        # Changes with every start: the page reloads once it sees a new one.
        self.boot = secrets.token_hex(8)
        self._saving = threading.Lock()
        self.challenges = passkeys.Challenges()
        self.throttle = LoginThrottle()
        # Passkey login options per client address: they need no password.
        self.options_throttle = LoginThrottle(per_client=30)
        self.fill_jobs = backfill.Jobs(settings)
        self.uploads = Uploads(settings)

    def warn_if_no_user(self) -> None:
        try:
            users = self.accounts.users()
        except StoreUnreadable:
            return  # logged by the store
        if not users:
            log.warning("no_user_yet", extra={"hint": "create one: docker exec -it documentbutler documentbutler user add NAME"})

    # The parts every route shares.

    @property
    def passkeys_on(self) -> bool:
        return bool(self.settings.web_public_url)

    def set_cookie(self, request: Request, response: Response, token: str) -> None:
        # Secure only over HTTPS (behind a proxy, uvicorn takes the scheme
        # from X-Forwarded-Proto): password login works over plain http too.
        response.set_cookie(
            COOKIE,
            token,
            max_age=self.settings.web_session_days * 86400,
            httponly=True,
            samesite="lax",
            secure=request.url.scheme == "https",
            path="/",
        )

    @staticmethod
    def client_of(request: Request) -> str:
        return request.client.host if request.client else "unknown"

    def session(self, request: Request, response: Response) -> User | None:
        token = request.cookies.get(COOKIE)
        if not token:
            return None
        user, extended = self.accounts.session_user(token, self.settings.web_session_days)
        # The server extends a session while it is used; the cookie moves along.
        if user is not None and extended:
            self.set_cookie(request, response, token)
        return user

    def count(self, throttle: LoginThrottle, name: str | None, request: Request, what: str) -> float:
        """Count an attempt before anything is checked; 429 when over the limit."""
        client = self.client_of(request)
        wait, attempt = throttle.begin(name, client)
        if attempt is None:
            log.warning("login_throttled", extra={"client": client})
            raise HTTPException(429, f"too many {what}, try again later", headers={"Retry-After": str(wait)})
        return attempt

    @contextmanager
    def attempt(self, name: str | None, request: Request, what: str) -> Iterator[Callable[[], None]]:
        """A counted login attempt; call the yielded function when it succeeded.
        A busy server or a full disk is no wrong password, so that attempt is
        taken back too."""
        token = self.count(self.throttle, name, request, what)

        def succeeded() -> None:
            self.throttle.succeeded(name, self.client_of(request), token)

        try:
            yield succeeded
        except (Busy, OSError):
            succeeded()
            raise

    def confirm_password(self, request: Request, user: User, password: str) -> str:
        """The current password, for changes a stolen session must not make;
        counted like a login. Returns the hash it matched."""
        with self.attempt(user.name, request, "wrong passwords") as succeeded:
            checked_hash = self.accounts.verify(user.id, password)
            if checked_hash is None:
                log.warning("password_check_failed", extra={"user_id": user.id})
                raise HTTPException(400, "the current password is wrong")
            succeeded()
        return checked_hash

    def passkey_origin(self) -> None:
        if not self.passkeys_on:
            raise HTTPException(404, "passkeys are off: WEB_PUBLIC_URL is not set")

    def new_ticket(self, purpose: str, user_id: int | None, challenge: bytes) -> str:
        try:
            return self.challenges.new(purpose, user_id, challenge)
        except passkeys.TooManyChallenges:
            raise HTTPException(429, "too many logins at the same time, try again later", headers={"Retry-After": "60"}) from None

    def log_in(self, request: Request, response: Response, user: User, method: str) -> dict:
        try:
            token = self.accounts.start_session(user.id, self.settings.web_session_days, user.checked_hash)
        except OSError as exc:
            log.error("session_write_failed", extra={"error": str(exc)[:200]})
            raise HTTPException(503, "the login can't be saved: is the disk full?") from None
        if token is None:
            log.warning("login_failed", extra={"client": self.client_of(request)})
            raise HTTPException(401, "wrong user name or password")
        self.set_cookie(request, response, token)
        log.info("login_succeeded", extra={"user_id": user.id, "client": self.client_of(request), "method": method})
        return {"name": user.name}

    def account_json(self, user: User) -> dict:
        current = self.accounts.user(user.id) or user
        return {
            "name": current.name,
            "password_login": current.password_login,
            "passkey_origin": self.settings.web_public_url or None,
            "passkeys": [
                {"id": p["id"], "name": p["name"], "created_at": p["created_at"], "last_used_at": p.get("last_used_at")}
                for p in self.accounts.passkeys(user.id)
            ],
        }

    def details(self, user: User) -> dict:
        state = self.status.snapshot()
        paused = self.status.paused_profiles()
        return {
            "version": __version__,
            "queued": state["queued"],
            "paused": state["paused"],
            "pause_reason": state["pause_reason"],
            "paused_since": state["paused_since"],
            "profiles": [{"name": name, **counts, "paused": paused.get(name, False)} for name, counts in state["profiles"].items()],
            "errors": self.status.errors(),
            # As in the queue webhook; None while nothing is counted (the page then leaves the block out).
            "usage": state.get("usage"),
            # The admin's mail accounts and cloud folders: their names and errors are nobody else's business.
            **({"sources": ingress_routes.rows_for_status_page(self.ingress)} if user.admin else {}),
        }

    def settings_json(self, user: User) -> dict:
        try:
            sections = self.stored.view(self.settings)
        except settings_file.SettingsFileError as exc:
            raise HTTPException(503, str(exc)) from None
        return {"boot": self.boot, "restarts": self.restart is not None, "can_edit": user.admin, "sections": sections}

    def save_settings(self, user: User, changes: dict[str, str | None]) -> tuple[list[str], bool]:
        """Check the changes as the service would start with them, then save.

        Returns the changed names, and whether the service has to restart for
        them (not for the prompt, which is read for every document).

        Nothing is saved that would stop the container at its next start: a
        setting it refuses, or a key or model the provider refuses.
        """
        with self._saving:
            try:
                wanted = self.stored.check(changes)
                if not wanted:
                    return [], False
                restart = any(settings_file.BY_NAME[name].restart for name in wanted)
                candidate = Settings.from_env(environ=self.stored.environment(wanted))
            except settings_file.Refused as exc:
                raise HTTPException(400, str(exc)) from None
            except settings_file.SettingsFileError as exc:
                raise HTTPException(503, str(exc)) from None
            except ConfigError as exc:  # also AmbiguousProvider
                raise HTTPException(400, f"not saved: {exc}") from None
            # The service starts with a malformed address (and notes it), but none is saved;
            # one stored before doesn't block saving other settings.
            bad_addresses = [text for name, text in candidate.address_problems if name in wanted]
            if bad_addresses:
                raise HTTPException(400, f"not saved: {'; '.join(bad_addresses)}")
            # The key check asks the providers over the network: only when what it looks at changed.
            providers_changed = keycheck.checked(candidate) != keycheck.checked(self.settings)
            problems = self.verify(candidate) if self.verify and restart and providers_changed else []
            if problems:
                raise HTTPException(400, f"not saved: {'; '.join(problems)}")
            try:
                self.stored.save(wanted, self.settings)
            except OSError as exc:
                log.error("settings_not_saved", extra={"error": f"{type(exc).__name__}: {exc}"[:200]})
                raise HTTPException(503, f"not saved: {exc.filename or 'a file'} can't be written ({exc.strerror})") from None
        names = sorted(wanted)
        # Names only: the values may be keys.
        log.info("settings_saved", extra={"user": user.name, "user_id": user.id, "settings": names})
        return names, restart

    # The fill page.

    def fill_profile(self, name: str) -> Profile:
        if not self.settings.paperless_fill.enabled:
            raise HTTPException(409, "PAPERLESS_FILL is empty, so there is nothing to fill")
        profile = next((p for p in backfill.fill_profiles(self.settings) if p.name == name), None)
        if profile is None:
            raise HTTPException(400, f"no input named {name!r} sends documents to Paperless")
        return profile

    def not_held(self, profile: Profile) -> None:
        """Refuse a fill request whose provider was held at start: it would only send the refused key or model.

        Not checked for what works without it: the estimate (Paperless only),
        swapping a tag, and abandoning a batch (its failures are logged, and a
        retired model's key still cancels and deletes).
        """
        gates = self.status.reporter.gate
        held = gates.held(profile.chat) if gates else None
        if held:
            raise HTTPException(409, f"not started: {held}")

    def fill_choices(self, body: FillRequest, apply: bool) -> tuple[Profile, backfill.Selection, fill.RunChoice]:
        profile = self.fill_profile(body.profile)
        try:
            selection, choice = backfill.choices(
                self.settings,
                id_ranges=body.ids,
                tag=body.tag,
                created_from=body.created_from,
                created_to=body.created_to,
                added_from=body.added_from,
                added_to=body.added_to,
                all_documents=body.all,
                limit=body.limit,
                fields=body.fields,
                only_empty=body.mode == "only_empty",
                overwrite=body.mode == "overwrite",
                progress_tag=body.progress_tag,
                apply=apply,
                need_documents=True,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        return profile, selection, choice

    @contextmanager
    def filling(self, profile: Profile) -> Iterator[tuple[fill.Filler, object]]:
        """The filler and provider clients for one request; errors as answers the page can show."""
        try:
            with backfill.opened(self.settings, profile, shared=True) as opened:
                yield opened
        except HTTPException:
            raise
        except (PaperlessUnavailable, ApiError) as exc:
            # Before RuntimeError: an unreachable Paperless is one.
            raise HTTPException(502, str(exc)[:300]) from None
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from None

    def fill_state(self) -> dict:
        profiles = []
        busy = self.fill_jobs.busy()
        for profile in backfill.fill_profiles(self.settings):
            path = backfill.state_path(self.settings.work_dir, profile.name)
            # A run from `docker exec` holds the lock: its batch is not a stopped one.
            elsewhere = not busy and backfill.lock_held(path)
            state = None if busy or elsewhere else backfill.pending(path)
            stopped = state and {"documents": len(state["documents"]), "only_empty": bool(state.get("only_empty")), "progress_tag": state.get("progress_tag")}
            profiles.append({"name": profile.name, "stopped": stopped, "running_elsewhere": elsewhere})
        return {
            "enabled": self.settings.paperless_fill.enabled,
            "fields": list(self.settings.paperless_fill.fields),
            "progress_tag": backfill.PROGRESS_TAG,
            "sample": backfill.SAMPLE,
            "profiles": profiles,
            **self.fill_jobs.status(),
        }

    def start_fill(self, profile: Profile, selection: "backfill.Selection | None", choice: fill.RunChoice) -> dict:
        self.not_held(profile)
        try:
            self.fill_jobs.start(profile, selection, choice)
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from None
        return self.fill_state()

    def restart_now(self) -> None:
        log.info("restarting for new settings")
        self.restart()

    def install(self, app: FastAPI) -> None:
        @app.exception_handler(Busy)
        async def _hashing_busy(_: Request, exc: Busy) -> JSONResponse:
            log.warning("password_hashing_busy")
            return JSONResponse({"detail": "too many logins at the same time, try again later"}, status_code=429, headers={"Retry-After": "1"})

        @app.exception_handler(StoreUnreadable)
        async def _unreadable(_: Request, exc: StoreUnreadable) -> JSONResponse:
            return JSONResponse({"detail": "the web interface's user files can't be read; see the log"}, status_code=503)

        @app.exception_handler(RequestValidationError)
        async def _malformed(_: Request, exc: RequestValidationError) -> JSONResponse:
            # Without FastAPI's "input": it would send back what was posted, passwords included.
            return JSONResponse({"detail": [{key: error[key] for key in ("type", "loc", "msg")} for error in exc.errors()]}, status_code=422)

        app.mount("/static", StaticFiles(directory=STATIC), name="static")
        app.include_router(self.router())

    def router(self) -> APIRouter:
        def csrf(request: Request) -> None:
            if request.method not in ("GET", "HEAD", "OPTIONS") and request.headers.get(CSRF_HEADER) != "1":
                raise HTTPException(403, "missing request header")

        def current_user(request: Request, response: Response) -> User:
            user = self.session(request, response)
            if user is None:
                raise HTTPException(401, "not logged in")
            return user

        CurrentUser = Annotated[User, Depends(current_user)]
        router = APIRouter(dependencies=[Depends(csrf)])

        # ---- pages -------------------------------------------------------

        def page_for(request: Request, page: Page, **values: str) -> Response:
            probe = Response()
            user = self.session(request, probe)
            if user is None:
                return RedirectResponse("/login", status_code=303)
            if page.admin_only and not user.admin:
                return RedirectResponse("/", status_code=303)
            response = HTMLResponse(render(page, user, user=user.name, **values))
            for cookie in probe.headers.getlist("set-cookie"):  # an extended session
                response.headers.append("set-cookie", cookie)
            return response

        @router.get("/", response_class=HTMLResponse)
        def status_page(request: Request):
            return page_for(request, STATUS)

        @router.get("/upload", response_class=HTMLResponse)
        def upload_page(request: Request):
            return page_for(request, UPLOAD)

        @router.get("/settings", response_class=HTMLResponse)
        def settings_page(request: Request):
            return page_for(request, SETTINGS)

        @router.get("/account", response_class=HTMLResponse)
        def account_page(request: Request):
            return page_for(request, ACCOUNT)

        @router.get("/sources", response_class=HTMLResponse)
        def sources_page(request: Request):
            return page_for(request, SOURCES)

        @router.get("/log", response_class=HTMLResponse)
        def log_page(request: Request):
            return page_for(request, LOG)

        @router.get("/fill", response_class=HTMLResponse)
        def fill_page(request: Request):
            return page_for(request, FILL)

        @router.get("/login", response_class=HTMLResponse)
        def login_page(request: Request):
            if self.session(request, Response()) is not None:
                return RedirectResponse("/", status_code=303)
            return HTMLResponse(render(LOGIN, None))

        # ---- public ------------------------------------------------------

        @router.api_route("/api/status", methods=["GET", "HEAD"])
        def public_status():
            # No login: counts only, as the queue webhook sends them.
            return self.status.public()

        @router.get("/api/login")
        def login_info() -> dict:
            """What the login page needs to know before anyone logged in."""
            return {"has_users": bool(self.accounts.users()), "passkey_origin": self.settings.web_public_url or None}

        # ---- session -----------------------------------------------------

        @router.post("/api/session")
        def login(body: Login, request: Request, response: Response) -> dict:
            with self.attempt(body.username, request, "failed logins") as succeeded:
                user, allowed = self.accounts.authenticate(body.username, body.password)
                if user is None:
                    log.warning("login_failed", extra={"client": self.client_of(request)})
                    raise HTTPException(401, "wrong user name or password")
                if not allowed:
                    # Counted as a failure: the password alone doesn't log in here.
                    log.warning("login_refused", extra={"user_id": user.id, "reason": "password_login_off"})
                    raise HTTPException(403, "password login is off for this user: log in with a passkey")
                succeeded()
            return self.log_in(request, response, user, "password")

        @router.delete("/api/session", status_code=204)
        def logout(request: Request, response: Response) -> None:
            token = request.cookies.get(COOKIE)
            if token:
                try:
                    self.accounts.end_session(token)
                except OSError as exc:
                    # Disk full: at least this browser forgets the session.
                    log.warning("session_write_failed", extra={"error": str(exc)[:200]})
            response.delete_cookie(COOKIE, path="/")

        @router.post("/api/session/passkey/options")
        def passkey_login_options(request: Request) -> dict:
            self.passkey_origin()
            self.count(self.options_throttle, None, request, "logins at the same time")
            options, challenge = passkeys.authentication_options(self.settings.passkey_rp_id)
            return {"ticket": self.new_ticket("login", None, challenge), "options": options}

        @router.post("/api/session/passkey")
        def passkey_login(body: PasskeyAnswer, request: Request, response: Response) -> dict:
            self.passkey_origin()
            ticket = self.challenges.take(body.ticket, "login")
            if ticket is None:
                raise HTTPException(401, "the login took too long, start again")
            with self.attempt(None, request, "failed logins") as succeeded:
                user_id = passkeys.authenticate(
                    self.accounts, self.settings.passkey_rp_id, self.settings.web_public_url, body.credential, ticket.challenge
                )
                user = self.accounts.user(user_id) if user_id is not None else None
                if user is None:
                    log.warning("passkey_failed", extra={"client": self.client_of(request)})
                    raise HTTPException(401, "the passkey was not accepted")
                succeeded()
            return self.log_in(request, response, user, "passkey")

        # ---- logged in ---------------------------------------------------

        @router.get("/api/status/details")
        def status_details(user: CurrentUser) -> dict:
            return self.details(user)

        # ---- documents from the browser (ingress/upload.py) --------------

        @router.get("/api/upload")
        def upload_choices(_: CurrentUser) -> dict:
            targets = [{"id": name, "label": LABELS[name]} for name in active_targets(self.settings)]
            return {"targets": targets, "max_mb": self.settings.api_max_upload_mb}

        @router.post("/api/upload", status_code=202)
        async def upload(user: CurrentUser, request: Request, target: str = "", filename: str = "", parts: str = "") -> dict:
            # `parts`: the sizes of several images sent as one body, to become one document.
            stored = await self.uploads.accept(request, target, filename, parts)
            log.info("web document stored", extra={"user_id": user.id, "target": target})
            return stored

        def admin(user: CurrentUser) -> User:
            # The log names files and documents, and a fill run overwrites
            # documents and costs money: only the admin.
            if not user.admin:
                raise HTTPException(403, "only the admin (the first user) may do this")
            return user

        Admin = Annotated[User, Depends(admin)]

        # Mail accounts and cloud folders.
        ingress_routes.add_routes(router, self, admin)

        @router.get("/api/log")
        def log_lines(_: Admin, since: Annotated[int, Query(ge=0)] = 0) -> dict:
            lines, last, gap = logging_setup.BUFFER.since(since)
            return {"boot": logging_setup.BUFFER.boot, "lines": [{"seq": seq, "line": line} for seq, line in lines], "last": last, "gap": gap}

        @router.get("/api/log/download")
        def log_download(_: Admin) -> Response:
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            return Response(
                logging_setup.BUFFER.text(),
                media_type="application/x-ndjson",
                headers={"Content-Disposition": f'attachment; filename="documentbutler-{stamp}.log"'},
            )

        # ---- filling in documents already in Paperless (backfill.py) ------

        @router.get("/api/fill")
        def fill_view(_: Admin) -> dict:
            return self.fill_state()

        @router.post("/api/fill/estimate")
        def fill_estimate(body: FillRequest, _: Admin) -> dict:
            profile, selection, choice = self.fill_choices(body, apply=False)
            with self.filling(profile) as (filler, clients):
                chat = backfill.claude_chat(clients, profile)
                catalog = filler.catalog()
                documents = backfill.select(filler, catalog, selection, choice)
                return backfill.estimate(filler, catalog, documents, chat.llm_model)

        @router.post("/api/fill/preview")
        def fill_preview(body: FillRequest, _: Admin) -> dict:
            if body.mode is None:
                # What the run leaves depends on it: the preview shows one or the other.
                raise HTTPException(400, "say whether to fill only empty fields or to overwrite")
            profile, selection, choice = self.fill_choices(body, apply=False)
            self.not_held(profile)
            with self.filling(profile) as (filler, clients):
                chat = pick(clients, profile.chat)
                ids = backfill.sample(filler, filler.catalog(), selection, choice)
                return {"results": list(fill.dry_run(filler, ids, chat, choice))}

        @router.post("/api/fill/start")
        def fill_start(body: FillStart, user: Admin, request: Request) -> dict:
            profile, selection, choice = self.fill_choices(body, apply=True)
            self.confirm_password(request, user, body.password)
            log.info("fill_run_started", extra={"user_id": user.id, "profile": profile.name})
            return self.start_fill(profile, selection, choice)

        @router.post("/api/fill/resume")
        def fill_resume(body: FillProfile, user: Admin, request: Request) -> dict:
            profile = self.fill_profile(body.profile)
            self.confirm_password(request, user, body.password)
            # The stopped batch is written with the choice it was sent with.
            return self.start_fill(profile, None, fill.RunChoice(progress_tag=backfill.PROGRESS_TAG))

        @router.post("/api/fill/stop")
        def fill_stop(user: Admin) -> dict:
            self.fill_jobs.stop()
            log.info("fill_run_stopped", extra={"user_id": user.id})
            return self.fill_state()

        @router.post("/api/fill/abandon")
        def fill_abandon(body: FillProfile, user: Admin, request: Request) -> dict:
            profile = self.fill_profile(body.profile)
            self.confirm_password(request, user, body.password)
            with self.filling(profile) as (filler, clients):
                run = backfill.Run(filler, backfill.claude_chat(clients, profile), fill.RunChoice(), backfill.state_path(self.settings.work_dir, profile.name))
                return {"abandoned": run.abandon(), **self.fill_state()}

        @router.post("/api/fill/retag")
        def fill_retag(body: FillRetag, user: Admin, request: Request) -> dict:
            profile = self.fill_profile(body.profile)
            self.confirm_password(request, user, body.password)
            if self.fill_jobs.busy():
                raise HTTPException(409, "a fill run is going on; swap the tag when it is done")
            with self.filling(profile) as (filler, _clients):
                return {"documents": backfill.retag(filler, filler.catalog(), body.old, body.new)}

        @router.get("/api/settings")
        def settings_view(user: CurrentUser) -> dict:
            return self.settings_json(user)

        @router.put("/api/settings")
        def save_settings(body: SettingsChange, user: CurrentUser, request: Request, background: BackgroundTasks) -> dict:
            # The settings decide where documents and keys go: only the admin
            # changes them, and a stolen session alone can't.
            if not user.admin:
                raise HTTPException(403, "only the admin (the first user) changes the settings")
            self.confirm_password(request, user, body.password)
            changed, needed = self.save_settings(user, body.changes)
            restart = needed and self.restart is not None
            if restart:
                background.add_task(self.restart_now)  # after the answer has gone out
            # needs_restart without a restart: the settings take effect at the next start.
            return {"changed": changed, "restart": restart, "needs_restart": needed}

        @router.get("/api/account")
        def account(user: CurrentUser) -> dict:
            return self.account_json(user)

        @router.post("/api/account/password", status_code=204)
        def change_password(body: PasswordChange, user: CurrentUser, request: Request, response: Response) -> None:
            checked_hash = self.confirm_password(request, user, body.current)
            try:
                new_hash = self.accounts.set_password(user.id, body.new, checked_hash)
            except AccountError as exc:
                raise HTTPException(400, str(exc)) from None
            # Every session ended with the change; this one goes on with a new token.
            session = self.accounts.start_session(user.id, self.settings.web_session_days, new_hash)
            if session is not None:  # None: changed once more meanwhile
                self.set_cookie(request, response, session)
            log.info("password_changed", extra={"user_id": user.id})

        @router.put("/api/account/password-login")
        def password_login(body: PasswordLogin, user: CurrentUser, request: Request) -> dict:
            self.confirm_password(request, user, body.password)
            try:
                self.accounts.set_password_login(user.id, body.enabled)
            except AccountError as exc:
                raise HTTPException(409, str(exc)) from None
            log.info("password_login_changed", extra={"user_id": user.id, "enabled": body.enabled})
            return self.account_json(user)

        @router.post("/api/account/passkeys/options")
        def passkey_register_options(body: PasswordConfirm, user: CurrentUser, request: Request) -> dict:
            self.passkey_origin()
            self.confirm_password(request, user, body.password)
            options, challenge = passkeys.registration_options(self.accounts, self.settings.passkey_rp_id, user.id, user.name)
            return {"ticket": self.new_ticket("register", user.id, challenge), "options": options}

        @router.post("/api/account/passkeys", status_code=201)
        def add_passkey(body: PasskeyIn, user: CurrentUser, request: Request) -> dict:
            self.passkey_origin()
            ticket = self.challenges.take(body.ticket, "register")
            if ticket is None or ticket.user_id != user.id:
                raise HTTPException(400, "this took too long, start again")
            try:
                passkey = passkeys.register(
                    self.accounts, self.settings.passkey_rp_id, self.settings.web_public_url, user.id,
                    body.credential, ticket.challenge, body.name,
                )
            except passkeys.PasskeyError as exc:
                raise HTTPException(400, str(exc)) from None
            # Someone who knew the password may be logged in: a new passkey
            # ends the user's other sessions.
            token = request.cookies.get(COOKIE, "")
            self.accounts.end_other_sessions(user.id, token)
            log.info("passkey_added", extra={"user_id": user.id, "passkey_id": passkey["id"]})
            return self.account_json(user)

        @router.delete("/api/account/passkeys/{passkey_id}")
        def remove_passkey(passkey_id: str, body: PasswordConfirm, user: CurrentUser, request: Request) -> dict:
            self.confirm_password(request, user, body.password)
            try:
                removed = self.accounts.remove_passkey(user.id, passkey_id)
            except AccountError as exc:
                raise HTTPException(409, str(exc)) from None
            if not removed:
                raise HTTPException(404, "passkey not found")
            log.info("passkey_removed", extra={"user_id": user.id, "passkey_id": passkey_id})
            return self.account_json(user)

        return router
