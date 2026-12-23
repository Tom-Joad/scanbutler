"""Mail over IMAP.

Reads only: folders are opened with EXAMINE, which lets the server refuse any
change, and contents are fetched with BODY.PEEK, which doesn't mark a mail as
read. Of a mail only its headers and structure are loaded first, then the
attachments that are wanted, in pieces.
"""

from __future__ import annotations

import hashlib
import imaplib
import logging
import re
import ssl
import unicodedata
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import NamedTuple

from . import mime
from .imap_wire import Client, Overflow, Token, answers, fetched, folder_text, number, quote, response_code
from .mailserver import Server, fields
from .model import Account, Item, ItemError, Ref, SaveSecret, SourceError, Unavailable

log = logging.getLogger(__name__)

FIELDS = fields(993, "STARTTLS", 143)

INBOX = "INBOX"
# Mails whose date is asked for at once; longer lines are refused by some servers.
BATCH = 500
# Bytes of an attachment per request.
CHUNK = 4 * 2**20
# Lists of folders, mails and headers may be this large.
_LISTING = 32 * 2**20

_BUSY = frozenset({"UNAVAILABLE", "INUSE", "LIMIT", "OVERQUOTA", "SERVERBUG", "THROTTLED"})
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")

# For servers that don't say which folders are spam and trash. Compared without case.
_UNWANTED = frozenset(
    """junk|junk e-mail|junk email|junk-e-mail|junk mail|junkmail|spam|spam mail|bulk|bulk mail|quarantine
    |trash|deleted|deleted items|deleted messages|recycle bin
    |papierkorb|gelöschte elemente|gelöschte objekte|gelöschte nachrichten|gelöscht
    |unerwünscht|unerwünschte werbung|unerwünschte e-mails|spamverdacht|spam-verdacht|spamordner|quarantäne|werbung (spam)
    |corbeille|éléments supprimés|indésirables|courrier indésirable|pourriel
    |papelera|elementos eliminados|correo no deseado|cestino|posta eliminata|posta indesiderata
    |prullenbak|verwijderde items|ongewenste e-mail""".replace("\n", "")
    .replace("    ", "")
    .split("|")
)


class _Folder(NamedTuple):
    name: str  # as people know it
    raw: bytes  # as the server does


class _Mail(NamedTuple):
    folder: _Folder
    validity: str
    uid: int


def _names(raw: bytes, delimiter: bytes) -> list[str]:
    parts = raw.split(delimiter) if delimiter else [raw]
    return [unicodedata.normalize("NFC", folder_text(part)).strip().casefold() for part in parts]


def _search_day(since: datetime) -> str:
    """The day for SEARCH SINCE. One earlier: it counts in the server's time zone, which isn't known."""
    day = since.astimezone(UTC) - timedelta(days=1)
    return f"{day.day:02}-{_MONTHS[day.month - 1]}-{day.year:04}"  # strftime would follow the locale


def _uid_set(uids: list[int]) -> str:
    """1,2,3,7 as 1:3,7."""
    runs: list[list[int]] = []
    for uid in uids:
        if runs and uid == runs[-1][1] + 1:
            runs[-1][1] = uid
        else:
            runs.append([uid, uid])
    return ",".join(str(first) if first == last else f"{first}:{last}" for first, last in runs)


class ImapSource:
    """See model.Source. `context` replaces the TLS settings in tests."""

    def __init__(self, account: Account, save_secret: SaveSecret | None = None, *, context: ssl.SSLContext | None = None) -> None:
        self._account = account
        self._context = context
        self._client: Client | None = None
        self._open_folder: tuple[bytes, str] | None = None  # raw name and UIDVALIDITY

    # ---- connection ----

    def _connect(self) -> Client:
        server = Server.of(self._account, 993)
        context = self._context or server.context()
        try:
            client = Client(server.host, server.port, context, server.starttls)
        except SourceError:
            raise
        except (imaplib.IMAP4.error, OSError, ValueError) as exc:
            raise server.connect_error(exc) from None
        try:
            self._login(client, server)
            client.capability()  # some servers tell what they can do only now
            typ, data = client.response("CAPABILITY")
            if data and data[-1]:
                client.capabilities = tuple(data[-1].decode("ascii", "replace").upper().split())
        except SourceError:
            client.drop()
            raise
        except (imaplib.IMAP4.error, OSError, ValueError) as exc:
            client.drop()
            raise server.connect_error(exc) from None
        return client

    def _login(self, client: Client, server: Server) -> None:
        if client.state != "NONAUTH":
            return  # the server knows us already
        plain_text = (server.username + server.password).isascii()
        text = ""
        try:
            # LOGIN has no charset. It is also refused by some servers, and
            # AUTHENTICATE by others, but only an unknown command (BAD) may
            # lead to a second try: a wrong password must not count twice.
            if "AUTH=PLAIN" in client.capabilities or not plain_text:
                try:
                    client.authenticate("PLAIN", lambda _: f"\0{server.username}\0{server.password}".encode())
                    return
                except imaplib.IMAP4.abort:
                    raise
                except imaplib.IMAP4.error as exc:
                    text = str(exc)
                    if " command error: BAD" not in text or not plain_text or response_code(text):
                        raise
            user = quote(server.username.encode()).decode()
            client.login(user, server.password)
        except imaplib.IMAP4.abort:
            # Also how a server says goodbye that has too many connections.
            raise Unavailable(f"{server.host} closed the connection during the login.") from None
        except imaplib.IMAP4.error as exc:
            text = str(exc)
            raise server.login_error(re.sub(r"^\w+ command error: BAD \[b['\"](.*)['\"]\]$", r"\1", text), response_code(text), _BUSY) from None

    def _run[T](self, work: Callable[[Client], T]) -> T:
        """Do something with the connection; once more with a new one if it was lost."""
        for last in (False, True):
            if self._client is None:
                self._client = self._connect()
            try:
                return work(self._client)
            except Overflow:
                self._drop()
                raise
            except (imaplib.IMAP4.error, OSError, ValueError) as exc:
                # The exception's text may quote a mail, so only its kind is kept.
                self._drop()
                if last:
                    raise Unavailable("The connection to the mail server was lost.") from None
                log.info("Connection to the mail server lost, connecting again", extra={"account": self._account.name, "error": type(exc).__name__})
        raise AssertionError("unreachable")

    def _drop(self) -> None:
        if self._client:
            self._client.drop()
        self._client = self._open_folder = None

    def close(self) -> None:
        if self._client:
            try:
                self._client.allow(2**20)
                self._client.logout()
            except (imaplib.IMAP4.error, OSError, ValueError, SourceError):
                pass
        self._drop()

    # ---- folders ----

    def _list(self, client: Client) -> list[_Folder]:
        """Every folder that holds mails, without spam and trash."""
        client.allow(_LISTING)
        data: list = []
        if {"SPECIAL-USE", "LIST-EXTENDED"} <= set(client.capabilities):
            try:
                typ, data = client.list('""', '"*" RETURN (SPECIAL-USE)')
            except client.abort:
                raise
            except client.error:
                typ = "BAD"
        else:
            typ = "NO"
        if typ != "OK":
            typ, data = client.list('""', '"*"')
        if typ != "OK":
            raise SourceError("The server doesn't list its folders.")
        found: list[tuple[_Folder, list[str], bool]] = []
        below: dict[bytes, bytes] = {}  # a folder's name with its delimiter, as the names of its subfolders start
        marked: list[bytes] = []  # as spam or trash, by the server
        for answer in answers(data):
            if len(answer) < 3 or not isinstance(answer[0], list) or not isinstance(answer[2], bytes) or re.search(rb"[\r\n\0]", answer[2]):
                continue
            flags = {flag.lower() for flag in answer[0] if isinstance(flag, bytes)}
            raw, delimiter = answer[2], answer[1] if isinstance(answer[1], bytes) else b""
            if raw.upper() == INBOX.encode():
                raw = INBOX.encode()
            elif flags & {b"\\junk", b"\\trash", b"\\spam"}:
                marked.append(raw + delimiter)
            folder = _Folder(mime.one_line(folder_text(raw)), raw)
            found.append((folder, _names(raw, delimiter), not flags & {b"\\noselect", b"\\nonexistent"}))
            below[raw] = raw + delimiter
        folders: dict[str, _Folder] = {}
        for folder, names, selectable in found:
            if selectable and not _UNWANTED.intersection(names) and not below[folder.raw].startswith(tuple(marked)):
                folders.setdefault(folder.name, folder)
        return list(folders.values())

    def folders(self) -> list[str]:
        names = [folder.name for folder in self._run(self._list)]
        return sorted(names, key=lambda name: (name != INBOX, name.casefold()))

    def _picked(self) -> tuple[list[_Folder], list[str]]:
        """The folders to read, and the names of those that don't exist."""
        names = [INBOX if name.upper() == INBOX else name for name in dict.fromkeys(self._account.folders)]
        if names in ([], [INBOX]):
            return [_Folder(INBOX, INBOX.encode())], []
        known = {folder.name: folder for folder in self._run(self._list)}
        known.setdefault(INBOX, _Folder(INBOX, INBOX.encode()))
        missing = [name for name in names if name not in known]
        return [known[name] for name in names if name in known], missing

    def _examine(self, client: Client, folder: _Folder) -> str:
        """Open a folder read-only; returns its UIDVALIDITY, which changes when its mails get new numbers."""
        if self._open_folder and self._open_folder[0] == folder.raw:
            return self._open_folder[1]
        self._open_folder = None
        client.allow(_LISTING)
        try:
            typ, data = client.select(quote(folder.raw), readonly=True)
        except client.abort:
            raise
        except client.error:
            typ, data = "BAD", []
        if typ != "OK":
            _refused(data, f"The folder {folder.name} can't be opened.")
        _, data = client.response("UIDVALIDITY")
        validity = str(number(data[-1]) if data else 0)
        self._open_folder = (folder.raw, validity)
        return validity

    # ---- mails ----

    def refs(self, since: datetime) -> Iterator[Ref]:
        folders, missing = self._picked()
        found: list[Ref] = []
        problem: SourceError | None = None
        if missing:
            problem = SourceError(f"There is no folder {missing[0]}, or it is for spam or trash.")
        for folder in folders:
            try:
                found += self._run(partial(self._list_mails, folder=folder, since=since))
            except Unavailable:
                raise
            except SourceError as exc:  # the other folders can still be read
                problem = problem or exc
        found.sort(key=lambda ref: (ref.date or since, ref.data.uid))
        yield from found
        if problem:
            raise problem

    def _list_mails(self, client: Client, folder: _Folder, since: datetime) -> list[Ref]:
        validity = self._examine(client, folder)
        client.allow(_LISTING)
        ok, data = client.ask("SEARCH", *(("SINCE", _search_day(since)) if since.year > 1970 else ("ALL",)))
        if not ok:
            _refused(data, f"The folder {folder.name} can't be searched.")
        uids = sorted({int(uid) for line in data if isinstance(line, bytes) for uid in line.split() if number(uid)})
        found = []
        for at in range(0, len(uids), BATCH):
            batch = uids[at : at + BATCH]
            client.allow(_LISTING)
            ok, data = client.ask("FETCH", _uid_set(batch), "(UID INTERNALDATE)")
            if not ok:
                _refused(data, f"The mails in {folder.name} can't be listed.")
            answered = fetched(data)
            for uid in batch:
                if uid not in answered:
                    continue  # deleted meanwhile
                date = _internal_date(answered[uid])
                if date is None or date >= since:
                    found.append(Ref(_key(folder, validity, uid), folder.name, date, _Mail(folder, validity, uid)))
        return found

    def _mail[T](self, mail: _Mail, work: Callable[[Client], T]) -> T:
        """Do something with one mail in its opened folder; what goes wrong there concerns only this mail."""

        def opened(client: Client) -> T:
            if self._examine(client, mail.folder) != mail.validity:
                raise ItemError("The folder's mails were renumbered since they were listed.")
            return work(client)

        try:
            return self._run(opened)
        except Overflow as exc:
            raise ItemError(str(exc)) from None

    def load(self, ref: Ref) -> Item:
        mail: _Mail = ref.data
        what = self._mail(mail, partial(self._describe, mail=mail))
        received = _internal_date(what) or ref.date
        if isinstance(header := what.get("BODY[HEADER]"), bytes):
            headers = mime.Headers(header)
            try:
                root = self._part(mail, what.get("BODYSTRUCTURE"), "", 0)
            except (ValueError, TypeError, IndexError, RecursionError):
                root = None
            # Some servers describe a mail they don't understand as plain text.
            multipart = mime.parse_value(headers.get("content-type"))[0].startswith("multipart/")
            if root and multipart == root.type.startswith("multipart/"):
                return mime.build_item(ref, headers, root, received)
        log.info("The server can't describe a mail, loading all of it", extra={"account": self._account.name})
        if number(what.get("RFC822.SIZE")) > mime.raw_limit():
            raise mime.too_large()
        raw = self._mail(mail, lambda client: b"".join(mime.limited(self._pieces(client, mail, ""), mime.raw_limit())))
        return mime.parse_item(raw, ref, received)

    def _describe(self, client: Client, mail: _Mail) -> dict[str, Token]:
        """Dates, structure and headers of a mail; without the last two if the server can't tell them."""
        for items in ("(UID INTERNALDATE RFC822.SIZE BODYSTRUCTURE BODY.PEEK[HEADER])", "(UID INTERNALDATE RFC822.SIZE)"):
            client.allow(_LISTING)
            ok, data = client.ask("FETCH", str(mail.uid), items)
            if ok and mail.uid in (found := fetched(data)):
                return found[mail.uid]
            if not ok and _code(data) in _BUSY:
                _refused(data, "")
        raise ItemError("The mail is no longer in its folder.")

    def _pieces(self, client: Client, mail: _Mail, section: str) -> Iterator[bytes]:
        """One part of a mail as it was sent, or all of it, in pieces: a file that is too large is noticed early."""
        at = 0
        while True:
            # A few servers ignore the range and send everything.
            client.allow(mime.raw_limit() + 2**20)
            ok, data = client.ask("FETCH", str(mail.uid), f"(UID BODY.PEEK[{section}]<{at}.{CHUNK}>)")
            if not ok:
                _refused(data, "The server can't read this part of the mail.", ItemError)
            piece = fetched(data).get(mail.uid, {}).get(f"BODY[{section}]", b"" if at else None)
            if not isinstance(piece, bytes):
                if at:
                    return
                raise ItemError("The mail is no longer in its folder, or the server can't read it.")
            yield piece
            if len(piece) != CHUNK:
                return
            at += CHUNK

    def _part(self, mail: _Mail, structure: Token, section: str, depth: int) -> mime.Part:
        """The server's BODYSTRUCTURE as a tree of parts. Raises ValueError and the like when it makes no sense."""
        if not isinstance(structure, list) or not structure or depth > mime.MAX_DEPTH:
            raise ValueError("no structure")
        if isinstance(structure[0], list):
            children = [part for part in structure if isinstance(part, list)]
            # The parts come first, then the subtype; later lists are parameters.
            count = next((n for n, part in enumerate(structure) if not isinstance(part, list)), len(structure))
            subtype = _text(structure[count]).lower() if count < len(structure) else "mixed"
            prefix = f"{section}." if section else ""
            parts = tuple(self._part(mail, child, f"{prefix}{n}", depth + 1) for n, child in enumerate(children[:count], 1))
            if not any(part.children or part.size != 0 for part in parts):
                # What Dovecot says when the boundary is missing or wrong; mime.parse can still find the parts.
                raise ValueError("a multipart mail with nothing in it")
            return mime.Part(section, f"multipart/{subtype or 'mixed'}", children=parts)
        kind, subtype, params, cid, _, encoding, octets = structure[:7]
        content_type = mime.part_type(f"{_text(kind)}/{_text(subtype)}".lower())
        if content_type.startswith("multipart/"):
            raise ValueError("a multipart mail without parts")
        # Between the size and the disposition: MD5, before it the lines of a
        # text, and for an attached mail also its envelope and structure.
        at = 8 + (content_type.startswith("text/") or 3 * (content_type in ("message/rfc822", "message/global")))
        disposition = structure[at] if len(structure) > at else None
        disposition = disposition if isinstance(disposition, list) and disposition else [None, None]
        section = section or "1"
        encoding = _text(encoding)

        def read() -> bytes:
            return self._mail(mail, lambda client: mime.decode(self._pieces(client, mail, section), encoding))

        type_params = _params(params)
        return mime.Part(
            section,
            content_type,
            read,
            mime.file_name(_params(disposition[1] if len(disposition) > 1 else None), type_params),
            _text(disposition[0]).lower(),
            mime.param(type_params, "charset"),
            _text(cid).strip().strip("<>"),
            mime.decoded_size(number(octets), encoding),
        )


def _text(token: Token) -> str:
    if isinstance(token, list):
        raise ValueError("a list where a text belongs")
    return mime.to_text(token or b"")


def _params(token: Token) -> mime.Params:
    if not isinstance(token, list):
        return []
    return [(_text(name).lower(), _text(value)) for name, value in zip(token[::2], token[1::2], strict=False)]


def _internal_date(values: dict[str, Token]) -> datetime | None:
    date = values.get("INTERNALDATE")
    return mime.parse_date(date.decode("ascii", "replace")) if isinstance(date, bytes) else None


def _key(folder: _Folder, validity: str, uid: int) -> str:
    name = folder.raw.decode("ascii", "backslashreplace")
    if len(name) > 400:
        name = "sha256:" + hashlib.sha256(folder.raw).hexdigest()
    return f"{validity}/{uid}/{name}"


def _code(data: list) -> str:
    return response_code(data[-1].decode("ascii", "replace")) if data and isinstance(data[-1], bytes) else ""


def _refused(data: list, message: str, kind: type[SourceError] = SourceError) -> None:
    """Raise for an answer NO or BAD; a busy server is no reason to look for a mistake in the settings."""
    if _code(data) in _BUSY:
        raise Unavailable("The mail server is busy at the moment.")
    raise kind(message)
