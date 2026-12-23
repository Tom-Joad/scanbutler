"""Microsoft Graph: mail from Exchange Online and Outlook.com, PDF files from OneDrive.

Only GET requests reach a mailbox or drive. Reading a message through Graph
leaves it unread: isRead changes only by an explicit PATCH, which nothing here sends.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import heapq
import logging
import re
from collections import deque
from collections.abc import Iterator
from datetime import UTC, datetime
from functools import partial
from typing import Any
from urllib.parse import quote

import httpx

from .graph_auth import MAX_ANSWER_BYTES, DeviceLogin, Reply, Tokens, error_code, new_client, poll_login, send, start_login
from .model import (
    MAX_FILE_BYTES,
    Account,
    Attachment,
    AuthFailed,
    Field,
    Item,
    ItemError,
    MailBody,
    Ref,
    SaveSecret,
    SourceError,
    Unavailable,
    is_pdf,
    mail_id,
)

__all__ = [
    "ONLINE_FIELDS", "OUTLOOK_FIELDS", "ONEDRIVE_FIELDS",
    "ExchangeOnlineSource", "OutlookSource", "OneDriveSource",
    "DeviceLogin", "start_login", "poll_login",
]  # fmt: skip

log = logging.getLogger(__name__)

HOST = "graph.microsoft.com"
GRAPH = f"https://{HOST}/v1.0"

_CLIENT_ID = Field("client_id", "Client ID", "Application (client) ID of your app registration", address=True)
ONLINE_FIELDS = (
    Field("tenant", "Tenant", "Directory (tenant) ID, or a domain such as example.onmicrosoft.com", address=True),
    _CLIENT_ID,
    Field("client_secret", "Client secret", "The secret's value, not its ID", secret=True),
    Field("mailbox", "Mailbox", "Address of the mailbox to read, such as scans@example.com", address=True, identity=True),
)
OUTLOOK_FIELDS = (_CLIENT_ID,)
ONEDRIVE_FIELDS = (
    _CLIENT_ID,
    Field(
        "tenant",
        "Tenant",
        "Empty for a personal Microsoft account. For work or school: the directory (tenant) ID or a domain such as example.onmicrosoft.com",
        required=False,
        address=True,
    ),
)

# Never offered and never read, with everything below them. These names work in every language.
LEFT_OUT = ("junkemail", "deleteditems", "recoverableitemsdeletions", "outbox", "drafts")
MAX_FOLDERS, MAX_DEPTH = 1000, 10
# Each OneDrive folder costs a request of its own, and a drive may hold thousands.
MAX_DRIVE_FOLDERS, MAX_DRIVE_DEPTH = 300, 3
MAX_KEY = 500
# Pictures inside one mail, for its PDF.
MAX_IMAGES, MAX_IMAGES_BYTES = 50, 50 * 2**20

_MAILBOX = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@[A-Za-z0-9.-]{1,253}")
_NO_MAILBOX = ("ErrorInvalidUser", "ErrorNonExistentMailbox", "MailboxNotEnabledForRESTAPI", "Request_ResourceNotFound", "ResourceNotFound")


def _key(value: str) -> str:
    return value if len(value) <= MAX_KEY else "sha256:" + hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _time(value: Any) -> datetime | None:
    try:
        found = datetime.fromisoformat(_text(value))
        return (found if found.tzinfo else found.replace(tzinfo=UTC)).astimezone(UTC)
    except (ValueError, OverflowError):
        return None


def _segment(value: str) -> str:
    """An id or name as one part of an address."""
    if value in ("", ".", ".."):
        raise SourceError("Unexpected name or ID from Microsoft")
    return quote(value, safe="")


# ---- requests -----------------------------------------------------------------


class _Graph:
    """GET requests with the account's token, which goes to Graph's own host and nowhere else."""

    def __init__(self, account: Account, save_secret: SaveSecret, denied: str, transport: httpx.BaseTransport | None) -> None:
        self._http = new_client(transport)
        self._tokens = Tokens(self._http, account, save_secret)
        self._denied = denied  # what to check when Microsoft refuses the access

    def close(self) -> None:
        self._http.close()

    def _own(self, url: httpx.URL) -> bool:
        return url.scheme == "https" and url.host == HOST and url.port is None and not url.userinfo and url.path.startswith("/v1.0/")

    def _get(self, url: httpx.URL, params: dict[str, str] | None = None, limit: int = MAX_ANSWER_BYTES) -> Reply:
        if not self._own(url):
            raise SourceError("Microsoft's answer points to an unexpected address")
        for renew in (False, True):
            # Immutable ids stay the same when a mail moves to another folder. The header counts per request.
            headers = {"Authorization": f"Bearer {self._tokens.get(renew)}", "Prefer": 'IdType="ImmutableId"'}
            reply = send(self._http, "GET", url, params=params, headers=headers, limit=limit)
            if reply.status != 401:
                return reply
        raise AuthFailed(f"Microsoft refuses the access token (HTTP 401). {self._denied}")

    def _check(self, reply: Reply, missing: SourceError) -> Reply:
        if reply.status == 200:
            return reply
        error = reply.json().get("error")
        code = error_code(error.get("code") if isinstance(error, dict) else None)
        if code in _NO_MAILBOX:
            raise SourceError(f"Microsoft finds no mailbox or drive for this account ({code}). Check the address and that it is hosted by Microsoft")
        if reply.status == 403:
            raise SourceError(f"Microsoft denies the access ({code}). {self._denied}")
        if reply.status in (404, 410):
            raise missing
        if reply.status >= 500:
            text = f"Microsoft Graph has a problem (HTTP {reply.status}, {code})"
            # A damaged mail fails like this every time and must not hold up the others.
            raise ItemError(text) if isinstance(missing, ItemError) else Unavailable(text)
        raise SourceError(f"Microsoft Graph refuses the request (HTTP {reply.status}, {code})")

    def json(self, path: str, params: dict[str, str], missing: SourceError) -> dict[str, Any]:
        return self._check(self._get(httpx.URL(GRAPH + path), params), missing).json()

    def pages(self, path: str, params: dict[str, str], missing: SourceError) -> Iterator[dict[str, Any]]:
        """The entries of a list, page by page as they are wanted."""
        url, query = httpx.URL(GRAPH + path), params
        seen: set[str] = set()
        while True:
            answer = self._check(self._get(url, query), missing).json()
            entries = answer.get("value")
            if not isinstance(entries, list):
                raise SourceError("Unexpected answer from Microsoft Graph")
            yield from (entry for entry in entries if isinstance(entry, dict))
            following = answer.get("@odata.nextLink")
            if not following:
                return
            if not isinstance(following, str) or following in seen:
                raise SourceError("Unexpected answer from Microsoft Graph")
            seen.add(following)
            try:
                url, query = httpx.URL(following), None
            except httpx.InvalidURL:
                raise SourceError("Unexpected answer from Microsoft Graph") from None

    def file(self, path: str) -> bytes:
        """A file's content, straight from Graph or from the address it redirects to.

        OneDrive answers with a redirect to a short-lived address that needs no
        token. Microsoft replaces that by the content itself from April 2027 on."""
        missing = ItemError("The file is no longer there")
        url = httpx.URL(GRAPH + path)
        for _ in range(4):
            own = self._own(url)
            reply = self._get(url, limit=MAX_FILE_BYTES) if own else send(self._http, "GET", url, limit=MAX_FILE_BYTES)
            if reply.status not in (301, 302, 303, 307, 308):
                if own:
                    return self._check(reply, missing).content
                if reply.status == 200:
                    return reply.content
                if reply.status == 401:  # the download server's trouble, not this file's or the sign-in's
                    raise Unavailable("Microsoft's download server refuses its own link (HTTP 401)")
                raise missing if reply.status in (404, 410) else ItemError(f"The download failed (HTTP {reply.status})")
            try:
                url = url.join(reply.headers.get("location", ""))
            except httpx.InvalidURL:
                raise ItemError("The download address is unusable") from None
            if url.scheme != "https" or not url.host or url.userinfo:
                raise ItemError("The download address is unusable")
        raise ItemError("Too many redirects")


# ---- mail -----------------------------------------------------------------------


def _address(value: Any) -> str:
    """ "Name <address>" from a Graph recipient."""
    inner = value.get("emailAddress") if isinstance(value, dict) else None
    if not isinstance(inner, dict):
        return ""
    name, address = (" ".join(_text(inner.get(part)).split()) for part in ("name", "address"))
    if not address or name == address:
        return address or name
    return f"{name} <{address}>".strip()


class _MailSource:
    """What Exchange Online and Outlook.com share."""

    _denied: str

    def __init__(self, account: Account, save_secret: SaveSecret, *, transport: httpx.BaseTransport | None = None) -> None:
        self._account = account
        self._graph = _Graph(account, save_secret, self._denied, transport)

    def close(self) -> None:
        self._graph.close()

    def _root(self) -> str:
        return "/me"

    def _left_out(self) -> set[str]:
        """The ids of the folders in LEFT_OUT, as far as the mailbox has them."""
        found = set()
        for name in LEFT_OUT:
            absent = SourceError("absent")
            try:
                found.add(_text(self._graph.json(f"{self._root()}/mailFolders/{name}", {"$select": "id"}, absent).get("id")))
            except SourceError as exc:
                if exc is not absent:
                    raise
        return found

    def _walk(self, wanted: set[str] | None = None) -> Iterator[tuple[str, str]]:
        """(path, id) of every folder, or of the wanted paths only.

        A path can come twice: a name may contain a slash."""
        left_out = self._left_out()
        queue = deque([(f"{self._root()}/mailFolders", "", 1)])
        count = 0
        while queue:
            address, parent, depth = queue.popleft()
            query = {"$select": "id,displayName,childFolderCount", "$top": "100"}
            for folder in self._graph.pages(address, query, SourceError("Microsoft finds no such mailbox or folder")):
                identifier, name = _text(folder.get("id")), _text(folder.get("displayName"))
                # Search folders show mails that are in other folders.
                if not identifier or not name or _text(folder.get("@odata.type")).endswith("mailSearchFolder"):
                    continue
                path = f"{parent}/{name}" if parent else name
                below = wanted is None or any(want.startswith(path + "/") for want in wanted)
                if identifier in left_out:
                    # Picked before it was moved to the trash, say: nothing to read, and no error.
                    if wanted is not None:
                        wanted -= {want for want in wanted if want == path or want.startswith(path + "/")}
                    continue
                count += 1
                if count > MAX_FOLDERS:
                    log.warning("mailbox has too many folders, the rest is left out", extra={"account": self._account.id, "limit": MAX_FOLDERS})
                    return
                if wanted is None or path in wanted:
                    yield path, identifier
                if below and folder.get("childFolderCount") and depth < MAX_DEPTH:
                    queue.append((f"{self._root()}/mailFolders/{_segment(identifier)}/childFolders", path, depth + 1))

    def folders(self) -> list[str]:
        return sorted({path for path, _ in self._walk()}, key=str.casefold)

    def _picked(self) -> list[tuple[str, str]]:
        if not self._account.folders:
            missing = SourceError("Microsoft finds no inbox for this account")
            inbox = self._graph.json(f"{self._root()}/mailFolders/inbox", {"$select": "id,displayName"}, missing)
            return [(_text(inbox.get("displayName")) or "Inbox", _text(inbox.get("id")) or "inbox")]
        wanted = set(self._account.folders)
        found = list(self._walk(wanted))  # takes what lies in the trash out of `wanted`
        missing_names = sorted(wanted - {path for path, _ in found})
        if missing_names:
            raise SourceError(f'The folder "{missing_names[0][:200]}" doesn\'t exist in the mailbox. Pick the folders again')
        return found

    def refs(self, since: datetime) -> Iterator[Ref]:
        # Together by date, so that the fetch's limit doesn't favour the first folder.
        epoch = datetime.min.replace(tzinfo=UTC)
        yield from heapq.merge(*(self._messages(path, identifier, since) for path, identifier in self._picked()), key=lambda ref: ref.date or epoch)

    def _messages(self, path: str, identifier: str, since: datetime) -> Iterator[Ref]:
        query = {
            "$select": "id,receivedDateTime",
            "$filter": f"receivedDateTime ge {since.astimezone(UTC):%Y-%m-%dT%H:%M:%SZ}",
            "$orderby": "receivedDateTime asc",
            "$top": "500",  # the whole list is read with every fetch
        }
        address = f"{self._root()}/mailFolders/{_segment(identifier)}/messages"
        for message in self._graph.pages(address, query, SourceError(f'The folder "{path[:200]}" is no longer there')):
            if found := _text(message.get("id")):
                yield Ref(_key(found), path, _time(message.get("receivedDateTime")), found)

    def load(self, ref: Ref) -> Item:
        address = f"{self._root()}/messages/{_segment(ref.data or ref.key)}"
        gone = ItemError("The mail is no longer there")
        fields = "subject,from,toRecipients,internetMessageId,sentDateTime,receivedDateTime"
        mail = self._graph.json(address, {"$select": fields}, gone)
        date = _time(mail.get("receivedDateTime")) or ref.date
        if date is None:
            raise ItemError("Microsoft names no date for the mail")
        # All five belong to the base type, so contentBytes stays out of the list.
        query = {"$select": "id,name,size,contentType,isInline", "$top": "100"}
        files: list[Attachment] = []
        images: list[str] = []
        for entry in self._graph.pages(f"{address}/attachments", query, gone):
            # An attached mail or a link to a cloud file: no file of its own.
            if _text(entry.get("@odata.type")).endswith(("itemAttachment", "referenceAttachment")) or not _text(entry.get("id")):
                continue
            size = entry.get("size")
            files.append(
                Attachment(
                    key=_key(entry["id"]),
                    name=_text(entry.get("name")),
                    read=partial(self._graph.file, f"{address}/attachments/{_segment(entry['id'])}/$value"),
                    size=size if isinstance(size, int) else None,
                    content_type=_text(entry.get("contentType")),
                )
            )
            if files[-1].content_type.lower().startswith("image/"):
                images.append(f"{address}/attachments/{_segment(entry['id'])}")
        sender, subject = _address(mail.get("from")), _text(mail.get("subject"))
        sent = _time(mail.get("sentDateTime"))
        recipients = mail.get("toRecipients")
        return Item(
            ref=ref,
            date=date,
            attachments=tuple(files),
            sender=sender,
            recipients=", ".join(filter(None, map(_address, recipients))) if isinstance(recipients, list) else "",
            subject=subject,
            message_id=mail_id(_text(mail.get("internetMessageId")), sender, subject, sent.isoformat() if sent else ""),
            body=partial(self._body, address, images),
        )

    def _body(self, address: str, images: list[str]) -> MailBody:
        body = self._graph.json(address, {"$select": "body"}, ItemError("The mail is no longer there")).get("body")
        if not isinstance(body, dict):
            return MailBody()
        content = _text(body.get("content"))
        if _text(body.get("contentType")).lower() != "html":
            return MailBody(text=content)
        return MailBody(html=content, images=self._images(images) if "cid:" in content.lower() else {})

    def _images(self, addresses: list[str]) -> dict[str, tuple[str, bytes]]:
        """The mail's pictures by Content-ID.

        contentId isn't part of the base type, so the list can't select it:
        each picture is read as a whole, with its content."""
        found: dict[str, tuple[str, bytes]] = {}
        total = 0
        for address in addresses[:MAX_IMAGES]:
            try:
                entry = self._graph.json(address, {}, ItemError("The picture is no longer there"))
                content = base64.b64decode(_text(entry.get("contentBytes")), validate=True)
            except (ItemError, binascii.Error, ValueError):
                continue  # the mail is readable without it
            name = _text(entry.get("contentId")).strip().strip("<>")
            total += len(content)
            if total > MAX_IMAGES_BYTES:
                break
            if name and content:
                found[name] = (_text(entry.get("contentType")), content)
        return found


class ExchangeOnlineSource(_MailSource):
    """A mailbox of Microsoft 365, read by an app with its own secret."""

    _denied = (
        "The app needs the role Application Mail.Read in Exchange Online (RBAC for Applications) with a scope that contains this mailbox. "
        "Changes there take up to 2 hours"
    )

    def _root(self) -> str:
        mailbox = self._account.settings.get("mailbox", "").strip()
        if not _MAILBOX.fullmatch(mailbox):
            raise SourceError("The mailbox must be an address such as scans@example.com")
        return f"/users/{_segment(mailbox)}"


class OutlookSource(_MailSource):
    """A personal Outlook.com mailbox, read with the sign-in of its owner."""

    _denied = "The app needs the delegated permission Mail.Read. Please sign in again and accept it"


# ---- OneDrive ---------------------------------------------------------------------


def _drive_path(folder: str) -> str:
    """A picked folder in one spelling: "/Scans/2026", or "/" for the root."""
    parts = [part for part in folder.split("/") if part]
    if any(part in (".", "..") for part in parts):
        raise SourceError(f'"{folder[:200]}" is no OneDrive folder')
    return "/" + "/".join(parts)


class OneDriveSource:
    """The PDF files directly in the picked folders of the signed-in person's own drive."""

    _denied = "The app needs the delegated permission Files.Read. Please sign in again and accept it"

    def __init__(self, account: Account, save_secret: SaveSecret, *, transport: httpx.BaseTransport | None = None) -> None:
        self._account = account
        self._graph = _Graph(account, save_secret, self._denied, transport)

    def close(self) -> None:
        self._graph.close()

    def _children(self, path: str, fields: str) -> Iterator[dict[str, Any]]:
        inner = "/".join(_segment(part) for part in path.split("/") if part)
        address = f"/me/drive/root:/{inner}:/children" if inner else "/me/drive/root/children"
        missing = SourceError("Microsoft finds no OneDrive for this account")
        if inner:
            missing = SourceError(f'The folder "{path[:200]}" doesn\'t exist in OneDrive. Pick the folders again')
        return self._graph.pages(address, {"$select": fields, "$top": "200"}, missing)

    def folders(self) -> list[str]:
        """The root and the folders below it, three levels deep. Shortcuts to other people's folders aren't in the list."""
        found = ["/"]
        queue = deque([("/", 1)])
        while queue:
            parent, depth = queue.popleft()
            try:
                for entry in self._children(parent, "id,name,folder"):
                    name, folder = _text(entry.get("name")), entry.get("folder")
                    if not isinstance(folder, dict) or name in ("", ".", "..") or "/" in name:
                        continue
                    if len(found) >= MAX_DRIVE_FOLDERS:
                        log.warning("OneDrive has too many folders, the rest is left out", extra={"account": self._account.id})
                        return sorted(found, key=str.casefold)
                    path = f"{parent.rstrip('/')}/{name}"
                    found.append(path)
                    if folder.get("childCount") and depth < MAX_DRIVE_DEPTH:
                        queue.append((path, depth + 1))
            except (AuthFailed, Unavailable):
                raise
            except SourceError:
                if parent == "/":
                    raise
                # One folder that can't be opened, such as the locked Personal Vault, doesn't hide the others.
                log.info("OneDrive folder can't be listed", extra={"account": self._account.id})
        return sorted(found, key=str.casefold)

    def refs(self, since: datetime) -> Iterator[Ref]:
        """Every PDF, without a date: an uploaded file can keep an old one, and would be missed."""
        fields = "id,name,size,cTag,eTag,file,malware,createdDateTime,lastModifiedDateTime"
        for path in dict.fromkeys(map(_drive_path, self._account.folders or ["/"])):
            for entry in self._children(path, fields):
                identifier, kind = _text(entry.get("id")), entry.get("file")
                # Without content: an upload that is still going on. Microsoft refuses the download of malware.
                if not identifier or not isinstance(kind, dict) or entry.get("size") == 0 or entry.get("malware") is not None:
                    continue
                if is_pdf(self._attachment(entry)):
                    # The cTag changes with the content only, the eTag with the name too.
                    version = _text(entry.get("cTag")) or _text(entry.get("eTag"))
                    yield Ref(_key(f"{identifier}:{version}"), path, None, entry)

    def _attachment(self, entry: dict[str, Any]) -> Attachment:
        size = entry.get("size")
        return Attachment(
            key="file",
            name=_text(entry.get("name")),
            read=partial(self._graph.file, f"/me/drive/items/{_segment(entry['id'])}/content"),
            size=size if isinstance(size, int) else None,
            content_type=_text(entry["file"].get("mimeType")),
        )

    def load(self, ref: Ref) -> Item:
        # The listing said everything already.
        dates = [date for date in (_time(ref.data.get("createdDateTime")), _time(ref.data.get("lastModifiedDateTime"))) if date]
        if not dates:
            raise ItemError("Microsoft names no date for the file")
        return Item(ref=ref, date=max(dates), attachments=(self._attachment(ref.data),))
