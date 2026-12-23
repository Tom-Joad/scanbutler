"""The ingress accounts, kept in WORK_DIR/ingress/accounts.json (mode 0600: it holds passwords and tokens).

The file is read again when it changes. One that can't be read is never
written over: the last good list goes on being used, and changes are refused
until someone repairs or removes the file.
"""

from __future__ import annotations

import copy
import json
import logging
import re
import secrets
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, fields
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ..config import Settings
from ..fileio import locked, write_private
from . import sources
from .deliver import active_targets
from .model import MAIL_KINDS, SKIP, TARGETS, Account, Field, Rule, SourceError
from .rules import DEFAULT_EXCLUDE

log = logging.getLogger(__name__)

FORMAT_VERSION = 1
MAX_ACCOUNTS = 50
MAX_NAME = 100
MAX_VALUE = 2000
MAX_MULTILINE = 20000  # a service account's key file
MAX_FOLDERS = 200
MAX_FOLDER = 500
MAX_RULES = 100
MAX_EXCLUDE = 300
MAX_PATTERN = 200
CONDITIONS = ("folder", "sender", "subject", "filename")

_SECRET_NAME = re.compile(r"[a-z0-9_-]{1,64}")
_TYPES = {"str": str, "bool": bool, "int": int, "dict[str, str]": dict, "list[str]": list, "list[Rule]": list}


class Refused(ValueError):
    """A change that can't be made; the message says why, fit for the web interface."""


class StoreUnreadable(Refused):
    """accounts.json is broken, so nothing may be saved to it."""


def _text(value: Any, label: str, limit: int, multiline: bool = False) -> str:
    if not isinstance(value, str):
        raise Refused(f"{label} must be text")
    if len(value) > limit:
        raise Refused(f"{label} is longer than {limit} characters")
    if multiline:
        value = value.replace("\r\n", "\n")
    if any((ord(ch) < 32 or 127 <= ord(ch) < 160 or 0xD800 <= ord(ch) < 0xE000) and not (multiline and ch in "\n\t") for ch in value):
        raise Refused(f"{label} holds a character that can't be used" if multiline else f"{label} must be one line of plain text")
    return value


def _flag(value: Any, label: str) -> bool:
    if not isinstance(value, bool):
        raise Refused(f"{label} must be on or off")
    return value


def _number(value: Any, label: str, low: int, high: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
        raise Refused(f"{label} must be a whole number from {low} to {high}")
    return value


def _items(value: Any, label: str, limit: int) -> list:
    if not isinstance(value, list):
        raise Refused(f"{label} must be a list")
    if len(value) > limit:
        raise Refused(f"{label}: at most {limit} entries")
    return value


def _since(value: Any) -> str:
    text = _text(value, "The start date", 40).strip()
    try:
        # A date without a zone means the container's.
        moment = datetime.fromisoformat(text).astimezone(timezone.utc)
    except (ValueError, OverflowError, OSError):
        raise Refused("The start date is not a valid date") from None
    if moment.year < 1970:
        raise Refused("The start date must be 1970 or later")
    if moment > datetime.now(timezone.utc) + timedelta(days=1):
        raise Refused("The start date is in the future")
    return moment.isoformat(timespec="seconds")


def _target(value: Any, active: list[str], label: str) -> str:
    if value == SKIP:
        return SKIP
    if value not in TARGETS:
        raise Refused(f"{label} must be one of {', '.join((*TARGETS, SKIP))}")
    if value not in active:
        raise Refused(f"{label}: the input {value} is switched off")
    return value


def _rule(raw: Any, number: int, active: list[str]) -> Rule:
    if not isinstance(raw, dict) or set(raw) - {"target", *CONDITIONS}:
        raise Refused(f"Rule {number} can't be read")
    conditions = {name: _text(raw.get(name, ""), f"Rule {number}, {name}", MAX_PATTERN) for name in CONDITIONS}
    conditions = {name: text if text.strip() else "" for name, text in conditions.items()}
    if not any(conditions.values()):
        raise Refused(f"Rule {number} needs a condition; for everything else there is the default target")
    return Rule(target=_target(raw.get("target"), active, f"Rule {number}, target"), **conditions)


def _value(field: Field, value: Any) -> str:
    text = _text(value, field.label, MAX_MULTILINE if field.multiline else MAX_VALUE, field.multiline)
    if not field.secret:  # a password may begin or end with a space
        text = text.strip()
    if text and field.choices and text not in {choice for choice, _ in field.choices}:
        raise Refused(f"{field.label} must be one of {', '.join(label for _, label in field.choices)}")
    return text


def _settings(raw: Any, own: tuple[Field, ...], old: Account | None) -> dict[str, str]:
    if not isinstance(raw, dict):
        raise Refused("The account's settings can't be read")
    known = {f.name: f for f in own if not f.secret}
    if unknown := set(raw) - set(known):
        raise Refused(f"Unknown setting: {str(sorted(map(str, unknown))[0])[:50]}")
    values = {}
    for name, field in known.items():
        if name in raw:
            value = _value(field, raw[name])
        else:
            value = old.settings.get(name, field.default) if old else field.default
        if not value and field.required:
            value = field.default
            if not value:
                raise Refused(f"{field.label} is missing")
        values[name] = value
    return values


def _secrets(raw: Any, own: tuple[Field, ...], old: Account | None, moved: str) -> dict[str, str]:
    """The account's secrets with what was entered. `moved`: the label of the address field that changed, if one did."""
    if not isinstance(raw, dict):
        raise Refused("The account's secrets can't be read")
    known = {f.name: f for f in own if f.secret}
    if unknown := set(raw) - set(known):
        raise Refused(f"Unknown secret: {str(sorted(map(str, unknown))[0])[:50]}")
    stored = dict(old.secrets) if old else {}
    # To another address goes nothing that was entered or received for the old one.
    kept = {} if moved else dict(stored)
    for name, field in known.items():
        value = raw.get(name, "")
        if value is None and not field.required:
            kept.pop(name, None)  # removed on purpose
            continue
        value = _value(field, value or "")
        if value:
            kept[name] = value
        elif moved and stored.get(name):
            raise Refused(f"Enter {field.label} again: {moved} has changed, and it would be sent there")
        elif field.required and not kept.get(name):
            raise Refused(f"{field.label} is missing")
    return kept


def _parse(entry: Any) -> tuple[Account, str]:
    """One account of the file with its revision; ValueError or TypeError when it isn't one."""
    values = {}
    for f in fields(Account):
        value = entry[f.name]
        if type(value) is not _TYPES[f.type]:
            raise TypeError(f"{f.name} has the wrong type")
        values[f.name] = value
    texts = [*values["settings"].values(), *values["secrets"].values(), *values["folders"], *values["exclude"]]
    if not all(isinstance(text, str) for text in texts):
        raise TypeError("a value is not text")
    values["rules"] = [Rule(**{name: str(rule[name]) for name in ("target", *CONDITIONS)}) for rule in values["rules"]]
    return Account(**values), str(entry["revision"])


class AccountStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.RLock()
        self._seen: tuple[int, int, int] | None = None
        self._entries: list[tuple[Account, str]] = []
        # Why the file can't be read now; "" when it can.
        self.error = ""

    # ---- reading ----

    def _load(self) -> list[tuple[Account, str]]:
        try:
            stat = self.path.stat()
            seen = (stat.st_mtime_ns, stat.st_size, stat.st_ino)
            if seen == self._seen:
                self.error = ""  # the good file is back
                return self._entries
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if data["version"] != FORMAT_VERSION:
                raise ValueError(f"version {data['version']!r}")
            entries = [_parse(entry) for entry in data["accounts"]]
        except FileNotFoundError:
            seen, entries = None, []
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            # The exception's text could quote the file, which holds passwords.
            reason = f"line {exc.lineno}" if isinstance(exc, json.JSONDecodeError) else type(exc).__name__
            if not self.error:
                log.error("ingress accounts unreadable", extra={"file": self.path.name, "error": reason})
            self.error = f"{self.path.name} can't be read ({reason}); repair or remove it in WORK_DIR/ingress"
            return self._entries
        self.error = ""
        self._seen, self._entries = seen, entries
        return entries

    def entries(self) -> list[tuple[Account, str]]:
        """Every account with its revision, which changes whenever someone saves it."""
        with self._lock:
            return copy.deepcopy(self._load())

    def accounts(self) -> list[Account]:
        return [account for account, _ in self.entries()]

    def get(self, account_id: str) -> Account | None:
        return next((account for account in self.accounts() if account.id == account_id), None)

    def revision(self, account_id: str) -> str | None:
        with self._lock:
            return next((revision for account, revision in self._load() if account.id == account_id), None)

    def complete(self) -> bool:
        """Whether entries() is all there is: an account missing from it was deleted, not just unreadable now."""
        with self._lock:
            self._load()
            return not self.error and self._seen is not None

    # ---- changing ----

    @contextmanager
    def _changing(self) -> Iterator[list[tuple[Account, str]]]:
        """The accounts as they are now, to be changed in place; written when the block ends without an error."""
        try:
            with locked(self.path.with_name(self.path.name + ".lock")), self._lock:
                self._seen = None  # another process may have written it within the same mtime tick
                entries = copy.deepcopy(self._load())
                if self.error:
                    raise StoreUnreadable(self.error)
                before = copy.deepcopy(entries)
                yield entries
                if entries != before:
                    data = [{**asdict(account), "revision": revision} for account, revision in entries]
                    write_private(self.path, json.dumps({"version": FORMAT_VERSION, "accounts": data}, indent=2, ensure_ascii=False) + "\n")
                    self._seen, self._entries = None, entries
        except OSError as exc:
            log.error("ingress accounts not saved", extra={"file": self.path.name, "error": f"{type(exc).__name__}: {exc.strerror}"})
            raise Refused(f"Not saved: {exc.strerror}") from exc

    def candidate(self, raw: dict, settings: Settings) -> Account:
        """The account `raw` would become, checked but not saved: for a test or a preview. It needs no name yet."""
        old = self._existing(raw, self.accounts())
        return self._build({**raw, "name": raw.get("name") or (old.name if old else "New account")}, settings, old)

    def save(self, raw: dict, settings: Settings) -> Account:
        """Create the account (no "id") or change it. What `raw` leaves out stays as it is.

        Secrets are missing or empty for "unchanged"; None removes an optional one."""
        with self._changing() as entries:
            accounts = [account for account, _ in entries]
            old = self._existing(raw, accounts)
            account = self._build(raw, settings, old)
            if any(other.id != account.id and other.name.casefold() == account.name.casefold() for other in accounts):
                raise Refused("Another account has this name")
            entry = (account, secrets.token_hex(8))
            if old:
                entries[accounts.index(old)] = entry
            elif len(entries) >= MAX_ACCOUNTS:
                raise Refused(f"There can be at most {MAX_ACCOUNTS} accounts")
            else:
                entries.append(entry)
        log.info("ingress account saved", extra={"account": account.name, "kind": account.kind, "new": old is None})
        return account

    def delete(self, account_id: str) -> bool:
        with self._changing() as entries:
            found = [entry for entry in entries if entry[0].id == account_id]
            entries[:] = [entry for entry in entries if entry[0].id != account_id]
        if found:
            log.info("ingress account deleted", extra={"account": found[0][0].name})
        return bool(found)

    def set_secret(self, account_id: str, name: str, value: str, seen: Account | None = None) -> bool:
        """Store one secret of an account: a token the source renewed, or one from a sign-in.

        False when the account is gone. `seen`: the account the caller works
        with; nothing is stored either when its address or this secret was
        changed since, because the value belongs to what was there before.
        """
        if not _SECRET_NAME.fullmatch(name) or not isinstance(value, str) or len(value) > MAX_MULTILINE:
            raise Refused("This secret can't be stored")
        with self._changing() as entries:
            account = next((account for account, _ in entries if account.id == account_id), None)
            if account is None:
                return False
            if seen is not None and (
                account.kind != seen.kind
                or sources.address(account) != sources.address(seen)
                or account.secrets.get(name) != seen.secrets.get(name)
            ):
                return False
            account.secrets[name] = value
        return True

    @staticmethod
    def _existing(raw: Any, accounts: list[Account]) -> Account | None:
        if not isinstance(raw, dict):
            raise Refused("The account can't be read")
        if not raw.get("id"):
            return None
        old = next((account for account in accounts if account.id == raw["id"]), None)
        if old is None:
            raise Refused("This account doesn't exist any more")
        return old

    @staticmethod
    def _build(raw: dict, settings: Settings, old: Account | None) -> Account:
        if unknown := set(raw) - {f.name for f in fields(Account)}:
            raise Refused(f"Unknown entry: {str(sorted(map(str, unknown))[0])[:50]}")
        kind = raw.get("kind", old.kind if old else "")
        if not isinstance(kind, str) or kind not in sources.REGISTRY:
            raise Refused("Unknown kind of account")
        if old and kind != old.kind:
            raise Refused("An account's kind can't be changed; create a new account")
        try:
            own = sources.fields(kind)
        except SourceError as exc:
            raise Refused(str(exc)) from None

        def take(name: str, default: Any) -> Any:
            """What was sent, else the stored value, else the default."""
            return raw[name] if name in raw else getattr(old, name) if old else default

        name = _text(take("name", ""), "The name", MAX_NAME).strip()
        if not name:
            raise Refused("The name is missing")
        values = _settings(raw.get("settings", {}), own, old)
        moved = next((f.label for f in own if old and f.address and not f.secret and values[f.name] != old.settings.get(f.name, "")), "")
        folders = [_text(folder, "A folder", MAX_FOLDER) for folder in _items(take("folders", []), "Folders", MAX_FOLDERS)]
        exclude = [_text(p, "An excluded file name", MAX_PATTERN) for p in _items(take("exclude", list(DEFAULT_EXCLUDE)), "Excluded file names", MAX_EXCLUDE)]
        whole_mail = _flag(take("whole_mail", False), "The mail's text as a PDF")
        if whole_mail and kind not in MAIL_KINDS:
            raise Refused("Only mail accounts have a mail text to fetch")
        # An untouched rule comes back as the stored one.
        rules = [asdict(rule) if isinstance(rule, Rule) else rule for rule in _items(take("rules", []), "Rules", MAX_RULES)]
        since = take("since", "") or (old.since if old else "") or datetime.now(timezone.utc).isoformat(timespec="seconds")
        enabled = _flag(take("enabled", True), "Enabled")
        # An account that is off may name an input that is off: it could not be switched off or renamed otherwise.
        active = active_targets(settings) if enabled else list(TARGETS)
        return Account(
            id=old.id if old else secrets.token_hex(8),
            name=name,
            kind=kind,
            enabled=enabled,
            settings=values,
            secrets=_secrets(raw.get("secrets", {}), own, old, moved),
            folders=list(dict.fromkeys(folder for folder in folders if folder.strip())),
            since=_since(since),
            interval_minutes=_number(take("interval_minutes", 10), "The interval in minutes", 1, 1440),
            limit=_number(take("limit", 50), "Documents per fetch", 1, 500),
            whole_mail=whole_mail,
            default_target=_target(take("default_target", SKIP), active, "The default target"),
            rules=[_rule(rule, number, active) for number, rule in enumerate(rules, 1)],
            exclude=list(dict.fromkeys(pattern for pattern in exclude if pattern.strip())),
        )


def view(account: Account) -> dict:
    """The account for the web interface: of its secrets only which ones are set."""
    data = asdict(account)
    try:
        names = [f.name for f in sources.fields(account.kind) if f.secret]
    except SourceError:  # a kind this installation can't load; the other accounts are shown all the same
        names = []
    data["secrets"] = {name: bool(account.secrets.get(name)) for name in dict.fromkeys([*names, *account.secrets])}
    return data
