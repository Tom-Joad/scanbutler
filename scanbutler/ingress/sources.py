"""The account kinds: their names, their fields and the class that reads them.

The source modules are imported when a kind is first used: an installation
without accounts needn't load exchangelib and the like.
"""

from __future__ import annotations

import importlib
import logging
from collections.abc import Callable
from dataclasses import dataclass

from .model import MAIL_KINDS, Account, Field, SaveSecret, Source, SourceError

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Kind:
    label: str
    load: Callable[[], tuple[tuple[Field, ...], Callable[[Account, SaveSecret], Source]]]


def _from(module: str, fields: str, source: str) -> Callable:
    def load():
        loaded = importlib.import_module(f".{module}", __package__)
        return tuple(getattr(loaded, fields)), getattr(loaded, source)

    return load


REGISTRY: dict[str, Kind] = {
    "exchange-online": Kind("Microsoft 365 / Exchange Online", _from("graph", "ONLINE_FIELDS", "ExchangeOnlineSource")),
    "outlook": Kind("Outlook.com", _from("graph", "OUTLOOK_FIELDS", "OutlookSource")),
    "exchange": Kind("Exchange Server", _from("ews", "FIELDS", "EwsSource")),
    "imap": Kind("IMAP", _from("imap", "FIELDS", "ImapSource")),
    "pop": Kind("POP3", _from("pop", "FIELDS", "PopSource")),
    "onedrive": Kind("OneDrive", _from("graph", "ONEDRIVE_FIELDS", "OneDriveSource")),
    "google-drive": Kind("Google Drive", _from("gdrive", "FIELDS", "GoogleDriveSource")),
    "nextcloud": Kind("Nextcloud", _from("nextcloud", "FIELDS", "NextcloudSource")),
}


def _load(kind: str):
    if kind not in REGISTRY:
        raise SourceError(f"There is no account kind {kind!r}")
    try:
        return REGISTRY[kind].load()
    except (ImportError, AttributeError) as exc:
        log.error("account kind not available", extra={"kind": kind, "error": f"{type(exc).__name__}: {exc}"[:200]})
        raise SourceError(f"{REGISTRY[kind].label} accounts are not available in this installation") from exc


def fields(kind: str) -> tuple[Field, ...]:
    return _load(kind)[0]


def connect(account: Account, save_secret: SaveSecret) -> Source:
    """The account's source, not connected yet."""
    return _load(account.kind)[1](account, save_secret)


def address(account: Account) -> dict[str, str]:
    """The settings that say where the account's secrets go."""
    return {f.name: account.settings.get(f.name, "") for f in fields(account.kind) if f.address and not f.secret}


def identity(account: Account) -> dict[str, str]:
    """The settings that say which mailbox or storage it is; a new certificate or port doesn't change that."""
    return {f.name: account.settings.get(f.name, "") for f in fields(account.kind) if f.identity}


def describe() -> list[dict]:
    """Every available kind with its fields, for the web interface's form."""
    kinds = []
    for name, kind in REGISTRY.items():
        try:
            own = fields(name)
        except SourceError:
            continue  # logged
        kinds.append(
            {
                "kind": name,
                "label": kind.label,
                "mail": name in MAIL_KINDS,
                "fields": [
                    {
                        "name": f.name,
                        "label": f.label,
                        "hint": f.hint,
                        "secret": f.secret,
                        "required": f.required,
                        "address": f.address,
                        "choices": [{"value": value, "label": label} for value, label in f.choices],
                        "default": f.default,
                        "multiline": f.multiline,
                    }
                    for f in own
                ],
            }
        )
    return kinds
