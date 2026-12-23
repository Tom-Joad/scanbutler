from __future__ import annotations

import base64
from datetime import datetime, timezone
from html import escape
from urllib.parse import quote, unquote

import httpx
import pytest

from scanbutler.ingress import nextcloud
from scanbutler.ingress.model import Account, AuthFailed, ItemError, SourceError, Unavailable
from scanbutler.ingress.nextcloud import NextcloudSource, parse_xml, server_url

SINCE = datetime(2026, 1, 1, tzinfo=timezone.utc)
UID = "jane doe@example.com"
SPACES = 'xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns" xmlns:nc="http://nextcloud.org/ns"'


def multistatus(*responses: str) -> httpx.Response:
    return httpx.Response(207, text=f'<?xml version="1.0"?><d:multistatus {SPACES}>{"".join(responses)}</d:multistatus>')


def response(href: str, props: str) -> str:
    missing = "<d:propstat><d:prop><nc:upload_time/></d:prop><d:status>HTTP/1.1 404 Not Found</d:status></d:propstat>"
    good = f"<d:propstat><d:prop>{props}</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat>"
    return f"<d:response><d:href>{escape(href)}</d:href>{good}{missing}</d:response>"


def folder_props(encrypted: int = 0) -> str:
    return f"<d:resourcetype><d:collection/></d:resourcetype><nc:is-encrypted>{encrypted}</nc:is-encrypted>"


def file_props(id: int, etag: str = "e1", size: int = 8, kind: str = "application/pdf", created: int = 0) -> str:
    return (
        f"<d:resourcetype/><oc:fileid>{id}</oc:fileid><d:getetag>&quot;{etag}&quot;</d:getetag><d:getcontentlength>{size}</d:getcontentlength>"
        f"<d:getcontenttype>{kind}</d:getcontenttype><d:getlastmodified>Tue, 01 Jan 2019 00:00:00 GMT</d:getlastmodified>"
        f"<nc:creation_time>{created}</nc:creation_time>"
    )


class FakeNextcloud:
    """`tree` maps paths ("/Scans/a.pdf") to properties; anything but reading fails the test."""

    def __init__(self, tree: dict[str, str] | None = None, base: str = "", uid: str = UID) -> None:
        self.tree, self.base, self.uid = {"": folder_props()} | (tree or {}), base, uid
        self.requests: list[httpx.Request] = []
        self.answers: dict[str, httpx.Response] = {}  # by path below the user's root
        self.every: httpx.Response | None = None
        self.extra = ""  # more responses in every folder

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.method in ("GET", "PROPFIND") and request.url.host == "cloud.example.com"
        assert request.headers["Authorization"] == "Basic " + base64.b64encode("jane@login:app-pass".encode()).decode()
        assert "Cookie" not in request.headers
        if self.every:
            return self.every
        raw, dav = request.url.raw_path.decode(), f"{self.base}/remote.php/dav/"
        if raw == dav:
            assert request.headers["Depth"] == "0"
            href = f"{dav}principals/users/{quote(self.uid, safe='')}/"
            return multistatus(response(dav, f"<d:current-user-principal><d:href>{escape(href)}</d:href></d:current-user-principal>"))
        home = f"{dav}files/{quote(self.uid, safe='')}"
        assert raw.startswith(home)
        path = unquote(raw.removeprefix(home)).rstrip("/")
        if path in self.answers:
            return self.answers[path]
        if path not in self.tree:
            return httpx.Response(404)
        if request.method == "GET":
            return httpx.Response(200, content=b"%PDF-1.7", headers={"Set-Cookie": "session=1; Path=/"})
        assert request.headers["Depth"] == "1"
        inside = [name for name in self.tree if name == path or name.rpartition("/")[0] == path and name]
        return multistatus(*(response(home + quote(name) + ("/" if "collection" in self.tree[name] else ""), self.tree[name]) for name in inside), self.extra)


def source(cloud, folders=(), url: str = "https://cloud.example.com", **settings) -> NextcloudSource:
    account = Account("0" * 16, "Cloud", "nextcloud", folders=list(folders))
    account.settings = {"url": url, "user": "jane@login"} | settings
    account.secrets = {"password": "app-pass"}
    return NextcloudSource(account, lambda name, value: None, httpx.MockTransport(cloud))


@pytest.mark.parametrize("base", ["", "/my%20cloud"])
def test_reads_only_finished_pdfs_directly_in_the_folder(base):
    cloud = FakeNextcloud(
        {
            "/Scans": folder_props(),
            "/Scans/50% #1? ä+b.pdf": file_props(1, created=1777716000),
            "/Scans/typed": file_props(2),
            "/Scans/empty.pdf": file_props(3, size=0),
            "/Scans/big.pdf.part": file_props(4),
            "/Scans/note.txt": file_props(5, kind="text/plain"),
            "/Scans/Sub": folder_props(),
            "/Scans/Sub/c.pdf": file_props(6),
            "/top.pdf": file_props(7),
        },
        base,
    )
    src = source(cloud, ["/Scans"], "https://cloud.example.com" + base)
    refs = list(src.refs(SINCE))
    items = [src.load(ref) for ref in refs]
    assert [item.attachments[0].name for item in items] == ["typed", "50% #1? ä+b.pdf"]
    assert all(ref.date is None and ref.folder == "/Scans" for ref in refs)
    # Uploaded in 2026, though the file itself is from 2019.
    assert items[1].date == datetime(2026, 5, 2, 10, tzinfo=timezone.utc)
    assert [item.attachments[0].read() for item in items] == [b"%PDF-1.7"] * 2
    assert [ref.key.split(":")[0] for ref in source(cloud, (), "https://cloud.example.com" + base).refs(SINCE)] == ["7"]


def test_key_follows_the_content_not_the_name():
    def keys(tree):
        return [ref.key for ref in source(FakeNextcloud(tree)).refs(SINCE)]

    assert keys({"/a.pdf": file_props(1)}) == keys({"/b.pdf": file_props(1)})
    assert keys({"/a.pdf": file_props(1)}) != keys({"/a.pdf": file_props(1, "e2")})


def test_folders_without_encrypted_and_broken_ones():
    tree = {"/A b": folder_props(), "/A b/C": folder_props(), "/Secret": folder_props(1), "/Away": folder_props(), "/x.pdf": file_props(1)}
    cloud = FakeNextcloud(tree)
    cloud.answers["/Away"] = httpx.Response(503)
    assert source(cloud).folders() == ["/", "/A b", "/A b/C", "/Away"]


def test_folders_are_bounded(monkeypatch):
    deep = {"/d" * i: folder_props() for i in range(1, 12)}
    assert len(source(FakeNextcloud(deep)).folders()) == 1 + nextcloud._MAX_DEPTH
    monkeypatch.setattr(nextcloud, "_MAX_FOLDERS", 4)
    assert len(source(FakeNextcloud({f"/{i}": folder_props() for i in range(9)})).folders()) == 4


@pytest.mark.parametrize(
    "href",
    [
        "/remote.php/dav/files/other/evil.pdf",
        "/remote.php/dav/files/{uid}/../other/evil.pdf",
        "/remote.php/dav/files/{uid}/%2e%2e/evil.pdf",
        "/remote.php/dav/files/{uid}/..%2Fevil.pdf",
        "/remote.php/dav/files/{uid}/Sub/evil.pdf",
        "https://evil.example.com/remote.php/dav/files/{uid}/evil.pdf",
        "//evil.example.com/remote.php/dav/files/{uid}/evil.pdf",
        "/remote.php/dav/files/{uid}/%ff.pdf",
        "https://[bad/evil.pdf",
        "",
    ],
)
def test_addresses_outside_the_folder_are_left_out(href):
    cloud = FakeNextcloud({"/good.pdf": file_props(1)})
    cloud.extra = response(href.replace("{uid}", quote(UID, safe="")), file_props(666))
    assert [ref.key.split(":")[0] for ref in source(cloud).refs(SINCE)] == ["1"]


def test_user_id_that_is_a_path_is_refused():
    for uid in ("..", "a/b", ""):
        with pytest.raises(SourceError):
            source(FakeNextcloud(uid=uid)).folders()


def test_picked_folder_cannot_climb():
    with pytest.raises(SourceError, match="unusable"):
        list(source(FakeNextcloud(), ["/../other"]).refs(SINCE))


def test_missing_folder_is_named():
    with pytest.raises(SourceError, match="/Missing"):
        list(source(FakeNextcloud(), ["/Missing"]).refs(SINCE))


@pytest.mark.parametrize(
    "answer, kind, text",
    [
        (httpx.Response(401), AuthFailed, "app password"),
        (httpx.Response(403), SourceError, "denied"),
        (httpx.Response(400), SourceError, "trusted_domains"),
        (httpx.Response(404), SourceError, "no Nextcloud"),
        (httpx.Response(200, text="<html>"), SourceError, "address"),
        (httpx.Response(207, text="<html>"), SourceError, "address"),
        (httpx.Response(423), Unavailable, "423"),
        (httpx.Response(429), Unavailable, "429"),
        (httpx.Response(503, headers={"Retry-After": "120", "X-Nextcloud-Maintenance-Mode": "1"}), Unavailable, "503"),
        (httpx.Response(301, headers={"Location": "https://new.example.com/x?token=secret"}), SourceError, "https://new.example.com "),
        (httpx.Response(302, headers={"Location": "https://[x"}), SourceError, "redirects"),
    ],
)
def test_errors(answer, kind, text):
    cloud = FakeNextcloud()
    cloud.every = answer
    with pytest.raises(SourceError, match=text) as caught:
        source(cloud).folders()
    assert type(caught.value) is kind and "secret" not in str(caught.value) and "app-pass" not in str(caught.value)
    assert len(cloud.requests) == 1
    if "Retry-After" in answer.headers:
        assert caught.value.retry_after == 120


def test_network_error_is_unavailable():
    def broken(request):
        raise httpx.ConnectError("connection refused")

    with pytest.raises(Unavailable):
        source(broken).folders()


def test_file_errors(monkeypatch):
    cloud = FakeNextcloud({"/a.pdf": file_props(1), "/big.pdf": file_props(2, size=2**21)})
    monkeypatch.setattr(nextcloud, "MAX_FILE_BYTES", 2**20)
    src = source(cloud)
    a, big = [src.load(ref).attachments[0] for ref in src.refs(SINCE)]
    for answer, kind in (
        (httpx.Response(403), ItemError),
        (httpx.Response(404), ItemError),
        (httpx.Response(423), Unavailable),
        (httpx.Response(500), ItemError),
        (httpx.Response(503, headers={"Retry-After": "120"}), Unavailable),
        (httpx.Response(401), AuthFailed),
        (httpx.Response(200, content=b"x" * (2**20 + 1)), ItemError),
    ):
        cloud.answers["/a.pdf"] = answer
        with pytest.raises(kind):
            a.read()
    asked = len(cloud.requests)
    with pytest.raises(ItemError):
        big.read()
    assert len(cloud.requests) == asked


def test_xml_with_a_document_type_is_refused(tmp_path):
    secret = tmp_path / "secret"
    secret.write_text("secret")
    assert parse_xml(f'<!DOCTYPE a [<!ENTITY x SYSTEM "file://{secret}">]><a>&x;</a>'.encode()) is None
    assert parse_xml(b'<!DOCTYPE a [<!ENTITY x "xx"><!ENTITY y "&x;&x;">]><a>&y;</a>') is None
    assert parse_xml(b'<!DOCTYPE a SYSTEM "http://evil.example.com/a.dtd"><a/>') is None
    assert parse_xml(b"") is None and parse_xml(b"<a>") is None
    assert parse_xml(b"<a/>").tag == "a"


def test_large_list_is_refused(monkeypatch):
    monkeypatch.setattr(nextcloud, "_LIST_BYTES", 2000)
    cloud = FakeNextcloud({f"/{i}.pdf": file_props(i) for i in range(20)})
    with pytest.raises(SourceError, match="too many files"):
        list(source(cloud).refs(SINCE))


@pytest.mark.parametrize(
    "value, wanted",
    [
        ("https://cloud.example.com/", "https://cloud.example.com"),
        (" https://cloud.example.com:8443/next/ ", "https://cloud.example.com:8443/next"),
        ("https://cloud.example.com/index.php/apps/files", "https://cloud.example.com"),
        ("https://cloud.example.com/next/remote.php/dav/files/jane/", "https://cloud.example.com/next"),
        ("https://[::1]/", "https://[::1]"),
    ],
)
def test_server_address(value, wanted):
    assert server_url(value) == wanted


@pytest.mark.parametrize("value", ["", "cloud.example.com", "http://cloud.example.com", "https://", "https://a:b@cloud.example.com", "https://cloud.example.com/../x", "https://a:b/", "https://[x/"])
def test_other_server_addresses_are_refused(value):
    with pytest.raises(SourceError):
        server_url(value)


def test_settings_that_cannot_work_are_refused():
    with pytest.raises(SourceError, match="colon"):
        source(FakeNextcloud(), user="a:b")
    with pytest.raises(SourceError, match="PEM"):
        source(FakeNextcloud(), ca_certificate="nonsense")
