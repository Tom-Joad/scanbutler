"""PDF files in a Google Drive folder, read with a service account the folder is shared with.

Google's API is plain HTTP: a JWT signed with the account's key buys a token
for an hour, and the token lists and downloads. Its scope only allows reading.
"""

from __future__ import annotations

import base64
import json
import logging
import re
import time
from collections.abc import Iterator
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from .cloudhttp import Answer, Failed, TooLarge, latest, make_client, send
from .model import MAX_FILE_BYTES, Account, Attachment, AuthFailed, Field, Item, ItemError, Ref, SaveSecret, SourceError, Unavailable

log = logging.getLogger(__name__)

FIELDS = (
    Field(
        "service_account_key",
        "Service account key",
        "The whole content of the JSON file Google Cloud lets you download once",
        secret=True,
        multiline=True,
    ),
    Field(
        "folder",
        "Folder",
        "The folder's address in the browser, or its ID. Share the folder with the service account's email address first",
        identity=True,
    ),
)

TOKEN_URL = "https://oauth2.googleapis.com/token"
FILES_URL = "https://www.googleapis.com/drive/v3/files"
SCOPE = "https://www.googleapis.com/auth/drive.readonly"

_FOLDER = "application/vnd.google-apps.folder"
_ID = re.compile(r"[A-Za-z0-9_-]{10,200}")
_FILE_FIELDS = "id,name,mimeType,size,md5Checksum,headRevisionId,createdTime,modifiedTime"
_LIST_BYTES = 16 * 2**20
_MAX_PAGES = 100  # of 1000 files
_MAX_DEPTH = 5
_MAX_FOLDERS = 500
_PARENTS_PER_QUERY = 40
# Google reports these limits as 403, not as 429.
_RATE_REASONS = {"rateLimitExceeded", "userRateLimitExceeded", "dailyLimitExceeded", "RATE_LIMIT_EXCEEDED"}
_DISABLED_REASONS = {"accessNotConfigured", "SERVICE_DISABLED"}


class _NotFound(SourceError):
    pass


def folder_id(value: str) -> str:
    """The ID in a folder's address, or the ID itself."""
    value = value.strip()
    if "/" in value:
        try:
            parts = urlsplit(value)
        except ValueError:
            parts = urlsplit("")
        found = re.search(r"/folders/([^/]+)", parts.path)
        value = found[1] if found else parse_qs(parts.query).get("id", [""])[0]
        if parts.scheme != "https" or parts.hostname != "drive.google.com":
            value = ""
    if not _ID.fullmatch(value):
        raise SourceError("the folder is neither an address like https://drive.google.com/drive/folders/... nor a folder ID")
    return value


class _Key:
    """The service account's key file. Where to log in is fixed: a changed file must not send the login elsewhere."""

    def __init__(self, text: str) -> None:
        try:
            data = json.loads(text)
        except (ValueError, RecursionError):
            data = None
        if not isinstance(data, dict) or data.get("type") != "service_account":
            raise SourceError("the service account key isn't the JSON key file of a service account")
        if data.get("token_uri") != TOKEN_URL:
            raise SourceError(f"the service account key names another login address than {TOKEN_URL}")
        self.email, self.id = data.get("client_email"), data.get("private_key_id")
        if not isinstance(self.email, str) or not re.fullmatch(r"[^\s@]{1,200}@[A-Za-z0-9.-]{1,200}", self.email):
            raise SourceError("the service account key has no client_email")
        try:
            private = serialization.load_pem_private_key(str(data.get("private_key")).encode(), password=None)
        except (ValueError, TypeError, UnsupportedAlgorithm):
            private = None
        if not isinstance(private, rsa.RSAPrivateKey):
            raise SourceError("the private key in the service account key can't be read")
        self._private = private

    def assertion(self) -> str:
        # A little back in time, for a clock that runs fast.
        issued = int(time.time()) - 30
        header = {"alg": "RS256", "typ": "JWT"} | ({"kid": self.id} if isinstance(self.id, str) else {})
        claims = {"iss": self.email, "scope": SCOPE, "aud": TOKEN_URL, "iat": issued, "exp": issued + 3600}
        signed = b".".join(_base64(json.dumps(part).encode()) for part in (header, claims))
        return (signed + b"." + _base64(self._private.sign(signed, padding.PKCS1v15(), hashes.SHA256()))).decode()


def _base64(data: bytes) -> bytes:
    return base64.urlsafe_b64encode(data).rstrip(b"=")


def quote(value: str) -> str:
    """A string for the q parameter."""
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _shown(name: str) -> str:
    """A folder's name as part of a path; Drive allows a slash in it."""
    return name.replace("/", "\u2215")


class GoogleDriveSource:
    """Paths start at the configured folder, which is "/". Drive allows several
    folders of one name in the same place: their path means all of them."""

    def __init__(self, account: Account, save_secret: SaveSecret, transport: httpx.BaseTransport | None = None) -> None:
        self._picked = account.folders
        self._key = _Key(account.secrets.get("service_account_key", ""))
        self._root = folder_id(account.settings.get("folder", ""))
        self._http = make_client(transport=transport)
        self._token, self._token_until = "", 0.0

    def close(self) -> None:
        self._http.close()

    # ---- requests ----

    def _login(self) -> str:
        if self._token and time.monotonic() < self._token_until:
            return self._token
        form = {"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": self._key.assertion()}
        answer = send(self._http, "Google", "POST", TOKEN_URL, 2**20, data=form)
        data = answer.json()
        token, seconds = data.get("access_token"), data.get("expires_in")
        if answer.status == 200 and isinstance(token, str) and re.fullmatch(r"[\x21-\x7e]+", token):
            # Renewed early enough for the request it is used for.
            self._token = token
            self._token_until = time.monotonic() + (seconds if isinstance(seconds, int) else 3600) - 120
            return token
        error = data.get("error")
        error = error if isinstance(error, str) and re.fullmatch(r"[a-z_]{1,50}", error) else f"HTTP {answer.status}"
        hint = "the key may be deleted or disabled, or this machine's clock is wrong" if error == "invalid_grant" else "check the key in Google Cloud"
        if answer.status in (400, 401, 403):
            raise AuthFailed(f"Google refused the service account ({error}): {hint}")
        raise SourceError(f"Google's login gave an unusable answer ({error})")

    def _get(self, url: str, params: dict[str, str], limit: int) -> Answer:
        for attempt in (1, 2):
            headers = {"Authorization": f"Bearer {self._login()}"}
            answer = send(self._http, "Google Drive", "GET", url, limit, params=params | {"supportsAllDrives": "true"}, headers=headers)
            if answer.status != 401:
                break
            # Once more with a new token, in case this one ended early.
            self._token = ""
        if answer.status == 200:
            return answer
        if answer.status == 401:
            raise AuthFailed("Google Drive refused the service account's login (HTTP 401)")
        reasons = _reasons(answer)
        if answer.status == 403 and reasons & _RATE_REASONS:
            raise Unavailable("Google Drive's request limit is reached")
        if answer.status == 403 and reasons & _DISABLED_REASONS:
            raise SourceError("the Google Drive API isn't enabled in the service account's project")
        if answer.status == 404:
            raise _NotFound("not found (HTTP 404)")
        why = ", ".join(sorted(reasons)) or "no reason given"
        raise SourceError(f"Google Drive refused the request (HTTP {answer.status}: {why})")

    def _list(self, query: str, fields: str) -> Iterator[dict[str, Any]]:
        params = {
            "q": f"{query} and trashed = false",
            "includeItemsFromAllDrives": "true",
            "pageSize": "1000",
            "fields": f"nextPageToken,incompleteSearch,files({fields})",
        }
        for _ in range(_MAX_PAGES):
            try:
                data = self._get(FILES_URL, params, _LIST_BYTES).json()
            except TooLarge:
                raise SourceError("Google Drive's list of files is too large") from None
            files = data.get("files")
            if not isinstance(files, list):
                raise SourceError("Google Drive gave an unusable list of files")
            if data.get("incompleteSearch"):
                log.warning("Google Drive didn't search everything, files may be missing until the next fetch")
            for entry in files:
                if isinstance(entry, dict) and _ID.fullmatch(str(entry.get("id"))) and isinstance(entry.get("name"), str):
                    yield entry
            token = data.get("nextPageToken")
            if not token:
                return
            params["pageToken"] = str(token)
        raise SourceError(f"the folder holds more than {_MAX_PAGES * 1000} files")

    # ---- folders ----

    def _check_root(self) -> None:
        """An unknown folder lists as an empty one, so it is asked for itself."""
        try:
            data = self._get(f"{FILES_URL}/{self._root}", {"fields": "id,mimeType,trashed"}, _LIST_BYTES).json()
        except _NotFound:
            raise SourceError(f"the Google Drive folder {self._root} wasn't found: share it with {self._key.email}") from None
        if data.get("mimeType") != _FOLDER:
            raise SourceError(f"{self._root} in Google Drive is not a folder")
        if data.get("trashed"):
            raise SourceError(f"the Google Drive folder {self._root} is in the trash")

    def _children(self, parents: list[str]) -> Iterator[tuple[str, str, str]]:
        """The folders in these folders as (parent, id, name)."""
        for start in range(0, len(parents), _PARENTS_PER_QUERY):
            asked = parents[start : start + _PARENTS_PER_QUERY]
            within = " or ".join(f"{quote(parent)} in parents" for parent in asked)
            for entry in self._list(f"({within}) and mimeType = {quote(_FOLDER)}", "id,name,parents"):
                for parent in entry.get("parents") or []:
                    if parent in asked:
                        yield parent, entry["id"], _shown(entry["name"])

    def folders(self) -> list[str]:
        self._check_root()
        found, level, seen = {"/"}, {self._root: ""}, {self._root}
        for _ in range(_MAX_DEPTH):
            below: dict[str, str] = {}
            for parent, child, name in self._children(list(level)):
                if child in seen:
                    continue
                if len(seen) > _MAX_FOLDERS:
                    log.warning("Google Drive: more than %d folders, the rest isn't listed", _MAX_FOLDERS)
                    return sorted(found)
                seen.add(child)
                below[child] = f"{level[parent]}/{name}"
                found.add(below[child])
            if not below:
                break
            level = below
        return sorted(found)

    def _resolve(self, path: str) -> list[str]:
        ids = [self._root]
        for part in filter(None, path.split("/")):
            ids = [child for _, child, name in self._children(ids) if name == part]
            if not ids:
                raise SourceError(f"the folder {path} wasn't found in Google Drive")
        return ids

    # ---- files ----

    def refs(self, since: datetime) -> Iterator[Ref]:
        """Everything, without a date: an uploaded file keeps its old modification date."""
        self._check_root()
        seen: set[str] = set()
        for path in self._picked or ["/"]:
            files = [entry for folder in self._resolve(path) for entry in self._list(f"{quote(folder)} in parents", _FILE_FIELDS)]
            for entry in sorted(filter(_wanted, files), key=_date):
                # Content, not `version`: that one also counts renames and shares.
                key = f"{entry['id']}:{entry.get('md5Checksum') or entry.get('headRevisionId')}"[:500]
                if key not in seen:
                    seen.add(key)
                    yield Ref(key, path, None, entry)

    def load(self, ref: Ref) -> Item:
        entry = ref.data
        file = Attachment(entry["id"], entry["name"], lambda: self._read(entry), _size(entry), str(entry.get("mimeType", "")))
        return Item(ref, _date(entry), (file,))

    def _read(self, entry: dict[str, Any]) -> bytes:
        if (_size(entry) or 0) > MAX_FILE_BYTES:
            raise ItemError(f"larger than {MAX_FILE_BYTES // 2**20} MB")
        self._login()  # its trouble isn't this file's
        try:
            return self._get(f"{FILES_URL}/{entry['id']}", {"alt": "media"}, MAX_FILE_BYTES).body
        except Failed as exc:
            raise ItemError(str(exc)) from None  # the listing worked a moment ago
        except (AuthFailed, Unavailable, ItemError):
            raise
        except SourceError as exc:
            # Only this file: its owner may forbid downloads, or it is gone by now.
            raise ItemError(f"the file can't be downloaded: {exc}") from None


def _reasons(answer: Answer) -> set[str]:
    """Google's reasons for an error, in its older and its newer format."""
    error = answer.json().get("error")
    if not isinstance(error, dict):
        return set()
    entries = [entry for name in ("errors", "details") if isinstance(error.get(name), list) for entry in error[name]]
    reasons = [entry.get("reason") for entry in entries if isinstance(entry, dict)]
    return {reason for reason in reasons if isinstance(reason, str) and re.fullmatch(r"\w{1,60}", reason)}


def _wanted(entry: dict[str, Any]) -> bool:
    """PDFs with content. Google's own documents, shortcuts and folders have neither checksum nor revision."""
    kind = str(entry.get("mimeType", ""))
    if kind.startswith("application/vnd.google-apps.") or not (entry.get("md5Checksum") or entry.get("headRevisionId")):
        return False
    return _size(entry) != 0 and (kind == "application/pdf" or entry["name"].lower().endswith(".pdf"))


def _size(entry: dict[str, Any]) -> int | None:
    value = str(entry.get("size", ""))
    return int(value) if re.fullmatch(r"[0-9]{1,18}", value) else None


def _date(entry: dict[str, Any]) -> datetime:
    return latest(*(_time(entry.get(name)) for name in ("createdTime", "modifiedTime")))


def _time(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value)
        return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
    except (ValueError, TypeError, OverflowError):
        return None
