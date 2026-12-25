"""Users, passwords and login sessions of the web interface.

Users are made with `docker exec <container> documentbutler user add NAME`;
there is no page that creates the first one. Everything lives in two small
JSON files under WORK_DIR/web (mode 600): users.json with the password
hashes and passkeys, sessions.json with the SHA-256 of each session token,
so a copy of the folder can't be used to log in. The web server and the
`docker exec` commands are different processes: every change takes a file
lock, reads the file again, and replaces it in one rename.

Passwords are hashed with scrypt from the standard library.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import hmac
import json
import logging
import re
import secrets
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .fileio import locked, write_private

log = logging.getLogger(__name__)

# scrypt cost after OWASP's Password Storage Cheat Sheet: 128 MiB per hash.
# Hashes stored with weaker parameters still work and are replaced on the
# next login.
_N, _R, _P = 2**17, 8, 1
# 128 * n * r * p bytes plus a little; Python's default limit (32 MiB) and
# exactly 128 MiB both refuse it.
_MAXMEM = 256 * 1024 * 1024
# One hash at a time, so parallel logins can't exhaust the memory, and only a
# few requests wait for their turn, so a flood of logins can't hold every
# worker thread of the server.
_HASH_LOCK = threading.Lock()
_HASH_SLOTS = threading.BoundedSemaphore(4)
# Whether this thread holds a slot already: one password check keeps its
# slot for all of its hashes, so it can't be refused halfway.
_SLOT_HELD = threading.local()

MIN_PASSWORD_LENGTH = 10
MAX_PASSWORD_LENGTH = 1024
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]{0,63}$")
# Older sessions make room for new ones beyond this; the file stays small.
MAX_SESSIONS = 1000
# A session is extended (and the file written) at most this often.
EXTEND_AFTER = timedelta(hours=1)
# After an extension that couldn't be written (disk full), the next try waits this long (seconds).
EXTEND_PAUSE = 300.0
PASSKEY_NAME_MAX = 60
MAX_PASSKEYS = 20


class AccountError(ValueError):
    """A user name, password or change that can't be used; the text says why."""


class Busy(Exception):
    """Too many passwords waiting to be hashed, or not enough memory for one; try again in a moment."""


class StoreUnreadable(RuntimeError):
    """A file under WORK_DIR/web can't be parsed; the log says which."""


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def now() -> str:
    return iso(datetime.now(timezone.utc))


def iso(moment: datetime) -> str:
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _parse(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


# ---- passwords -----------------------------------------------------------

# A hash at the current cost that matches no password, checked when the user
# name is unknown, so a wrong name takes as long as a wrong password.
_DUMMY_HASH = f"scrypt${_N}${_R}${_P}${_b64(secrets.token_bytes(16))}${_b64(secrets.token_bytes(32))}"


@contextmanager
def _hash_slot() -> Iterator[None]:
    if getattr(_SLOT_HELD, "held", False):
        yield
        return
    if not _HASH_SLOTS.acquire(blocking=False):
        raise Busy
    _SLOT_HELD.held = True
    try:
        yield
    finally:
        _SLOT_HELD.held = False
        _HASH_SLOTS.release()


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int, dklen: int) -> bytes:
    with _hash_slot(), _HASH_LOCK:
        try:
            return hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p, maxmem=_MAXMEM, dklen=dklen)
        except (ValueError, MemoryError) as exc:
            # Out of memory, scrypt raises ValueError: that says nothing
            # about the password, so it must not count as a wrong one.
            log.warning("password_hashing_failed", extra={"error": f"{type(exc).__name__}: {exc}"[:200]})
            raise Busy from exc


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = _scrypt(password, salt, _N, _R, _P, 32)
    return f"scrypt${_N}${_R}${_P}${_b64(salt)}${_b64(digest)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt, digest = stored.split("$")
        expected, salt_bytes, cost = base64.b64decode(digest), base64.b64decode(salt), (int(n), int(r), int(p))
    except (ValueError, TypeError):
        return False  # not a hash this code wrote
    if scheme != "scrypt" or cost[0] < 2 or cost[0] & (cost[0] - 1) or min(cost) < 1:
        return False  # scrypt would refuse these with the ValueError it also uses for memory
    return hmac.compare_digest(_scrypt(password, salt_bytes, *cost, len(expected)), expected)


def _weaker_than_current(stored: str) -> bool:
    try:
        _, n, r, p, _, _ = stored.split("$")
        return int(n) < _N or int(r) < _R or int(p) < _P
    except ValueError:
        return False


def check_name(name: str) -> str:
    name = name.strip()
    if not NAME.match(name):
        raise AccountError("user names are 1-64 letters, digits, '.', '_', '-' or '@', starting with a letter or digit")
    return name


def check_password(password: str) -> str:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise AccountError(f"the password must have at least {MIN_PASSWORD_LENGTH} characters")
    if len(password) > MAX_PASSWORD_LENGTH:
        raise AccountError("the password is too long")
    return password


# ---- the files -----------------------------------------------------------


class JsonFile:
    """One small JSON file, read again only when it changed on disk."""

    def __init__(self, path: Path, empty: dict) -> None:
        self.path = path
        self.empty = empty
        self._seen: tuple[int, int, int] | None = None
        self._data: dict = copy.deepcopy(empty)
        self._broken = False
        self._lock = threading.Lock()

    def load(self, fresh: bool = False) -> dict:
        """The file's data; callers must not change it (see Accounts._change).

        `fresh` reads the file whatever the cache says: a change must start
        from what is on disk, not from what a parallel reader cached.
        """
        with self._lock:
            try:
                stat = self.path.stat()
            except FileNotFoundError:
                self._seen, self._data, self._broken = None, copy.deepcopy(self.empty), False
                return self._data
            seen = (stat.st_mtime_ns, stat.st_size, stat.st_ino)
            if fresh or seen != self._seen:
                try:
                    data = json.loads(self.path.read_text(encoding="utf-8"))
                    if not isinstance(data, dict):
                        raise ValueError("not a JSON object")
                    self._data, self._broken = data, False
                except OSError as exc:
                    # Says nothing about the file: the next load tries again.
                    if not self._broken:
                        log.error("web file unreadable", extra={"file": self.path.name, "error": f"{type(exc).__name__}: {exc}"[:200]})
                    self._broken, self._seen = True, None
                    raise StoreUnreadable(f"{self.path.name} can't be read") from exc
                except ValueError as exc:
                    if not self._broken or seen != self._seen:  # once per version of the file
                        log.error("web file unreadable", extra={"file": self.path.name, "error": f"{type(exc).__name__}: {exc}"[:200]})
                    self._broken = True
                self._seen = seen
            if self._broken:
                raise StoreUnreadable(f"{self.path.name} can't be read")
            return self._data

    def save(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_private(self.path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        stat = self.path.stat()
        with self._lock:  # what was just written needs no second read
            self._seen, self._data, self._broken = (stat.st_mtime_ns, stat.st_size, stat.st_ino), data, False


@dataclass(frozen=True)
class User:
    id: int
    name: str
    admin: bool
    password_login: bool
    passkeys: int
    created_at: str
    # What the password was checked against; only authenticate() fills it.
    checked_hash: str = field(default="", repr=False, compare=False)


def _user(row: dict) -> User:
    return User(
        row["id"],
        row["name"],
        bool(row.get("admin")),
        row.get("password_login", True),
        len(row.get("passkeys", [])),
        row.get("created_at", ""),
    )


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Accounts:
    """The users and sessions under one folder (WORK_DIR/web)."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self._users = JsonFile(folder / "users.json", {"users": []})
        self._sessions = JsonFile(folder / "sessions.json", {"sessions": []})
        self._extend_paused_until = 0.0

    def _locked(self):
        """Exclusive against this process's threads and other processes (`docker exec`)."""
        return locked(self.folder / ".lock")

    @contextmanager
    def _change(self, which: JsonFile) -> Iterator[dict]:
        """The current data to change in place; written when the block ends without an error.

        Must run inside _locked(), which makes the read and the write one step.
        """
        original = which.load(fresh=True)
        data = copy.deepcopy(original)
        yield data
        if data != original:  # nothing written when nothing changed
            which.save(data)

    # ---- users -----------------------------------------------------------

    def users(self) -> list[User]:
        return [_user(row) for row in self._users.load().get("users", [])]

    def user(self, user_id: int) -> User | None:
        row = self._row(self._users.load(), user_id)
        return _user(row) if row else None

    @staticmethod
    def _row(data: dict, user_id: int) -> dict | None:
        return next((u for u in data.get("users", []) if u.get("id") == user_id), None)

    @staticmethod
    def _named(data: dict, name: str) -> dict | None:
        return next((u for u in data.get("users", []) if u.get("name") == name), None)

    def _require(self, data: dict, user_id: int) -> dict:
        row = self._row(data, user_id)
        if row is None:
            raise AccountError("the user is gone")
        return row

    def _require_named(self, data: dict, name: str) -> dict:
        row = self._named(data, name)
        if row is None:
            raise AccountError(f"no user named {name!r}")
        return row

    def add_user(self, name: str, password: str) -> User:
        """Add a user; the first one is the admin."""
        name = check_name(name)
        check_password(password)
        password_hash = hash_password(password)  # outside the file lock: it takes a moment
        with self._locked(), self._change(self._users) as data:
            users = data.setdefault("users", [])
            if self._named(data, name):
                raise AccountError(f"a user named {name!r} exists already")
            stamp = now()
            row = {
                "id": max((u["id"] for u in users), default=0) + 1,
                "name": name,
                "admin": not users,
                "password_hash": password_hash,
                "password_login": True,
                "webauthn_id": None,
                "passkeys": [],
                "created_at": stamp,
                "updated_at": stamp,
            }
            users.append(row)
        return _user(row)

    def remove_user(self, name: str) -> User:
        with self._locked():
            with self._change(self._users) as data:
                row = self._require_named(data, name)
                data["users"].remove(row)
                if row.get("admin") and data["users"] and not any(u.get("admin") for u in data["users"]):
                    # Someone must still be able to change the settings: the oldest user.
                    min(data["users"], key=lambda u: u["id"])["admin"] = True
                # Before the users are written, here and below: on a disk that
                # fills up in between, no old session outlasts the change.
                self._end_sessions(row["id"])
        return _user(row)

    def reset_user(self, name: str, password: str) -> User:
        """A new password, password login on again, every session ended: the way back in."""
        check_password(password)
        password_hash = hash_password(password)
        with self._locked():
            with self._change(self._users) as data:
                row = self._require_named(data, name)
                row.update(password_hash=password_hash, password_login=True, updated_at=now())
                self._end_sessions(row["id"])
        return _user(row)

    def set_password(self, user_id: int, password: str, checked_hash: str = "") -> str:
        """Change a password, end every session of that user, and return the
        new hash. With `checked_hash` refused when the password was changed
        since that one was checked."""
        check_password(password)
        password_hash = hash_password(password)
        with self._locked():
            with self._change(self._users) as data:
                row = self._require(data, user_id)
                if checked_hash and row.get("password_hash") != checked_hash:
                    raise AccountError("the current password is wrong")
                row.update(password_hash=password_hash, updated_at=now())
                self._end_sessions(user_id)
        return password_hash

    def set_password_login(self, user_id: int, enabled: bool) -> User:
        """Password login on or off; off only while the user has a passkey."""
        with self._locked(), self._change(self._users) as data:
            row = self._require(data, user_id)
            if not enabled and not row.get("passkeys"):
                raise AccountError("add a passkey before you switch password login off")
            row.update(password_login=enabled, updated_at=now())
        return _user(row)

    def authenticate(self, name: str, password: str) -> tuple[User | None, bool]:
        """(the user, True) for a right password, (None, False) for a wrong
        name or password. A right password of a user whose password login is
        off gives (the user, False).

        Every call pays at least one hash at the current cost, so the time
        tells nothing about the name. Raises Busy when too many passwords
        wait to be hashed: then nothing was checked.
        """
        # The hashes hold one slot together; the file write comes after.
        with _hash_slot():
            row = self._named(self._users.load(), name.strip())
            if row is None:
                verify_password(password, _DUMMY_HASH)
                return None, False
            stored = row.get("password_hash", "")
            weaker = _weaker_than_current(stored)
            if not verify_password(password, stored):
                # A weaker hash is quicker to check: without this, the time of
                # a wrong password would tell that the name exists.
                if weaker:
                    try:
                        verify_password(password, _DUMMY_HASH)
                    except Busy:
                        pass  # the password was checked and is wrong: that counts
                return None, False
            new_hash = None
            if weaker:
                try:
                    new_hash = hash_password(password)
                except Busy:
                    # Not enough memory: the login still counts, the next one
                    # tries again.
                    log.warning("password_rehash_failed", extra={"user_id": row["id"]})
        if new_hash is not None:
            with self._locked(), self._change(self._users) as data:
                current = self._row(data, row["id"])
                # Unless the password changed in the meantime: then the one
                # just checked is no longer valid.
                if current is None or current.get("password_hash") != stored:
                    return None, False
                current.update(password_hash=new_hash, updated_at=now())
        user = replace(_user(row), checked_hash=new_hash or stored)
        return user, user.password_login

    def verify(self, user_id: int, password: str) -> str | None:
        """The current password of a logged-in user, also while password login
        is off: the hash it matched, or None."""
        row = self._row(self._users.load(), user_id)
        if row is None:
            return None
        user, _ = self.authenticate(row["name"], password)
        return user.checked_hash if user is not None and user.id == user_id else None

    # ---- passkeys --------------------------------------------------------

    def user_handle(self, user_id: int) -> str:
        """The random ID (base64url) a passkey keeps for its user; never the name."""
        with self._locked(), self._change(self._users) as data:
            row = self._require(data, user_id)
            if not row.get("webauthn_id"):
                row["webauthn_id"] = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii").rstrip("=")
            return row["webauthn_id"]

    def passkeys(self, user_id: int) -> list[dict]:
        row = self._row(self._users.load(), user_id)
        return [dict(p) for p in row.get("passkeys", [])] if row else []

    def add_passkey(self, user_id: int, credential_id: str, public_key: str, sign_count: int, transports: list[str], name: str) -> dict:
        name = " ".join(name.split())
        if not name or len(name) > PASSKEY_NAME_MAX:
            raise AccountError(f"name the passkey with 1 to {PASSKEY_NAME_MAX} characters")
        with self._locked(), self._change(self._users) as data:
            if any(p.get("credential_id") == credential_id for u in data.get("users", []) for p in u.get("passkeys", [])):
                raise AccountError("this passkey is registered already")
            row = self._require(data, user_id)
            if len(row.get("passkeys", [])) >= MAX_PASSKEYS:
                raise AccountError(f"at most {MAX_PASSKEYS} passkeys per user")
            stamp = now()
            passkey = {
                "id": secrets.token_hex(8),
                "name": name,
                "credential_id": credential_id,
                "public_key": public_key,
                "sign_count": sign_count,
                "transports": transports,
                "created_at": stamp,
                "last_used_at": None,
            }
            row.setdefault("passkeys", []).append(passkey)
            row["updated_at"] = stamp
        return dict(passkey)

    def remove_passkey(self, user_id: int, passkey_id: str) -> bool:
        with self._locked(), self._change(self._users) as data:
            row = self._row(data, user_id)
            keys = row.get("passkeys", []) if row else []
            found = next((p for p in keys if p.get("id") == passkey_id), None)
            if found is None:
                return False
            if len(keys) == 1 and not row.get("password_login", True):
                raise AccountError("switch password login on before you remove your last passkey")
            keys.remove(found)
            row["updated_at"] = now()
        return True

    def credential(self, credential_id: str) -> tuple[dict, dict] | None:
        """(user row, passkey) for a credential id, copies; None when unknown."""
        if not credential_id.isascii():
            return None  # no base64url, so nobody's; compare_digest takes ASCII text only
        for row in self._users.load().get("users", []):
            for passkey in row.get("passkeys", []):
                if hmac.compare_digest(passkey.get("credential_id", ""), credential_id):
                    return copy.deepcopy(row), dict(passkey)
        return None

    def passkey_used(self, user_id: int, passkey_id: str, sign_count: int) -> None:
        with self._locked(), self._change(self._users) as data:
            row = self._row(data, user_id)
            for passkey in row.get("passkeys", []) if row else []:
                if passkey.get("id") == passkey_id:
                    passkey.update(sign_count=sign_count, last_used_at=now())

    # ---- sessions --------------------------------------------------------

    def start_session(self, user_id: int, days: int, checked_hash: str = "") -> str | None:
        """A new session's token. With `checked_hash` (a login by password)
        None when the password was changed since it was checked: the change
        ended the user's sessions, and this one must not outlast it."""
        token = secrets.token_urlsafe(32)
        moment = datetime.now(timezone.utc)
        with self._locked(), self._change(self._sessions) as data:
            if checked_hash:
                row = self._row(self._users.load(fresh=True), user_id)
                if row is None or row.get("password_hash") != checked_hash:
                    return None
            current = iso(moment)
            # Expired sessions are cleared here rather than by a timer.
            sessions = [s for s in data.get("sessions", []) if s.get("expires_at", "") > current]
            sessions.sort(key=lambda s: s.get("last_seen_at", ""))
            sessions = sessions[-(MAX_SESSIONS - 1):]
            sessions.append(
                {
                    "sha256": _token_hash(token),
                    "user_id": user_id,
                    "created_at": current,
                    "last_seen_at": current,
                    "expires_at": iso(moment + timedelta(days=days)),
                }
            )
            data["sessions"] = sessions
        return token

    def end_session(self, token: str) -> None:
        digest = _token_hash(token)
        with self._locked(), self._change(self._sessions) as data:
            data["sessions"] = [s for s in data.get("sessions", []) if s.get("sha256") != digest]

    def _end_sessions(self, user_id: int) -> None:
        """Every session of a user; inside _locked()."""
        with self._change(self._sessions) as data:
            data["sessions"] = [s for s in data.get("sessions", []) if s.get("user_id") != user_id]

    def end_other_sessions(self, user_id: int, token: str) -> None:
        digest = _token_hash(token)
        with self._locked(), self._change(self._sessions) as data:
            data["sessions"] = [
                s for s in data.get("sessions", []) if s.get("user_id") != user_id or s.get("sha256") == digest
            ]

    def session_user(self, token: str, days: int) -> tuple[User | None, bool]:
        """The user a session token belongs to, and whether the session was just
        extended (the caller then sends the cookie again, so both expire together)."""
        digest = _token_hash(token)
        found = next((s for s in self._sessions.load().get("sessions", []) if hmac.compare_digest(s.get("sha256", ""), digest)), None)
        if found is None:
            return None, False
        moment = datetime.now(timezone.utc)
        if found.get("expires_at", "") <= iso(moment):
            return None, False  # start_session() clears it away
        user = self.user(found["user_id"])
        if user is None:
            return None, False
        try:
            stale = _parse(found["last_seen_at"]) < moment - EXTEND_AFTER
        except (KeyError, ValueError):
            stale = True
        if not stale or time.monotonic() < self._extend_paused_until:
            return user, False
        # A sliding expiry, written at most once an hour to keep reads cheap.
        try:
            with self._locked(), self._change(self._sessions) as data:
                for session in data.get("sessions", []):
                    if session.get("sha256") == digest:
                        session.update(last_seen_at=iso(moment), expires_at=iso(moment + timedelta(days=days)))
        except OSError as exc:
            # A full or read-only disk logs nobody out: the session stays
            # valid until its old expiry.
            self._extend_paused_until = time.monotonic() + EXTEND_PAUSE
            log.warning("session_write_failed", extra={"error": str(exc)[:200]})
            return user, False
        return user, True


class LoginThrottle:
    """Limits password guesses per account and per client address.

    The account limit is what holds: the client address can be forged
    through X-Forwarded-For, the user name being guessed can't be changed.
    The price is that someone can lock an account for a while by guessing
    wrong on purpose. Every attempt is counted before the password is
    checked, so parallel requests can't all slip under the limit; a
    successful one is taken back. Kept in memory; a restart clears it.
    """

    MAX_KEYS = 10_000

    def __init__(self, per_account: int = 5, per_client: int = 20, window: float = 900.0) -> None:
        self.per_account = per_account
        self.per_client = per_client
        self.window = window
        self._attempts: dict[str, list[float]] = {}
        self._swept = 0.0
        self._lock = threading.Lock()

    def _keys(self, name: str | None, client: str) -> list[tuple[str, int]]:
        # None: the account isn't known yet (a passkey login without a name).
        keys = [("client:" + client, self.per_client)]
        if name is not None:
            keys.insert(0, ("user:" + name.strip().casefold(), self.per_account))
        return keys

    def _recent(self, key: str, moment: float) -> list[float]:
        recent = [t for t in self._attempts.get(key, []) if moment - t < self.window]
        if recent:
            self._attempts[key] = recent
        else:
            self._attempts.pop(key, None)
        return recent

    def _limit(self, key: str) -> int:
        return self.per_account if key.startswith("user:") else self.per_client

    def _sweep(self, moment: float) -> None:
        """Drop keys that were never seen again, so rotating addresses can't
        fill the memory. A key at its limit is a lock and is never dropped
        to make room: filling the table with made-up names must not free a
        locked account (begin() refuses new keys while the table is full)."""
        if moment - self._swept < (1 if len(self._attempts) >= self.MAX_KEYS else 60):
            return
        self._swept = moment
        for key in list(self._attempts):
            self._recent(key, moment)
        if len(self._attempts) >= self.MAX_KEYS:
            open_keys = [k for k, v in self._attempts.items() if len(v) < self._limit(k)]
            open_keys.sort(key=lambda k: self._attempts[k][-1])
            for key in open_keys[: max(0, len(self._attempts) - self.MAX_KEYS // 2)]:
                del self._attempts[key]

    def begin(self, name: str | None, client: str) -> tuple[int, float | None]:
        """Count an attempt. Returns (seconds to wait, None) when it is refused,
        or (0, token) when it may go ahead; pass the token to succeeded()."""
        with self._lock:
            moment = time.monotonic()
            self._sweep(moment)
            keys = self._keys(name, client)
            if len(self._attempts) + sum(k not in self._attempts for k, _ in keys) > self.MAX_KEYS:
                return 60, None  # full of locks: refuse rather than drop one
            wait = 0
            for key, limit in keys:
                recent = self._recent(key, moment)
                if len(recent) >= limit:
                    wait = max(wait, max(1, int(self.window - (moment - recent[-limit]))))
            if wait:
                return wait, None
            for key, _ in keys:
                self._attempts.setdefault(key, []).append(moment)
            return 0, moment

    def succeeded(self, name: str | None, client: str, token: float) -> None:
        """Take back the attempt of a correct password."""
        with self._lock:
            for key, _ in self._keys(name, client):
                entries = self._attempts.get(key)
                if entries and token in entries:
                    entries.remove(token)
                    if not entries:
                        del self._attempts[key]
