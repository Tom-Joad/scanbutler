"""Mailboxes on an Exchange server of one's own, read over Exchange Web Services (EWS).

The settings and the source as the rest of the ingress sees them. Everything
that needs exchangelib is in `ews_client`, imported with the first connection:
the library costs about 25 MiB of memory, which only those who have such an
account pay.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Iterator
from datetime import datetime
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from .model import Account, Field, Item, Ref, SaveSecret, SourceError

if TYPE_CHECKING:
    from .ews_client import Client

FIELDS: tuple[Field, ...] = (
    Field("server", "Server", "Host name such as mail.example.com, or the full EWS address starting with https://", address=True, identity=True),
    Field("mailbox", "Mailbox", "Email address of the mailbox to read, such as invoices@example.com", address=True, identity=True),
    Field("username", "User name", "DOMAIN\\user or user@example.com. For someone else's mailbox it needs full access to it", address=True),
    Field("password", "Password", secret=True),
    Field(
        "auth",
        "Sign-in method",
        "Basic only when the server doesn't offer NTLM",
        address=True,
        choices=(("ntlm", "NTLM"), ("basic", "Basic")),
        default="ntlm",
    ),
    Field(
        "ca_certificate",
        "Own CA certificate",
        "PEM text, only for a server whose certificate isn't from a public authority. Then only this one is trusted",
        required=False,
        address=True,
        multiline=True,
    ),
)

_PATH = "/EWS/Exchange.asmx"
_import_lock = threading.Lock()


def endpoint(server: str) -> str:
    """The EWS address for what was entered as the server; always https."""
    server = server.strip()
    url = server if "://" in server else f"https://{server}"
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:
        host = port = None
        parts = None
    if parts is not None and parts.scheme.lower() != "https":
        raise SourceError("The Exchange server's address must start with https://")
    # A user name in the address, a query or odd characters: nothing EWS needs, and a way to hide the real host.
    if parts is None or not host or parts.username is not None or parts.query or parts.fragment or not re.fullmatch(r"[!-~]+", url):
        raise SourceError("The Exchange server's address isn't valid")
    if ":" in host:
        host = f"[{host}]"
    path = parts.path if parts.path.strip("/") else _PATH
    return f"https://{host}{f':{port}' if port else ''}{path}"


class EwsSource:
    """One mailbox. Only calls EWS operations that read (see ews_client)."""

    def __init__(self, account: Account, save_secret: SaveSecret | None = None) -> None:
        self._account = account
        self._client: Client | None = None

    def _connected(self) -> Client:
        if self._client is None:
            settings = self._account.settings
            url = endpoint(settings.get("server", ""))
            # exchangelib's modules import each other: two accounts' threads at once could meet half of it.
            with _import_lock:
                from .ews_client import Client
            self._client = Client(
                url,
                mailbox=settings.get("mailbox", "").strip(),
                username=settings.get("username", "").strip(),
                password=self._account.secrets.get("password", ""),
                auth=settings.get("auth") or "ntlm",
                ca_certificate=settings.get("ca_certificate", ""),
            )
        return self._client

    def folders(self) -> list[str]:
        return self._connected().folders()

    def refs(self, since: datetime) -> Iterator[Ref]:
        return self._connected().refs(self._account.folders, since)

    def load(self, ref: Ref) -> Item:
        return self._connected().load(ref)

    def close(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            client.close()
