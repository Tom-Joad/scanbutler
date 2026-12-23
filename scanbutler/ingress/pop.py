"""Mail over POP3.

Reads only: mails are never deleted (DELE), and the session ends without QUIT,
as RFC 1939 lets a server remove mails only after it. Dovecot still marks a
fetched mail as read, unless RSET takes that back, so RSET follows every RETR.
What a provider does on its own with fetched mails can't be prevented, see the
documentation.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import poplib
import re
import ssl
from collections.abc import Callable, Iterator, Sequence
from dataclasses import replace
from datetime import datetime
from functools import cached_property, partial

from . import mime
from .mailserver import Server, fields
from .model import TIMEOUT, Account, Attachment, Item, ItemError, Ref, SaveSecret, SourceError, Unavailable

log = logging.getLogger(__name__)

FIELDS = fields(995, "STARTTLS (STLS)", 110)

INBOX = "Inbox"
_LISTING = 32 * 2**20
_BUSY = frozenset({"IN-USE", "LOGIN-DELAY", "SYS/TEMP", "SYS/PERM"})


class _Lost(Exception):
    """The connection is gone, or out of step with the server."""


class _TooLarge(ItemError):
    """The rest of the answer is still coming, so the connection can't be used any more."""


class _Client(poplib.POP3):
    """poplib with verified TLS from the start, or fails; poplib alone gives up on lines over 2 KB."""

    encoding = "utf-8"

    def __init__(self, host: str, port: int, context: ssl.SSLContext, starttls: bool) -> None:
        self._implicit_tls = None if starttls else context
        super().__init__(host, port, TIMEOUT)
        if starttls:
            try:
                self.stls(context)
            except Exception:
                self.close()
                raise

    def _create_socket(self, timeout: float | None) -> ssl.SSLSocket:
        sock = super()._create_socket(timeout)
        if not self._implicit_tls:
            return sock
        try:
            return self._implicit_tls.wrap_socket(sock, server_hostname=self.host)
        except Exception:
            sock.close()
            raise

    def lines(self, command: str, limit: int) -> bytes:
        """The answer to a command that has several lines, as it was sent."""
        self._shortcmd(command)
        data = bytearray()
        new_line = True
        # In pieces, as a mail's lines have no limit in practice.
        while piece := self.file.readline(65536):
            if new_line and piece[:1] == b".":
                if piece.rstrip(b"\r\n") == b".":
                    return bytes(data)
                piece = piece[1:]
            new_line = piece[-1:] == b"\n"
            data += piece
            if len(data) > limit:
                raise _TooLarge(str(mime.too_large()))
        raise _Lost


def _said(exc: poplib.error_proto) -> str:
    text = exc.args[0] if exc.args else ""
    return text.decode("utf-8", "replace") if isinstance(text, bytes) else str(text)


def _refusal(exc: poplib.error_proto) -> bool:
    """Whether the server said no; poplib raises the same for a lost connection."""
    return _said(exc).startswith("-ERR") and _said(exc) != "-ERR EOF"


class _Later(Sequence[Attachment]):
    """Item.attachments that load the mail with the first look at them."""

    def __init__(self, load: Callable[[], tuple[Attachment, ...]]) -> None:
        self._load = load

    @cached_property
    def _all(self) -> tuple[Attachment, ...]:
        return self._load()

    def __getitem__(self, index):
        return self._all[index]

    def __len__(self) -> int:
        return len(self._all)


class PopSource:
    """See model.Source. `context` replaces the TLS settings in tests."""

    def __init__(self, account: Account, save_secret: SaveSecret | None = None, *, context: ssl.SSLContext | None = None) -> None:
        self._account = account
        self._context = context
        self._client: _Client | None = None
        self._top = True
        self._since: datetime | None = None
        # The numbers count only within one session.
        self._numbers: dict[str, int] | None = None
        self._sizes: dict[int, int] = {}

    # ---- connection ----

    def _connect(self) -> _Client:
        server = Server.of(self._account, 995)
        context = self._context or server.context()
        try:
            client = _Client(server.host, server.port, context, server.starttls)
        except poplib.error_proto as exc:
            if server.starttls and ("STLS" in _said(exc) or "CAPA" in _said(exc)):
                raise SourceError("The server doesn't offer STARTTLS (STLS) on this port, so nothing was sent.") from None
            raise server.connect_error(exc) from None
        except (OSError, ValueError, IndexError) as exc:
            raise server.connect_error(exc) from None
        try:
            self._login(client, server)
        except poplib.error_proto as exc:
            client.close()
            if not _refusal(exc):
                raise Unavailable(f"{server.host} closed the connection during the login.") from None
            text = _said(exc).removeprefix("-ERR").strip()
            raise server.login_error(text, _code(text), _BUSY) from None
        except (OSError, ValueError, IndexError) as exc:
            client.close()
            raise server.connect_error(exc) from None
        return client

    def _login(self, client: _Client, server: Server) -> None:
        try:
            offers = client.capa()
            self._top = "TOP" in offers
        except poplib.error_proto as exc:
            if not _refusal(exc) or "EOF" in _said(exc):
                raise
            offers = {}
            self._top = True  # found out with the first mail
        if not (server.username + server.password).isascii() and "PLAIN" in offers.get("SASL", []):
            # USER and PASS have no charset.
            client._shortcmd("AUTH PLAIN " + base64.b64encode(f"\0{server.username}\0{server.password}".encode()).decode())
        else:
            client.user(server.username)
            client.pass_(server.password)

    def _run[T](self, work: Callable[[_Client], T]) -> T:
        """Do something with the connection; once more with a new one if it was lost."""
        for last in (False, True):
            if self._client is None:
                self._client = self._connect()
            try:
                return work(self._client)
            except _TooLarge:
                self.close()
                raise
            except (poplib.error_proto, OSError, ValueError, IndexError, _Lost) as exc:
                self.close()
                if last:
                    raise Unavailable("The connection to the mail server was lost.") from None
                log.info("Connection to the mail server lost, connecting again", extra={"account": self._account.name, "error": type(exc).__name__})
        raise AssertionError("unreachable")

    def close(self) -> None:
        """Hang up without QUIT, see the top of this file."""
        if self._client:
            try:
                self._client.close()
            except OSError:
                pass
        self._client = self._numbers = None

    # ---- mails ----

    def folders(self) -> list[str]:
        self._run(self._list)  # a server without UIDL can't be used
        return [INBOX]

    def _list(self, client: _Client) -> dict[str, int]:
        """The mails of this session: their lasting names and their numbers."""
        if self._numbers is None:
            try:
                names = client.lines("UIDL", _LISTING)
            except poplib.error_proto as exc:
                if not _refusal(exc):
                    raise
                raise SourceError("The server doesn't tell its mails apart (no UIDL), so it can't be used.") from None
            try:
                sizes = client.lines("LIST", _LISTING)
            except poplib.error_proto as exc:
                if not _refusal(exc):
                    raise
                sizes = b""
            self._sizes = {int(n): int(size) for n, size in re.findall(rb"^([0-9]{1,9}) +([0-9]{1,15})", sizes, re.MULTILINE)}
            self._numbers = {}
            for number, name in re.findall(rb"^([0-9]{1,9}) +([^\r\n]+?)[ \t\r]*$", names, re.MULTILINE):
                self._numbers.setdefault(_key(name), int(number))
        return self._numbers

    def refs(self, since: datetime) -> Iterator[Ref]:
        self._since = since
        yield from [Ref(key, INBOX) for key in self._run(self._list)]

    def load(self, ref: Ref) -> Item:
        """POP can't fetch single attachments, so the whole mail is loaded, but only when its headers give a reason to."""
        head = self._run(partial(self._head, ref=ref))
        if head is not None:
            headers = mime.Headers(head)
            date = headers.received
            kind, params = mime.parse_value(headers.get("content-type"))
            text_only = mime.part_type(kind) in ("text/plain", "text/html") and not mime.file_name(
                mime.parse_value(headers.get("content-disposition"))[1], params
            )
            too_old = bool(date and self._since and date < self._since)
            if date and (too_old or text_only):
                item = mime.build_item(ref, headers, mime.Part("1", "text/plain"), date)
                item = replace(item, body=lambda: mime.body(mime.parse(self._whole(ref))[1]))
                # An old mail can be new in the mailbox, so its attachments have to be there when asked for.
                return item if text_only else replace(item, attachments=_Later(lambda: mime.parse_item(self._whole(ref), ref, date).attachments))
        return mime.parse_item(self._whole(ref), ref, None)

    def _number(self, client: _Client, ref: Ref) -> int:
        number = self._list(client).get(ref.key)
        if number is None:
            raise ItemError("The mail is no longer in the mailbox.")
        return number

    def _head(self, client: _Client, ref: Ref) -> bytes | None:
        """A mail's headers, or None where the server can't send them alone (TOP is optional)."""
        number = self._number(client, ref)
        if not self._top:
            return None
        try:
            return client.lines(f"TOP {number} 0", mime.raw_limit())
        except poplib.error_proto as exc:
            if not _refusal(exc):
                raise
            self._top = False
            return None

    def _whole(self, ref: Ref) -> bytes:
        def retrieve(client: _Client) -> bytes:
            number = self._number(client, ref)
            if self._sizes.get(number, 0) > mime.raw_limit():
                raise mime.too_large()
            try:
                raw = client.lines(f"RETR {number}", mime.raw_limit())
            except poplib.error_proto as exc:
                if not _refusal(exc):
                    raise
                raise ItemError("The server can't read this mail.") from None
            try:
                client.rset()  # see the top of this file
            except (poplib.error_proto, OSError):
                pass  # the mail is here; a lost connection shows with the next command
            return raw

        return self._run(retrieve)


def _code(text: str) -> str:
    """The reason in brackets that a server puts before its text, such as IN-USE or SYS/TEMP."""
    match = re.match(r"\[([A-Za-z/-]+)\]", text)
    return match[1].upper() if match else ""


def _key(name: bytes) -> str:
    text = name.decode("ascii", "backslashreplace")
    return text if len(text) <= 400 else "sha256:" + hashlib.sha256(name).hexdigest()
