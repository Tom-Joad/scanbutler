"""The web interface's routes for the mail accounts and cloud folders (the page "Sources").

Only the admin gets here. Stored secrets never leave the server, except to the
address they were entered for. The current password is asked for wherever a
stolen session could otherwise do lasting damage or read mail:

- saving, deleting and signing in decide where documents come from and go to;
- a preview of a saved account shows senders and subjects of its mailbox.

A test needs none: it only lists folder names, and it sends the stored
password only to the stored address (store.candidate). Neither does a preview
of an account that isn't saved yet: whoever asks has just entered its password.
"""

import copy
import logging
import os
import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from ..accounts import MAX_PASSWORD_LENGTH, User
from . import graph_auth, sources
from .deliver import active_targets
from .fetcher import Fetcher
from .model import Account, SourceError, Unavailable
from .rules import DEFAULT_EXCLUDE
from .state import StateLost
from .store import AccountStore, Refused, StoreUnreadable, view
from .upload import LABELS

if TYPE_CHECKING:
    from ..web import WebUI

log = logging.getLogger(__name__)

# Tests and previews at the same time: each holds a worker thread for up to a minute.
MAX_CHECKS = 2

Password = Annotated[str, Field(max_length=MAX_PASSWORD_LENGTH)]


class Confirm(BaseModel):
    password: Password


class Change(Confirm):
    account: dict[str, Any]  # checked by the store


class Candidate(BaseModel):
    account: dict[str, Any]
    password: Password = ""


@contextmanager
def _answers() -> Iterator[None]:
    """The ingress's own errors as answers the page can show; their texts are made for it."""
    try:
        yield
    except StoreUnreadable as exc:
        raise _error(503, exc) from None
    except Refused as exc:
        raise _error(400, exc) from None
    except Unavailable as exc:
        raise _error(502, exc) from None
    except SourceError as exc:  # a refused login too: a 401 would mean the web interface's own
        raise _error(400, exc) from None
    except (StateLost, sqlite3.Error) as exc:
        log.error("ingress state not readable", extra={"error": type(exc).__name__})
        raise HTTPException(503, "the record of what was fetched can't be read right now; try again, or see the log") from None


def _error(status: int, exc: Exception) -> HTTPException:
    return HTTPException(status, str(exc).rstrip(". "))  # the page ends the sentence


# ---- sign-in with a code -------------------------------------------------


@dataclass
class _Pending:
    account: Account  # as it was when the sign-in began
    login: graph_auth.DeviceLogin
    polling: threading.Lock = field(default_factory=threading.Lock)


class Logins:
    """The sign-ins people are in the middle of, one per account. The page sees the code to type in and nothing else."""

    def __init__(self, store: AccountStore) -> None:
        self._store = store
        self._lock = threading.Lock()
        self._pending: dict[str, _Pending] = {}

    def start(self, account: Account) -> dict:
        pending = _Pending(account, graph_auth.start_login(account))
        with self._lock:
            for old in [key for key, other in self._pending.items() if self._expired(other)]:
                del self._pending[old]
            self._pending[account.id] = pending
        return self._waiting(pending)

    def poll(self, account_id: str) -> dict:
        """`state`: none (no sign-in going on), waiting, signed_in or failed, with what the page needs to show it."""
        with self._lock:
            pending = self._pending.get(account_id)
        if pending is None:
            return {"state": "none"}
        if not pending.polling.acquire(blocking=False):
            return self._waiting(pending)  # another tab is asking
        try:
            return self._poll(pending)
        finally:
            pending.polling.release()

    def _poll(self, pending: _Pending) -> dict:
        with self._lock:
            if self._pending.get(pending.account.id) is not pending:
                return {"state": "none"}  # finished or started again meanwhile
        if self._expired(pending):
            return self._failed(pending, "The code has expired. Please start again")
        if self._current(pending) is None:
            return self._failed(pending, "The account was changed meanwhile. Please start again")
        try:
            secrets = graph_auth.poll_login(pending.account, pending.login.device_code)
        except Unavailable as exc:
            return {**self._waiting(pending), "message": str(exc)}
        except SourceError as exc:
            return self._failed(pending, str(exc))
        if secrets is None:
            return self._waiting(pending)
        self.drop(pending.account.id, pending)
        if not all(self._save(pending, name, value) for name, value in secrets.items()):
            return {"state": "failed", "message": "The account was changed meanwhile. Please start again"}
        log.info("ingress sign-in finished", extra={"account": pending.account.name})
        return {"state": "signed_in"}

    def _current(self, pending: _Pending) -> Account | None:
        """The account as it is stored now; None when the sign-in no longer belongs to it."""
        account = self._store.get(pending.account.id)
        return account if account and sources.address(account) == sources.address(pending.account) else None

    def _save(self, pending: _Pending, name: str, value: str) -> bool:
        # A fetch may renew the old token at this moment: the new sign-in replaces that one too.
        for _ in range(3):
            seen = self._current(pending)
            if seen is None:
                return False
            if self._store.set_secret(seen.id, name, value, seen):
                return True
        return False

    def drop(self, account_id: str, only: _Pending | None = None) -> None:
        with self._lock:
            if only is None or self._pending.get(account_id) is only:
                self._pending.pop(account_id, None)

    def _failed(self, pending: _Pending, message: str) -> dict:
        self.drop(pending.account.id, pending)
        return {"state": "failed", "message": message}

    @staticmethod
    def _expired(pending: _Pending) -> bool:
        return pending.login.expires_at <= datetime.now(timezone.utc)

    @staticmethod
    def _waiting(pending: _Pending) -> dict:
        login = pending.login
        return {
            "state": "waiting",
            "user_code": login.user_code,
            "link": login.verification_uri,
            "expires_at": login.expires_at.isoformat(timespec="seconds"),
        }


# ---- routes --------------------------------------------------------------


def _shown(account: Account) -> dict:
    # `since_local`: as a date field takes it, in the zone a date without one is read in.
    return {**view(account), "since_local": f"{datetime.fromisoformat(account.since).astimezone():%Y-%m-%dT%H:%M}"}


def rows_for_status_page(fetcher: Fetcher | None) -> list[dict] | None:
    """Name, state, last fetch and error of each account; None when they can't be read (the page goes on without)."""
    if fetcher is None:
        return []
    try:
        return [{key: row[key] for key in ("name", "state", "last_fetch", "error")} for row in fetcher.status(notes=False)]
    except (StateLost, sqlite3.Error) as exc:
        log.warning("ingress state not readable", extra={"error": type(exc).__name__})
        return None


def add_routes(router: APIRouter, ui: "WebUI", admin: Callable[..., User]) -> None:
    """`admin`: the dependency that lets only the admin pass. The CSRF check is the router's own."""
    fetcher = ui.ingress
    Admin = Annotated[User, Depends(admin)]

    if fetcher is None:  # the web interface without the watcher

        @router.get("/api/sources")
        def unavailable(_: Admin) -> dict:
            return {"available": False}

        return

    store = fetcher.store
    logins = Logins(store)
    checks = threading.BoundedSemaphore(MAX_CHECKS)

    def confirm(request: Request, user: User, password: str) -> None:
        if not password:  # forgotten rather than wrong: not counted
            raise HTTPException(400, "enter your current password")
        ui.confirm_password(request, user, password)

    def existing(account_id: str) -> Account:
        account = store.get(account_id)
        if account is None:
            raise HTTPException(404, "this account doesn't exist any more")
        return account

    @contextmanager
    def checking() -> Iterator[None]:
        if not checks.acquire(blocking=False):
            raise HTTPException(429, "other tests or previews are still running; try again in a moment")
        try:
            with _answers():
                yield
        finally:
            checks.release()

    def status() -> dict:
        with _answers():
            rows = fetcher.status()
        return {"status": rows, "error": store.error}

    @router.get("/api/sources")
    def overview(_: Admin) -> dict:
        kinds = [{**kind, "sign_in": kind["kind"] in graph_auth.SCOPES} for kind in sources.describe()]
        return {
            "available": True,
            "kinds": kinds,
            "accounts": [_shown(account) for account in store.accounts()],
            "targets": [{"id": name, "label": LABELS[name], "active": name in active_targets(ui.settings)} for name in LABELS],
            "default_exclude": list(DEFAULT_EXCLUDE),
            "time_zone": os.environ.get("TZ") or datetime.now().astimezone().tzname(),
            **status(),
        }

    @router.get("/api/sources/status")
    def light(_: Admin) -> dict:
        return status()

    @router.post("/api/sources", status_code=201)
    def create(body: Change, user: Admin, request: Request) -> dict:
        return save({**body.account, "id": ""}, body.password, user, request)

    @router.put("/api/sources/{account_id}")
    def change(account_id: str, body: Change, user: Admin, request: Request) -> dict:
        existing(account_id)
        return save({**body.account, "id": account_id}, body.password, user, request)

    def save(raw: dict, password: str, user: User, request: Request) -> dict:
        confirm(request, user, password)
        with _answers():
            account = store.save(raw, ui.settings)
            fetcher.wake()
            log.info("source_saved", extra={"user_id": user.id, "account_id": account.id})
            return {"account": _shown(account)}

    @router.delete("/api/sources/{account_id}", status_code=204)
    def delete(account_id: str, body: Confirm, user: Admin, request: Request) -> None:
        confirm(request, user, body.password)
        with _answers():
            if not store.delete(account_id):
                raise HTTPException(404, "this account doesn't exist any more")
        logins.drop(account_id)
        fetcher.wake()
        log.info("source_deleted", extra={"user_id": user.id, "account_id": account_id})

    @router.post("/api/sources/{account_id}/fetch")
    def fetch(account_id: str, _: Admin) -> dict:
        existing(account_id)
        with _answers():
            fetcher.fetch_now(account_id)
        return status()

    @router.post("/api/sources/{account_id}/resume")
    def resume(account_id: str, _: Admin) -> dict:
        existing(account_id)
        with _answers():
            fetcher.resume(account_id)
        return status()

    @router.post("/api/sources/test")
    def test(body: Candidate, _: Admin) -> dict:
        # Only what the connection needs: a rule that is half filled in must not stop it.
        raw = {name: body.account[name] for name in ("id", "kind", "settings", "secrets") if name in body.account}
        with checking():
            # Switched off: an input that is off doesn't matter here either.
            return {"folders": fetcher.test({**raw, "enabled": False})}

    @router.post("/api/sources/preview")
    def preview(body: Candidate, user: Admin, request: Request) -> dict:
        if body.account.get("id"):
            confirm(request, user, body.password)
        with checking():
            return {"rows": fetcher.preview(body.account)}

    @router.post("/api/sources/{account_id}/login")
    def start_login(account_id: str, body: Confirm, user: Admin, request: Request) -> dict:
        account = existing(account_id)
        if account.kind not in graph_auth.SCOPES:
            raise HTTPException(400, "accounts of this kind have no sign-in with a code")
        confirm(request, user, body.password)
        with checking():
            return logins.start(copy.deepcopy(account))

    @router.get("/api/sources/{account_id}/login")
    def poll_login(account_id: str, _: Admin) -> dict:
        existing(account_id)
        with _answers():
            answer = logins.poll(account_id)
            if answer["state"] == "signed_in":
                fetcher.resume(account_id)
        return answer
