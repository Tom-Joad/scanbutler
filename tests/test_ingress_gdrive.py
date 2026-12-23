from __future__ import annotations

import base64
import json
import re
from datetime import datetime, timezone
from urllib.parse import parse_qs

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from scanbutler.ingress import cloudhttp, gdrive
from scanbutler.ingress.gdrive import GoogleDriveSource, folder_id, quote
from scanbutler.ingress.cloudhttp import Failed
from scanbutler.ingress.model import Account, AuthFailed, ItemError, SourceError, Unavailable

SINCE = datetime(2026, 1, 1, tzinfo=timezone.utc)
ROOT = "root-folder-01"
PRIVATE = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PEM = PRIVATE.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
FOLDER = "application/vnd.google-apps.folder"


def key(**changes) -> str:
    data = {"type": "service_account", "private_key_id": "k1", "private_key": PEM, "client_email": "scan@project.example.com"}
    return json.dumps(data | {"token_uri": gdrive.TOKEN_URL, "auth_uri": "https://evil.example.com/"} | changes)


def pdf(id: str, name: str, parent: str = ROOT, **changes) -> dict:
    entry = {"id": id, "name": name, "mimeType": "application/pdf", "size": "8", "md5Checksum": f"md5-{id}", "parents": [parent]}
    return entry | {"createdTime": "2026-05-02T10:00:00.000Z", "modifiedTime": "2019-01-01T00:00:00.000Z"} | changes


def folder(id: str, name: str, parent: str = ROOT) -> dict:
    return {"id": id, "name": name, "mimeType": FOLDER, "parents": [parent]}


class FakeDrive:
    """Answers the queries the source writes; anything but reading fails the test."""

    def __init__(self, *entries: dict, page: int = 1000) -> None:
        self.entries, self.page = [{"id": ROOT, "name": "Scans", "mimeType": FOLDER, "parents": []}, *entries], page
        self.requests: list[httpx.Request] = []
        self.answers: list[httpx.Response] = []  # given first, to API requests
        self.logins = 0
        self.token_answer: httpx.Response | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if str(request.url) == gdrive.TOKEN_URL:
            assert request.method == "POST"
            self.logins += 1
            return self.token_answer or httpx.Response(200, json={"access_token": f"token-{self.logins}", "expires_in": 3599})
        assert request.method == "GET" and str(request.url).startswith(gdrive.FILES_URL)
        assert request.headers["Authorization"] == f"Bearer token-{self.logins}"
        assert request.url.params["supportsAllDrives"] == "true"
        if self.answers:
            return self.answers.pop(0)
        if request.url.path != "/drive/v3/files":
            found = [entry for entry in self.entries if entry["id"] == request.url.path.rsplit("/", 1)[1]]
            if not found:
                return error(404, "notFound")
            return httpx.Response(200, content=b"%PDF-1.7") if request.url.params.get("alt") == "media" else httpx.Response(200, json=found[0])
        query = request.url.params["q"]
        assert request.url.params["includeItemsFromAllDrives"] == "true" and query.endswith("and trashed = false")
        parents = re.findall(r"'([^']+)' in parents", query)
        hits = [e for e in self.entries if set(e["parents"]) & set(parents) and not e.get("trashed")]
        if "mimeType =" in query:
            hits = [entry for entry in hits if entry["mimeType"] == FOLDER]
        start = int(request.url.params.get("pageToken", 0))
        more = {"nextPageToken": str(start + self.page)} if start + self.page < len(hits) else {}
        return httpx.Response(200, json={"files": hits[start : start + self.page], **more})


def error(status: int, reason: str) -> httpx.Response:
    return httpx.Response(status, json={"error": {"code": status, "errors": [{"reason": reason, "message": "secret detail"}]}})


def source(drive, folders=(), **settings) -> GoogleDriveSource:
    account = Account("0" * 16, "Drive", "google-drive", folders=list(folders))
    account.settings = {"folder": ROOT}
    account.secrets = {"service_account_key": key()} | settings
    return GoogleDriveSource(account, lambda name, value: None, httpx.MockTransport(drive))


def names(source) -> list[str]:
    return [source.load(ref).attachments[0].name for ref in source.refs(SINCE)]


def test_login_is_a_signed_jwt_for_reading_only():
    drive = FakeDrive()
    source(drive).folders()
    form = parse_qs(drive.requests[0].content.decode())
    assert form["grant_type"] == ["urn:ietf:params:oauth:grant-type:jwt-bearer"]
    signed, signature = form["assertion"][0].rsplit(".", 1)
    decode = lambda part: base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))  # noqa: E731
    PRIVATE.public_key().verify(decode(signature), signed.encode(), padding.PKCS1v15(), hashes.SHA256())
    header, claims = (json.loads(decode(part)) for part in signed.split("."))
    assert header == {"alg": "RS256", "typ": "JWT", "kid": "k1"}
    assert claims["scope"] == "https://www.googleapis.com/auth/drive.readonly" and claims["aud"] == gdrive.TOKEN_URL
    assert claims["iss"] == "scan@project.example.com" and claims["exp"] - claims["iat"] == 3600
    assert drive.logins == 1


@pytest.mark.parametrize("token_uri", ["https://evil.example.com/token", "http://oauth2.googleapis.com/token", gdrive.TOKEN_URL + "/", None])
def test_key_with_another_login_address_is_refused(token_uri):
    with pytest.raises(SourceError, match="login address"):
        source(FakeDrive(), service_account_key=key(token_uri=token_uri))


@pytest.mark.parametrize("text", ["", "[]", "{", "[" * 100_000, key(type="authorized_user"), key(private_key="x"), key(private_key=None), key(client_email="a\nb")])
def test_unusable_key_is_refused_without_showing_it(text):
    with pytest.raises(SourceError) as caught:
        source(FakeDrive(), service_account_key=text)
    assert "PRIVATE" not in str(caught.value)


@pytest.mark.parametrize(
    "value",
    [
        ROOT,
        f" https://drive.google.com/drive/folders/{ROOT}?usp=sharing ",
        f"https://drive.google.com/drive/u/1/folders/{ROOT}",
        f"https://drive.google.com/open?id={ROOT}",
    ],
)
def test_folder_address_or_id(value):
    assert folder_id(value) == ROOT


@pytest.mark.parametrize("value", ["", "a' or 'b' in parents", f"https://evil.example.com/folders/{ROOT}", "https://drive.google.com/drive/my-drive", "https://[x/"])
def test_other_folder_values_are_refused(value):
    with pytest.raises(SourceError):
        folder_id(value)


def test_quote_escapes_for_the_query():
    assert quote("quinn's paper\\essay") == r"'quinn\'s paper\\essay'"


def test_lists_only_finished_pdfs_directly_in_the_folder():
    drive = FakeDrive(
        pdf("file-000002", "b.pdf", createdTime="2026-05-03T10:00:00Z"),
        pdf("file-000001", "a.PDF", mimeType="application/octet-stream"),
        pdf("file-000003", "empty.pdf", size="0"),
        pdf("file-000004", "note.txt", mimeType="text/plain"),
        pdf("file-000005", "gone.pdf", trashed=True),
        {"id": "file-000006", "name": "doc.pdf", "mimeType": "application/vnd.google-apps.document", "parents": [ROOT], "size": "9"},
        {"id": "file-000007", "name": "link.pdf", "mimeType": "application/vnd.google-apps.shortcut", "parents": [ROOT]},
        folder("folder-0001", "Sub"),
        pdf("file-000008", "sub.pdf", "folder-0001"),
        page=2,
    )
    src = source(drive)
    refs = list(src.refs(SINCE))
    assert [ref.key for ref in refs] == ["file-000001:md5-file-000001", "file-000002:md5-file-000002"]
    assert all(ref.date is None and ref.folder == "/" for ref in refs)
    item = src.load(refs[0])
    # Uploaded in 2026, though the file itself is from 2019.
    assert item.date == datetime(2026, 5, 2, 10, tzinfo=timezone.utc)
    assert item.attachments[0].read() == b"%PDF-1.7" and item.attachments[0].size == 8 and item.body is None


def test_key_follows_the_content_not_the_name():
    drive = FakeDrive(pdf("file-000001", "a.pdf"))
    src = source(drive)
    before = [ref.key for ref in src.refs(SINCE)]
    drive.entries[1]["name"] = "renamed.pdf"
    assert [ref.key for ref in src.refs(SINCE)] == before
    drive.entries[1]["md5Checksum"] = "other"
    assert [ref.key for ref in src.refs(SINCE)] != before


def test_folders_and_picked_paths():
    drive = FakeDrive(
        folder("folder-0001", "Bob's"),
        folder("folder-0002", "2026/05", "folder-0001"),
        folder("folder-0003", "Bob's"),
        pdf("file-000001", "one.pdf", "folder-0001"),
        pdf("file-000002", "two.pdf", "folder-0002"),
        pdf("file-000003", "three.pdf", "folder-0003"),
    )
    assert source(drive).folders() == ["/", "/Bob's", "/Bob's/2026\u221505"]
    # Two folders of one name are both meant.
    assert names(source(drive, ["/Bob's"])) == ["one.pdf", "three.pdf"]
    assert names(source(drive, ["/Bob's/2026\u221505"])) == ["two.pdf"]
    with pytest.raises(SourceError, match="/Missing"):
        list(source(drive, ["/Missing"]).refs(SINCE))


def test_folders_end_with_a_loop_and_at_the_limits(monkeypatch):
    chain = [folder(f"folder-{i:04}", f"f{i}", ROOT if i == 0 else f"folder-{i - 1:04}") for i in range(20)]
    loop = {"id": "folder-0000", "name": "loop", "mimeType": FOLDER, "parents": ["folder-0001"]}
    assert len(source(FakeDrive(*chain, loop)).folders()) == 1 + gdrive._MAX_DEPTH
    monkeypatch.setattr(gdrive, "_MAX_FOLDERS", 3)
    assert len(source(FakeDrive(*(folder(f"folder-{i:04}", f"f{i}") for i in range(9)))).folders()) == 4


def test_endless_pages_end(monkeypatch):
    monkeypatch.setattr(gdrive, "_MAX_PAGES", 3)
    with pytest.raises(SourceError, match="more than"):
        list(source(FakeDrive(*(pdf(f"file-{i:06}", "a.pdf") for i in range(9)), page=1)).refs(SINCE))


def test_unshared_folder_is_named_with_the_address_to_share_it_with():
    drive = FakeDrive()
    drive.entries.clear()
    with pytest.raises(SourceError, match=f"{ROOT}.*scan@project.example.com"):
        source(drive).folders()


@pytest.mark.parametrize(
    "answer, kind",
    [
        (error(403, "rateLimitExceeded"), Unavailable),
        (error(403, "userRateLimitExceeded"), Unavailable),
        (error(429, "rateLimitExceeded"), Unavailable),
        (error(503, "backendError"), Failed),
        (error(403, "accessNotConfigured"), SourceError),
        (error(403, "insufficientFilePermissions"), SourceError),
        (httpx.Response(403, content=b"<html>"), SourceError),
        (httpx.Response(200, content=b"<html>"), SourceError),
        (httpx.Response(302, headers={"Location": "https://evil.example.com/?t=secret"}), SourceError),
    ],
)
def test_errors(answer, kind):
    drive = FakeDrive()
    drive.answers = [answer]
    with pytest.raises(SourceError) as caught:
        source(drive).folders()
    assert type(caught.value) is kind and "secret" not in str(caught.value)
    assert {request.url.host for request in drive.requests} == {"oauth2.googleapis.com", "www.googleapis.com"}


def test_refused_token_is_renewed_once():
    drive = FakeDrive()
    drive.answers = [error(401, "authError")]
    assert source(drive).folders() == ["/"] and drive.logins == 2
    drive = FakeDrive()
    drive.answers = [error(401, "authError"), error(401, "authError")]
    with pytest.raises(AuthFailed):
        source(drive).folders()
    assert drive.logins == 2


@pytest.mark.parametrize(
    "answer, kind",
    [
        (httpx.Response(400, json={"error": "invalid_grant", "error_description": "secret"}), AuthFailed),
        (httpx.Response(401, json={"error": "invalid_client"}), AuthFailed),
        (httpx.Response(500), Failed),
        (httpx.Response(200, json={"access_token": "a\r\nb"}), SourceError),
    ],
)
def test_login_errors(answer, kind):
    drive = FakeDrive()
    drive.token_answer = answer
    with pytest.raises(SourceError) as caught:
        source(drive).folders()
    assert type(caught.value) is kind and "secret" not in str(caught.value) and len(drive.requests) == 1


def test_file_that_cannot_be_downloaded_is_only_its_own_problem():
    drive = FakeDrive(pdf("file-000001", "a.pdf"))
    src = source(drive)
    read = src.load(next(src.refs(SINCE))).attachments[0].read
    for answer, kind in ((error(403, "cannotDownloadFile"), ItemError), (error(404, "notFound"), ItemError), (error(503, "x"), ItemError), (error(429, "x"), Unavailable)):
        drive.answers = [answer]
        with pytest.raises(kind):
            read()


def test_large_file_stops_while_loading(monkeypatch):
    monkeypatch.setattr(gdrive, "MAX_FILE_BYTES", 2**20)
    sent = []

    def endless():
        for i in range(1000):
            sent.append(i)
            yield b"x" * 2**16

    drive = FakeDrive(pdf("file-000001", "a.pdf"), pdf("file-000002", "b.pdf", size=str(2**21)))
    src = source(drive)
    lying, honest = [src.load(ref).attachments[0] for ref in src.refs(SINCE)]
    drive.answers = [httpx.Response(200, content=endless())]
    with pytest.raises(ItemError):
        lying.read()
    assert len(sent) < 20
    asked = len(drive.requests)
    with pytest.raises(ItemError):
        honest.read()
    assert len(drive.requests) == asked


@pytest.mark.parametrize("value, seconds", [("120", 120), ("", None), ("soon", None), ("-5", None), ("999999999", 86400), ("Wed, 21 Oct 2015 07:28:00 GMT", 0)])
def test_retry_after(value, seconds):
    assert cloudhttp.retry_after({"Retry-After": value}) == seconds
