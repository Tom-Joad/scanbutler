"""PDF files in Nextcloud folders, read over WebDAV with an app password."""

from __future__ import annotations

import hashlib
import logging
import re
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import quote, unquote, urlsplit

import httpx
from lxml import etree

from .cloudhttp import Answer, Failed, TooLarge, http_date, latest, make_client, send
from .model import MAX_FILE_BYTES, Account, Attachment, AuthFailed, Field, Item, ItemError, Ref, SaveSecret, SourceError, Unavailable

log = logging.getLogger(__name__)

FIELDS = (
    Field("url", "Server address", "Such as https://cloud.example.com", address=True, identity=True),
    Field("user", "User name", "As you type it to log in", address=True, identity=True),
    Field("password", "App password", "From Nextcloud's personal settings, Security, Devices & sessions; not your normal password", secret=True),
    Field(
        "ca_certificate",
        "CA certificate",
        "Only when the server's certificate comes from your own authority: that authority's certificate in PEM format",
        required=False,
        address=True,
        multiline=True,
    ),
)

_NS = {"d": "DAV:", "oc": "http://owncloud.org/ns", "nc": "http://nextcloud.org/ns"}
_PROPS = (
    "d:resourcetype d:getcontentlength d:getcontenttype d:getlastmodified d:getetag oc:fileid"
    " nc:creation_time nc:upload_time nc:is-encrypted nc:contained-folder-count"
).split()
# A file takes about 1 kB of the list.
_LIST_BYTES = 64 * 2**20
_MAX_DEPTH = 5
_MAX_FOLDERS = 500
# Every folder is a request of its own, and someone waits for the list.
_FOLDERS_SECONDS = 40
_UNFINISHED = (".part", ".filepart", ".crdownload", ".tmp")


@dataclass(frozen=True)
class _Entry:
    path: tuple[str, ...]  # below the user's root
    folder: bool
    file_id: str
    etag: str  # with its quotes
    size: int | None
    content_type: str
    date: datetime
    encrypted: bool
    may_hold_folders: bool


class _NotFound(SourceError):
    pass


def server_url(value: str) -> str:
    """The server's address without a slash at the end; Nextcloud's own pages and its WebDAV address are cut down to it."""
    try:
        parts = urlsplit(value.strip())
        port = parts.port
    except ValueError:
        parts, port = urlsplit(""), None
    if parts.scheme != "https" or not parts.hostname:
        raise SourceError("the server address has to start with https://")
    if parts.username is not None or parts.password is not None:
        raise SourceError("the server address must not contain a user name or password")
    path = re.split(r"/(?:remote\.php|index\.php|apps|login)(?:/|$)", parts.path)[0].rstrip("/")
    segments = [unquote(part) for part in path.split("/")[1:]]
    if any(part in ("", ".", "..") for part in segments):
        raise SourceError("the server address has an unusable path")
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    return f"https://{host}" + (f":{port}" if port else "") + "".join("/" + quote(part, safe="") for part in segments)


class NextcloudSource:
    """Paths start at the user's files, which are "/"."""

    def __init__(self, account: Account, save_secret: SaveSecret, transport: httpx.BaseTransport | None = None) -> None:
        self._picked = account.folders
        user, password = account.settings.get("user", "").strip(), account.secrets.get("password", "").strip()
        if not user or ":" in user:
            raise SourceError("the user name is empty or has a colon, which the login can't transport")
        self._dav = server_url(account.settings.get("url", "")) + "/remote.php/dav"
        self._http = make_client(account.settings.get("ca_certificate", ""), httpx.BasicAuth(user, password), transport)
        self._user_id = ""

    def close(self) -> None:
        self._http.close()

    # ---- requests ----

    def _send(self, method: str, url: str, limit: int, **options) -> Answer:
        answer = send(self._http, "Nextcloud", method, url, limit, **options)
        if answer.status in (200, 207):
            return answer
        if answer.status == 401:
            raise AuthFailed("Nextcloud refused the login: check the user name and use an app password")
        if answer.status == 404:
            raise _NotFound("not found (HTTP 404)")
        hint = {
            400: ": the address may be missing in Nextcloud's trusted_domains",
            403: ": access denied; the app password has to allow access to files",
            405: ": something in front of Nextcloud may block WebDAV",
        }.get(answer.status, "")
        raise SourceError(f"Nextcloud refused the request (HTTP {answer.status}){hint}")

    def _propfind(self, url: str, depth: int, props: list[str] | tuple[str, ...]) -> list[etree._Element]:
        names = "".join(f"<{prop}/>" for prop in props)
        spaces = " ".join(f'xmlns:{prefix}="{uri}"' for prefix, uri in _NS.items())
        body = f'<?xml version="1.0"?><d:propfind {spaces}><d:prop>{names}</d:prop></d:propfind>'
        headers = {"Depth": str(depth), "Content-Type": "application/xml; charset=utf-8"}
        try:
            answer = self._send("PROPFIND", url, _LIST_BYTES, content=body.encode(), headers=headers)
        except TooLarge:
            raise SourceError("the folder holds too many files") from None
        root = parse_xml(answer.body) if answer.status == 207 else None
        if root is None or root.tag != "{DAV:}multistatus":
            raise SourceError("the server didn't answer like a Nextcloud; check its address")
        return root.findall("d:response", _NS)

    def _home(self) -> str:
        """The address of the user's files. It needs the user's ID, which can
        differ from the name used to log in (an email address, or LDAP)."""
        if not self._user_id:
            try:
                responses = self._propfind(self._dav + "/", 0, ["d:current-user-principal"])
            except _NotFound:
                raise SourceError("there is no Nextcloud at the server address (HTTP 404)") from None
            for response in responses:
                href = response.findtext("d:propstat/d:prop/d:current-user-principal/d:href", "", _NS)
                path = self._below(href, self._dav)
                if path and len(path) == 3 and path[:2] == ("principals", "users"):
                    self._user_id = path[2]
                    break
            else:
                raise SourceError("the server didn't say which user this is; is it a Nextcloud?")
        return f"{self._dav}/files/{quote(self._user_id, safe='')}"

    @staticmethod
    def _below(href: str, base: str) -> tuple[str, ...] | None:
        """The decoded path of `href` below `base`; None when it points anywhere else."""
        try:
            parts, wanted = urlsplit(href.strip()), urlsplit(base)
            if (parts.scheme or parts.netloc) and (parts.scheme, parts.netloc.lower()) != (wanted.scheme, wanted.netloc.lower()):
                return None
            # Decoded part by part: an encoded slash must not become a separator.
            path = [unquote(part, errors="strict") for part in parts.path.rstrip("/").split("/")]
            start = [unquote(part) for part in wanted.path.split("/")]
        except ValueError:
            return None
        rest = path[len(start) :]
        if path[: len(start)] != start or any(part in ("", ".", "..") or "/" in part or "\0" in part for part in rest):
            return None
        return tuple(rest)

    def _list(self, path: tuple[str, ...]) -> list[_Entry]:
        """What is directly in the folder."""
        home = self._home()
        shown = "/" + "/".join(path)
        try:
            responses = self._propfind(home + "".join("/" + quote(part, safe="") for part in path) + "/", 1, _PROPS)
        except _NotFound:
            raise SourceError(f"the folder {shown} wasn't found in Nextcloud") from None
        entries, itself, refused = [], False, 0
        for response in responses:
            where = self._below(response.findtext("d:href", "", _NS), home)
            if where == path:
                itself = True
                if not _is_folder(response):
                    raise SourceError(f"{shown} in Nextcloud is not a folder")
            elif where is None or where[:-1] != path:
                refused += 1
            else:
                entries.append(_entry(where, response))
        if not itself:
            raise SourceError("the server answers for another path than asked; check its address")
        if refused:
            log.warning("Nextcloud: %d entries outside the folder left out", refused)
        return entries

    # ---- folders ----

    def folders(self) -> list[str]:
        until = time.monotonic() + _FOLDERS_SECONDS
        found, waiting = ["/"], [()]
        # One level after the other, so a limit cuts off the deepest ones.
        for path in waiting:
            if len(found) >= _MAX_FOLDERS or time.monotonic() > until:
                log.warning("Nextcloud: too many folders, only the first %d are listed", len(found))
                break
            try:
                entries = self._list(path)
            except AuthFailed:
                raise
            except SourceError as exc:
                if not path:
                    raise
                # Such as an external storage that is away.
                log.warning("Nextcloud: the folders below one folder can't be listed: %s", exc)
                continue
            for entry in entries:
                # End-to-end encrypted files can't be read here.
                if entry.folder and not entry.encrypted:
                    found.append("/" + "/".join(entry.path))
                    if entry.may_hold_folders and len(entry.path) < _MAX_DEPTH:
                        waiting.append(entry.path)
        return sorted(found[:_MAX_FOLDERS])

    # ---- files ----

    def refs(self, since: datetime) -> Iterator[Ref]:
        """Everything, without a date: an uploaded file keeps its old modification date."""
        seen: set[str] = set()
        for folder in self._picked or ["/"]:
            path = tuple(filter(None, folder.split("/")))
            if any(part in (".", "..") or "\0" in part for part in path):
                raise SourceError("a picked folder has an unusable path")
            for entry in sorted(filter(_wanted, self._list(path)), key=lambda entry: entry.date):
                if not entry.file_id or not entry.etag:
                    raise SourceError("the server gives its files no ID; is it a Nextcloud?")
                # Nextcloud gives a file a new etag when its content is written,
                # and keeps it when the file is renamed or moved (it only
                # touches the folders' etags then).
                version = hashlib.sha256(entry.etag.encode("utf-8", "surrogatepass")).hexdigest()[:32]
                key = f"{entry.file_id}:{version}"
                if key not in seen:
                    seen.add(key)
                    yield Ref(key, folder, None, entry)

    def load(self, ref: Ref) -> Item:
        entry: _Entry = ref.data
        file = Attachment(entry.file_id, entry.path[-1], lambda: self._read(entry), entry.size, entry.content_type)
        return Item(ref, entry.date, (file,))

    def _read(self, entry: _Entry) -> bytes:
        if (entry.size or 0) > MAX_FILE_BYTES:
            raise ItemError(f"larger than {MAX_FILE_BYTES // 2**20} MB")
        # Built from the checked path, never the address the server gave.
        url = self._home() + "".join("/" + quote(part, safe="") for part in entry.path)
        try:
            return self._send("GET", url, MAX_FILE_BYTES).body
        except Failed as exc:
            raise ItemError(str(exc)) from None  # the listing worked a moment ago
        except (AuthFailed, Unavailable, ItemError):
            raise
        except SourceError as exc:
            # Only this file: an access rule may protect it, or it is gone by now.
            raise ItemError(f"the file can't be downloaded: {exc}") from None


def parse_xml(data: bytes) -> etree._Element | None:
    """The root element, None when it can't be read. A document type is refused: entities come with it."""
    parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False, dtd_validation=False, huge_tree=False)
    try:
        root = etree.fromstring(data, parser)
    except (etree.XMLSyntaxError, ValueError):
        return None
    return root if root is not None and root.getroottree().docinfo.internalDTD is None else None


def _props(response: etree._Element) -> dict[str, etree._Element]:
    """The properties the server has; it lists the unknown ones with a status of 404."""
    found = {}
    for propstat in response.findall("d:propstat", _NS):
        if re.match(r"HTTP/\S+ 200\b", propstat.findtext("d:status", "", _NS)):
            found |= {str(prop.tag): prop for prop in propstat.iterfind("d:prop/*", _NS)}
    return found


def _is_folder(response: etree._Element) -> bool:
    kind = _props(response).get("{DAV:}resourcetype")
    return kind is not None and kind.find("d:collection", _NS) is not None


def _entry(path: tuple[str, ...], response: etree._Element) -> _Entry:
    props = _props(response)

    def text(name: str) -> str:
        prefix, local = name.split(":")
        found = props.get(f"{{{_NS[prefix]}}}{local}")
        return (found.text or "").strip() if found is not None else ""

    def number(name: str) -> int | None:
        return int(text(name)) if re.fullmatch(r"[0-9]{1,18}", text(name)) else None

    def moment(name: str) -> datetime | None:
        # 0 when Nextcloud doesn't know it.
        try:
            return datetime.fromtimestamp(number(name) or 0, timezone.utc) if number(name) else None
        except (ValueError, OverflowError, OSError):
            return None

    file_id = text("oc:fileid")
    return _Entry(
        path=path,
        folder=_is_folder(response),
        file_id=file_id if re.fullmatch(r"\w{1,100}", file_id) else "",
        etag=text("d:getetag"),
        size=number("d:getcontentlength"),
        content_type=text("d:getcontenttype"),
        date=latest(http_date(text("d:getlastmodified")), moment("nc:creation_time"), moment("nc:upload_time")),
        encrypted=text("nc:is-encrypted") == "1",
        # Older servers don't count them.
        may_hold_folders=number("nc:contained-folder-count") != 0,
    )


def _wanted(entry: _Entry) -> bool:
    """PDFs with content; an empty or a .part file may still be uploading."""
    name = entry.path[-1].lower()
    if entry.folder or entry.size == 0 or name.endswith(_UNFINISHED):
        return False
    return name.endswith(".pdf") or entry.content_type.lower().split(";")[0].strip() == "application/pdf"
