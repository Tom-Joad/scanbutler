"""Reads one mailbox with exchangelib. Import only when an Exchange account exists.

Calls the EWS operations directly instead of through exchangelib's folder and
query objects, which send many requests of their own. The operations used are
ConvertId (asks for the server's version), GetFolder, FindFolder, FindItem,
GetItem and GetAttachment. None of them changes anything. Whether a mail is
read is its property IsRead, which clients set with an operation of its own
(UpdateItem); Microsoft's documentation names no such effect of GetItem.
"""

from __future__ import annotations

import hashlib
import heapq
import io
import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from typing import Any
from urllib.parse import unquote

from exchangelib import errors as ews
from exchangelib.account import Account as EwsAccount
from exchangelib.attachments import FileAttachment
from exchangelib.configuration import Configuration
from exchangelib.credentials import DELEGATE
from exchangelib.ewsdatetime import EWSDateTime, EWSTimeZone
from exchangelib.extended_properties import ExtendedProperty
from exchangelib.fields import FieldOrder, FieldPath
from exchangelib.folders import (
    DeletedItems,
    Drafts,
    Folder,
    Inbox,
    JunkEmail,
    MsgFolderRoot,
    Outbox,
    Root,
)
from exchangelib.items import (
    ID_ONLY,
    SHALLOW,
    MeetingCancellation,
    MeetingMessage,
    MeetingRequest,
    MeetingResponse,
    Message,
)
from exchangelib.properties import DistinguishedFolderId, HTMLBody, ItemId, Mailbox
from exchangelib.protocol import Protocol
from exchangelib.restriction import Q, Restriction
from exchangelib.services import FindFolder, FindItem, GetAttachment, GetFolder, GetItem
from exchangelib.version import EXCHANGE_2013

from .ews_http import AnswerTooLarge, connect, tls_context
from .model import (
    MAX_FILE_BYTES,
    Attachment,
    AuthFailed,
    Item,
    ItemError,
    MailBody,
    Ref,
    SourceError,
    Unavailable,
    mail_id,
)

log = logging.getLogger(__name__)

# Whatever LOG_LEVEL is: they log whole requests and answers, and with some
# errors the request's headers, which hold the password with Basic sign-in.
for _name in ("exchangelib", "requests_ntlm", "spnego", "tzlocal", "urllib3"):
    logging.getLogger(_name).setLevel(logging.CRITICAL + 1)

MAX_FOLDERS = 5000
MAX_DEPTH = 100
MAX_ITEMS = 200_000  # per folder and fetch
PAGE = 200
MAX_IMAGES = 50
MAX_IMAGE_BYTES = 30 * 2**20  # all of a mail's pictures together


class _SearchKey(ExtendedProperty):
    property_tag = 0x300B  # PidTagSearchKey
    property_type = "Binary"


_MAIL_CLASSES = (Message, MeetingRequest, MeetingResponse, MeetingCancellation, MeetingMessage)
for _cls in _MAIL_CLASSES:
    with suppress(ValueError):  # some of the meeting classes share one list of fields
        _cls.register("scanbutler_search_key", _SearchKey)

_EXCLUDED = (JunkEmail, DeletedItems, Drafts, Outbox)
_NOT_FOUND = (ews.ErrorFolderNotFound, ews.ErrorItemNotFound)
_LOGIN = (ews.UnauthorizedError, ews.ErrorAccountDisabled, ews.ErrorPasswordExpired, ews.ErrorPasswordChangeRequired)
_NO_ACCESS = (
    ews.ErrorAccessDenied,
    ews.ErrorFolderNotFound,
    ews.ErrorItemNotFound,
    ews.ErrorMailboxLogonFailed,
)
_AWAY = (
    ews.ErrorADUnavailable,
    ews.ErrorConnectionFailed,
    ews.ErrorConnectionFailedTransientError,
    ews.ErrorExceededConnectionCount,
    ews.ErrorInsufficientResources,
    ews.ErrorInternalServerTransientError,
    ews.ErrorMailboxFailover,
    ews.ErrorMailboxMoveInProgress,
    ews.ErrorMailboxStoreUnavailable,
    ews.ErrorTimeoutExpired,
    ews.ErrorTooManyObjectsOpened,
)


def _error(exc: Exception, item: bool) -> SourceError:
    """Ours for one of exchangelib's. Names only its class: its text can quote the server's answer.

    `item`: while reading one mail. What isn't known then counts for this
    mail alone, so that a damaged one can't stop the whole mailbox."""
    name = type(exc).__name__
    if isinstance(exc, AnswerTooLarge):
        return ItemError(str(exc)) if item else exc
    if isinstance(exc, SourceError):
        return exc
    if isinstance(exc, _LOGIN):
        return AuthFailed(f"The Exchange server refused the login ({name})")
    if isinstance(exc, ews.ErrorServerBusy):
        return Unavailable("The Exchange server is busy", exc.back_off or None)
    if isinstance(exc, _AWAY):
        return Unavailable(f"The Exchange server is not available ({name})")
    if isinstance(exc, ews.ErrorNonExistentMailbox):
        return SourceError("The Exchange server doesn't know this mailbox")
    if item:
        if isinstance(exc, ews.ErrorItemNotFound):
            return ItemError("The mail is no longer there")
        return ItemError(f"The Exchange server can't deliver this mail ({name})")
    if isinstance(exc, _NO_ACCESS):
        return SourceError(f"The user can't open this mailbox. For someone else's mailbox it needs full access ({name})")
    if isinstance(exc, ews.ResponseMessageError):
        return SourceError(f"The Exchange server reports an error ({name})")
    return SourceError(f"The server doesn't answer like an Exchange server ({name})")


@contextmanager
def _errors(item: bool = False) -> Iterator[None]:
    try:
        yield
    except Exception as exc:  # noqa: BLE001 - exchangelib raises whatever a strange answer causes
        # `from None`: the original can quote the answer, and with it the mail.
        raise _error(exc, item) from None


def _good(results: Any) -> Iterator[Any]:
    """exchangelib returns some errors in between the results."""
    for result in results:
        if isinstance(result, Exception):
            raise result
        yield result


def _paths(cls: type, *names: str) -> list[FieldPath]:
    return [FieldPath(field=cls.get_field_by_fieldname(name)) for name in names]


def _line(text: str | None) -> str:
    return " ".join((text or "").split())


def _address(mailbox: Mailbox | None) -> str:
    if mailbox is None:
        return ""
    name, address = _line(mailbox.name), _line(mailbox.email_address)
    return f"{name} <{address}>".strip() if address else name


class Client:
    def __init__(self, url: str, *, mailbox: str, username: str, password: str, auth: str, ca_certificate: str) -> None:
        if "@" not in mailbox:
            raise SourceError("The mailbox must be an email address")
        if not username or not password:
            raise AuthFailed("User name or password is missing")
        self._protocol = connect(url, username, password, auth, tls_context(ca_certificate))
        # The account makes a protocol itself, in the global cache. It gets one
        # without a password, which never connects, and is given ours instead.
        blank = Configuration(service_endpoint=url)
        self._ews = EwsAccount(
            mailbox, access_type=DELEGATE, autodiscover=False, config=blank, locale="en_US", default_timezone=EWSTimeZone("UTC")
        )
        with Protocol._protocol_cache_lock:
            Protocol._protocol_cache.pop(Protocol._cache_key(blank), None)
        self._ews.protocol = self._protocol
        self._root = Root(account=self._ews)

    def close(self) -> None:
        self._protocol.close()

    # ---- folders ---------------------------------------------------------

    def _known(self, cls: type) -> Any:
        """One of the folders every mailbox has, whatever it is called there."""
        mailbox = Mailbox(email_address=self._ews.primary_smtp_address)
        return cls(root=self._root, _distinguished_id=DistinguishedFolderId(id=cls.DISTINGUISHED_FOLDER_ID, mailbox=mailbox))

    def _tree(self) -> tuple[dict[str, list[Any]], set[str], Any]:
        """The mail folders by path, the paths of the excluded ones, and the inbox."""
        found = list(
            GetFolder(account=self._ews).call(
                folders=[self._known(cls) for cls in (Inbox, *_EXCLUDED)],
                additional_fields=_paths(Folder, "name"),
                shape=ID_ONLY,
            )
        )
        if len(found) != 1 + len(_EXCLUDED):
            raise ews.MalformedResponseError("folders are missing in the answer")
        inbox = found[0]
        if isinstance(inbox, Exception):
            raise inbox
        excluded = set()
        for folder in found[1:]:
            if isinstance(folder, _NOT_FOUND):
                continue
            if isinstance(folder, Exception):
                raise folder  # without its id its mails couldn't be left out
            excluded.add(folder.id)

        folders: dict[str, Any] = {}
        listing = FindFolder(account=self._ews, page_size=PAGE).call(
            folders=[self._known(MsgFolderRoot)],
            additional_fields=_paths(Folder, "name", "parent_folder_id", "folder_class"),
            restriction=None,
            shape=ID_ONLY,
            depth="Deep",
            max_items=MAX_FOLDERS,
            offset=0,
        )
        for folder in _good(listing):
            folders[folder.id] = folder
        if len(folders) >= MAX_FOLDERS:
            log.warning("mailbox has too many folders, the rest is left out", extra={"folders": len(folders)})

        paths: dict[str, list[Any]] = {}
        left_out: set[str] = set()
        for folder in folders.values():
            chain = [folder]
            while len(chain) < MAX_DEPTH and chain[-1].parent_folder_id and chain[-1].parent_folder_id.id in folders:
                chain.append(folders[chain[-1].parent_folder_id.id])
            # Folder names may contain a slash, so two folders can have one path: then it means both.
            path = "/".join(_line(part.name) for part in reversed(chain))
            if excluded.intersection(part.id for part in chain):
                left_out.add(path)
            # Folders made over IMAP can have a class of their own.
            elif (folder.folder_class or "IPF.Note").lower().startswith(("ipf.note", "ipf.imap")):
                paths.setdefault(path, []).append(folder)
        return paths, left_out, inbox

    def folders(self) -> list[str]:
        with _errors():
            return sorted(self._tree()[0], key=str.lower)

    # ---- mails -----------------------------------------------------------

    def refs(self, wanted: list[str], since: datetime) -> Iterator[Ref]:
        with _errors():
            paths, left_out, inbox = self._tree()
        chosen: dict[str, tuple[str, Any]] = {}
        for path in wanted:
            if path not in paths and path not in left_out:
                raise SourceError(f"The mailbox has no folder {path}")
            chosen.update((folder.id, (path, folder)) for folder in paths.get(path, []))
        if not wanted:
            path = next((path for path, found in paths.items() if any(folder.id == inbox.id for folder in found)), _line(inbox.name))
            chosen[inbox.id] = (path, inbox)

        # One request for a page at a time, so the folders' lists can take turns on the one connection.
        lists = [self._list(path, folder, since) for path, folder in chosen.values()]
        seen: set[tuple[str, str]] = set()
        for ref in heapq.merge(*lists, key=lambda ref: ref.date or since):
            if (ref.key, ref.folder) not in seen:  # a copy, or a page that moved on while reading
                seen.add((ref.key, ref.folder))
                yield ref

    def _list(self, path: str, folder: Any, since: datetime) -> Iterator[Ref]:
        moment = EWSDateTime.from_datetime(since.astimezone(UTC).replace(microsecond=0, tzinfo=EWSTimeZone("UTC")))
        received = _paths(Message, "datetime_received")
        with _errors():
            found = FindItem(account=self._ews, page_size=PAGE).call(
                folders=[folder],
                additional_fields=received + _paths(Message, "scanbutler_search_key"),
                restriction=Restriction(Q(datetime_received__gte=moment), folders=[folder], applies_to=Restriction.ITEMS),
                order_fields=[FieldOrder(received[0])],
                shape=ID_ONLY,
                query_string=None,
                depth=SHALLOW,
                calendar_view=None,
                max_items=MAX_ITEMS,
                offset=0,
            )
            count = 0
            for item in _good(found):
                count += 1
                if isinstance(item, _MAIL_CLASSES) and item.id:
                    yield Ref(key=_key(item), folder=path, date=_plain(item.datetime_received), data=item.id)
            if count >= MAX_ITEMS:
                log.warning("folder has too many mails, the newest are left out", extra={"mails": count})

    def _get(self, item_id: str, *names: str) -> Any:
        found = list(
            _good(GetItem(account=self._ews).call(items=[ItemId(id=item_id)], additional_fields=_paths(Message, *names), shape=ID_ONLY))
        )
        if len(found) != 1 or not isinstance(found[0], _MAIL_CLASSES):
            raise ItemError("The Exchange server didn't return this mail")
        return found[0]

    def load(self, ref: Ref) -> Item:
        with _errors(item=True):
            mail = self._get(
                ref.data, "subject", "author", "sender", "to_recipients", "datetime_sent", "datetime_received", "message_id", "attachments"
            )
            files = [file for file in mail.attachments or () if isinstance(file, FileAttachment) and file.attachment_id]
            sender = _address(mail.author or mail.sender)
            subject = _line(mail.subject)
            sent = _plain(mail.datetime_sent)
            return Item(
                ref=ref,
                date=_plain(mail.datetime_received) or ref.date or sent or datetime.now(UTC),
                attachments=tuple(self._attachments(files)),
                sender=sender,
                recipients=", ".join(filter(None, map(_address, mail.to_recipients or ()))),
                subject=subject,
                message_id=mail_id(mail.message_id or "", sender, subject, sent.isoformat() if sent else ""),
                body=lambda: self._body(ref.data, files),
            )

    def _attachments(self, files: list[FileAttachment]) -> Iterator[Attachment]:
        used: dict[str, int] = {}
        for file in files:
            # EWS attachment ids contain the mail's id and change with it, so they are no key.
            name = file.name or ""
            key = hashlib.sha256(f"{name}\0{file.size}".encode("utf-8", "surrogatepass")).hexdigest()[:32]
            used[key] = number = used.get(key, 0) + 1
            yield Attachment(
                key=f"{key}-{number}",
                name=name,
                read=self._reader(file),
                size=file.size,
                content_type=file.content_type or "",
            )

    def _reader(self, file: FileAttachment) -> Callable[[], bytes]:
        return lambda: self._read(file, MAX_FILE_BYTES)

    def _read(self, file: FileAttachment, limit: int) -> bytes:
        too_large = f"The file is larger than {limit // 2**20} MiB"
        if (file.size or 0) > limit:
            raise ItemError(too_large)
        with _errors(item=True):
            stream = GetAttachment(account=self._ews).stream_file_content(attachment_id=file.attachment_id)
            try:
                content = io.BytesIO()  # hands its memory over at the end, where joining parts would need it twice
                for part in stream:
                    content.write(part)
                    if content.tell() > limit:
                        raise ItemError(too_large)
                return content.getvalue()
            finally:
                stream.close()  # gives the connection back; without it the next request would wait for ever

    def _body(self, item_id: str, files: list[FileAttachment]) -> MailBody:
        with _errors(item=True):
            names = ["body"]
            if self._ews.version.build >= EXCHANGE_2013:
                names.append("text_body")
            mail = self._get(item_id, *names)
            body = mail.body or ""
            html = str(body) if isinstance(body, HTMLBody) else ""
            text = str(mail.text_body or "") if html else str(body)
        return MailBody(text=text, html=html, images=self._images(html, files))

    def _images(self, html: str, files: list[FileAttachment]) -> dict[str, tuple[str, bytes]]:
        images: dict[str, tuple[str, bytes]] = {}
        left = MAX_IMAGE_BYTES
        wanted = unquote(html).lower()
        for file in files:
            cid, kind = (file.content_id or "").strip().strip("<>"), (file.content_type or "").lower()
            if not cid or cid in images or not kind.startswith("image/") or f"cid:{cid}".lower() not in wanted:
                continue
            if len(images) >= MAX_IMAGES:
                break
            try:
                data = self._read(file, left)
            except ItemError:
                continue  # the text is worth more than its pictures
            images[cid] = (kind, data)
            left -= len(data)
        return images


def _plain(moment: datetime | None) -> datetime | None:
    """A normal datetime in UTC for exchangelib's own kind."""
    return datetime.fromtimestamp(moment.timestamp(), UTC) if moment is not None else None


def _key(item: Any) -> str:
    """A name for the mail that stays when it is moved.

    The EWS item id doesn't: it contains the folder, and changes with it. The
    search key (PidTagSearchKey) is made with the mail and kept from then on,
    also by copies. A sender's own copies can share it, so the time it was
    received belongs to the key: two mails sent from one are still two."""
    search_key = item.scanbutler_search_key
    received = _plain(item.datetime_received)
    if isinstance(search_key, bytes) and search_key:
        value = search_key.hex() if len(search_key) <= 64 else hashlib.sha256(search_key).hexdigest()
        return f"{value}@{received.isoformat() if received else ''}"
    return "id:" + hashlib.sha256(item.id.encode()).hexdigest()
