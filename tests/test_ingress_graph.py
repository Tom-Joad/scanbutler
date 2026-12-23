"""The Graph sources against a simulated Microsoft (httpx.MockTransport)."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime
from urllib.parse import parse_qs

import httpx
import pytest

from scanbutler.ingress import graph, graph_auth
from scanbutler.ingress.model import Account, AuthFailed, ItemError, SourceError, Unavailable, mail_id

APP = "11111111-2222-3333-4444-555555555555"
SINCE = datetime(2026, 12, 1, tzinfo=UTC)
V1 = "https://graph.microsoft.com/v1.0"


def online(**settings) -> Account:
    values = {"tenant": "example.onmicrosoft.com", "client_id": APP, "mailbox": "scans@example.com", **settings}
    return Account("a" * 16, "Mail", "exchange-online", settings=values, secrets={"client_secret": "s3cret"})


def personal(kind="outlook", **settings) -> Account:
    return Account("b" * 16, "Mine", kind, settings={"client_id": APP, **settings}, secrets={"refresh_token": "refresh-0"})


class Microsoft:
    """Answers by "METHOD host path"; a list of answers is used up one by one, its last one stays."""

    def __init__(self, routes=None):
        self.routes = routes or {}
        self.seen: list[httpx.Request] = []
        self.forms: list[dict[str, str]] = []
        self.tokens = 0
        self.token_answers: list[httpx.Response] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        assert request.url.scheme == "https"
        if request.url.host == "login.microsoftonline.com":
            self.forms.append({k: v[0] for k, v in parse_qs(request.content.decode()).items()})
            if self.token_answers:
                return self.token_answers.pop(0)
            self.tokens += 1
            answer = {"access_token": f"access-{self.tokens}", "expires_in": 3599}
            if self.forms[-1]["grant_type"] == "refresh_token":
                answer["refresh_token"] = f"refresh-{self.tokens}"
            return httpx.Response(200, json=answer)
        assert request.method == "GET", "nothing may be changed"
        found = self.routes.get(f"{request.url.host}{request.url.path}")
        if isinstance(found, list):
            found = found.pop(0) if len(found) > 1 else found[0]
        if callable(found):
            found = found(request)
        if found is None:
            return httpx.Response(404, json={"error": {"code": "ErrorItemNotFound", "message": "secret text"}})
        if isinstance(found, httpx.Response):  # a fresh one: a response can be read once
            return httpx.Response(found.status_code, headers=found.headers, content=found.content)
        return httpx.Response(200, json=found)

    def paths(self, host="graph.microsoft.com"):
        return [request.url.path for request in self.seen if request.url.host == host]


def routes(root: str, given: dict) -> dict:
    return {f"graph.microsoft.com/v1.0{root}{path}": answer for path, answer in given.items()}


def source(microsoft, account=None, kind=graph.ExchangeOnlineSource, saved=None):
    save = (lambda name, value: saved.append((name, value))) if saved is not None else (lambda name, value: None)
    return kind(account or online(), save, transport=httpx.MockTransport(microsoft))


@pytest.fixture(autouse=True)
def naps(monkeypatch):
    taken: list[float] = []
    monkeypatch.setattr(graph_auth.time, "sleep", taken.append)
    graph_auth._polls.clear()
    return taken


MAILBOX = "/users/scans@example.com"
INBOX = {"/mailFolders/inbox": {"id": "IN", "displayName": "Inbox"}}


def folder(identifier, name, children=0, **more):
    return {"id": identifier, "displayName": name, "childFolderCount": children, **more}


TREE = {
    "/mailFolders/junkemail": {"id": "JUNK"},
    "/mailFolders/deleteditems": {"id": "TRASH"},
    "/mailFolders/drafts": {"id": "DRAFT"},
    "/mailFolders": {
        "value": [
            folder("IN", "Posteingang", 1),
            folder("JUNK", "Junk-E-Mail", 1),
            folder("TRASH", "Papierkorb", 1),
            folder("DRAFT", "Entwürfe"),
            folder("SEARCH", "Unread", **{"@odata.type": "#microsoft.graph.mailSearchFolder"}),
        ],
        "@odata.nextLink": f"{V1}{MAILBOX}/mailFolders2?$skip=5",
    },
    "/mailFolders2": {"value": [folder("AR", "Archiv")]},
    "/mailFolders/IN/childFolders": {"value": [folder("INV", "Rechnungen")]},
}


# ---- mail -------------------------------------------------------------------


def test_folders_walk_pages_and_leave_out_spam_and_trash():
    microsoft = Microsoft(routes(MAILBOX, TREE))
    assert source(microsoft).folders() == ["Archiv", "Posteingang", "Posteingang/Rechnungen"]
    assert not [path for path in microsoft.paths() if "JUNK" in path or "TRASH" in path]


def test_only_mail_read_is_asked_for():
    microsoft = Microsoft(routes("/me", TREE | {"/mailFolders": {"value": []}}))
    source(microsoft, personal(), graph.OutlookSource).folders()
    assert microsoft.forms[0]["scope"] == "https://graph.microsoft.com/Mail.Read offline_access"
    assert microsoft.seen[0].url.path == "/consumers/oauth2/v2.0/token"


def test_refs_of_the_inbox_follow_pages():
    first = {"value": [{"id": "m1", "receivedDateTime": "2026-12-02T08:00:00Z"}], "@odata.nextLink": f"{V1}{MAILBOX}/more?$skip=1"}
    microsoft = Microsoft(routes(MAILBOX, INBOX | {"/mailFolders/IN/messages": first, "/more": {"value": [{"id": "m2"}]}}))
    refs = list(source(microsoft).refs(SINCE))
    assert [(ref.key, ref.folder) for ref in refs] == [("m1", "Inbox"), ("m2", "Inbox")]
    assert refs[0].date == datetime(2026, 12, 2, 8, tzinfo=UTC)
    listing = next(request for request in microsoft.seen if request.url.path.endswith("/IN/messages"))
    assert listing.url.params["$filter"] == "receivedDateTime ge 2026-12-01T00:00:00Z"
    assert listing.url.params["$orderby"] == "receivedDateTime asc"
    assert all(request.headers["prefer"] == 'IdType="ImmutableId"' for request in microsoft.seen if request.url.host == graph.HOST)
    assert microsoft.seen[-1].url.query == b"$skip=1"


@pytest.mark.parametrize(
    "link",
    [
        "https://evil.example.com/v1.0/x",
        "http://graph.microsoft.com/v1.0/x",
        "https://graph.microsoft.com@evil.example.com/v1.0/x",
        "https://user@graph.microsoft.com/v1.0/x",
        "https://graph.microsoft.com:8443/v1.0/x",
        "https://graph.microsoft.com.evil.example.com/v1.0/x",
        "//evil.example.com/v1.0/x",
        "https://[bad",
        7,
    ],
)
def test_hostile_next_link_never_gets_a_request(link):
    microsoft = Microsoft(routes(MAILBOX, INBOX | {"/mailFolders/IN/messages": {"value": [{"id": "m1"}], "@odata.nextLink": link}}))
    with pytest.raises(SourceError):
        list(source(microsoft).refs(SINCE))
    assert {request.url.host for request in microsoft.seen} == {graph.HOST, "login.microsoftonline.com"}
    assert len(microsoft.paths()) == 2


def test_next_link_loop_ends():
    page = {"value": [], "@odata.nextLink": f"{V1}{MAILBOX}/mailFolders/IN/messages?$skip=1"}
    with pytest.raises(SourceError):
        list(source(Microsoft(routes(MAILBOX, INBOX | {"/mailFolders/IN/messages": page}))).refs(SINCE))


def test_picked_folders_come_together_by_date():
    messages = {
        "/mailFolders/AR/messages": {"value": [{"id": "a", "receivedDateTime": "2026-12-03T00:00:00Z"}]},
        "/mailFolders/INV/messages": {"value": [{"id": "b", "receivedDateTime": "2026-12-02T00:00:00Z"}]},
    }
    account = online()
    account.folders = ["Archiv", "Posteingang/Rechnungen"]
    refs = list(source(Microsoft(routes(MAILBOX, TREE | messages)), account).refs(SINCE))
    assert [(ref.key, ref.folder) for ref in refs] == [("b", "Posteingang/Rechnungen"), ("a", "Archiv")]


def test_picked_trash_is_left_out_and_unknown_folder_is_named():
    account = online()
    account.folders = ["Papierkorb/Old", "Junk-E-Mail"]
    microsoft = Microsoft(routes(MAILBOX, TREE))
    assert list(source(microsoft, account).refs(SINCE)) == []
    assert account.folders == ["Papierkorb/Old", "Junk-E-Mail"]
    account.folders = ["Gone"]
    with pytest.raises(SourceError, match="Gone"):
        list(source(microsoft, account).refs(SINCE))


MAIL = {
    "subject": "Invoice 1",
    "from": {"emailAddress": {"name": "Shop\r\nBcc: x", "address": "shop@example.com"}},
    "toRecipients": [{"emailAddress": {"name": "scans@example.com", "address": "scans@example.com"}}],
    "internetMessageId": "<1@example.com>",
    "sentDateTime": "2026-12-02T07:59:00Z",
    "receivedDateTime": "2026-12-02T08:00:00Z",
}


def attachment(identifier, name, kind="fileAttachment", **more):
    return {"@odata.type": f"#microsoft.graph.{kind}", "id": identifier, "name": name, "size": 3, "contentType": "application/pdf", **more}


def loaded(more=None, attachments=None):
    entries = attachments or [
        attachment("f1", "invoice.pdf"),
        attachment("i1", "Mail", "itemAttachment"),
        attachment("r1", "cloud.pdf", "referenceAttachment"),
        attachment("p1", "logo.png", contentType="image/png", isInline=True),
    ]
    microsoft = Microsoft(routes(MAILBOX + "/messages/m1", {"": MAIL, "/attachments": {"value": entries}, **(more or {})}))
    return microsoft, source(microsoft).load(graph.Ref("m1", "Inbox", None, "m1"))


def test_load_reads_headers_and_file_attachments_only():
    microsoft, item = loaded({"/attachments/f1/$value": httpx.Response(200, content=b"%PDF")})
    assert [file.name for file in item.attachments] == ["invoice.pdf", "logo.png"]
    assert item.sender == "Shop Bcc: x <shop@example.com>" and item.recipients == "scans@example.com"
    assert item.message_id == mail_id("<1@example.com>", item.sender, "Invoice 1", "2026-12-02T07:59:00+00:00")
    assert item.date == datetime(2026, 12, 2, 8, tzinfo=UTC)
    selected = next(request for request in microsoft.seen if request.url.path.endswith("/attachments")).url.params["$select"]
    assert "content" not in selected.replace("contentType", "")
    assert not [path for path in microsoft.paths() if path.endswith("$value")], "files are read only when wanted"
    assert item.attachments[0].read() == b"%PDF"


def test_attachment_over_the_limit_is_refused(monkeypatch):
    monkeypatch.setattr(graph, "MAX_FILE_BYTES", 10)
    for response in (httpx.Response(200, content=b"x" * 11), httpx.Response(200, content=iter([b"x" * 6, b"x" * 6]))):
        microsoft = Microsoft()
        mail = source(lambda request, answer=response: answer if request.url.host == graph.HOST else microsoft(request))
        with pytest.raises(ItemError):
            mail._graph.file("/x")


def test_body_with_inline_pictures_is_read_lazily():
    picture = {"contentId": "<logo@x>", "contentType": "image/png", "contentBytes": base64.b64encode(b"PNG").decode()}
    microsoft, item = loaded({"/attachments/p1": picture})
    before = len(microsoft.seen)
    microsoft.routes[f"{graph.HOST}/v1.0{MAILBOX}/messages/m1"] = {"body": {"contentType": "html", "content": '<img src="cid:logo@x">'}}
    body = item.body()
    assert body.images == {"logo@x": ("image/png", b"PNG")} and body.html.startswith("<img")
    assert len(microsoft.seen) == before + 2
    microsoft.routes[f"{graph.HOST}/v1.0{MAILBOX}/messages/m1"] = {"body": {"contentType": "text", "content": "Hello"}}
    assert item.body().text == "Hello" and item.body().html == ""


def test_moved_mail_and_damaged_mail_concern_this_mail_only():
    with pytest.raises(ItemError):
        source(Microsoft()).load(graph.Ref("m9", data="m9"))
    broken = Microsoft(routes(MAILBOX, {"/messages/m9": httpx.Response(500, json={"error": {"code": "ErrorInternalServerError"}})}))
    with pytest.raises(ItemError):
        source(broken).load(graph.Ref("m9", data="m9"))


# ---- tokens and errors ----------------------------------------------------------


def test_access_token_is_kept_and_renewed_once_after_401():
    answers = [httpx.Response(401), {"id": "IN", "displayName": "Inbox"}]
    microsoft = Microsoft(routes(MAILBOX, {"/mailFolders/inbox": answers, "/mailFolders/IN/messages": {"value": []}}))
    list(source(microsoft).refs(SINCE))
    used = [request.headers["authorization"] for request in microsoft.seen if request.url.host == graph.HOST]
    assert used == ["Bearer access-1", "Bearer access-2", "Bearer access-2"]
    assert microsoft.forms[0] == {
        "client_id": APP, "client_secret": "s3cret", "grant_type": "client_credentials", "scope": "https://graph.microsoft.com/.default",
    }  # fmt: skip


def test_second_401_is_auth_failed():
    microsoft = Microsoft(routes(MAILBOX, {"/mailFolders/inbox": httpx.Response(401)}))
    with pytest.raises(AuthFailed):
        list(source(microsoft).refs(SINCE))
    assert microsoft.tokens == 2


def test_refresh_token_is_rotated():
    saved, account = [], personal()
    microsoft = Microsoft(routes("/me", {"/mailFolders/inbox": [httpx.Response(401), {"id": "IN"}], "/mailFolders/IN/messages": {"value": []}}))
    list(source(microsoft, account, graph.OutlookSource, saved).refs(SINCE))
    assert [form["refresh_token"] for form in microsoft.forms] == ["refresh-0", "refresh-1"]
    assert saved == [("refresh_token", "refresh-1"), ("refresh_token", "refresh-2")]
    assert account.secrets["refresh_token"] == "refresh-2"


def refusal(error, number, status=400):
    text = f"AADSTS{number}: Trace ID: 0000 user someone@example.com"
    return httpx.Response(status, json={"error": error, "error_description": text, "error_codes": [number]})


@pytest.mark.parametrize(
    "account, kind, answer, text",
    [
        (personal(), graph.OutlookSource, refusal("invalid_grant", 700082), "sign in again"),
        (online(), graph.ExchangeOnlineSource, refusal("invalid_client", 7000222, 401), "expired"),
        (online(), graph.ExchangeOnlineSource, refusal("invalid_client", 7000215, 401), "not its ID"),
        (online(), graph.ExchangeOnlineSource, httpx.Response(400, content=b"<html>"), "Check the tenant"),
    ],
)
def test_refused_sign_in(account, kind, answer, text):
    microsoft = Microsoft()
    microsoft.token_answers = [answer]
    with pytest.raises(AuthFailed, match=text) as caught:
        source(microsoft, account, kind).folders()
    assert "example.com" not in str(caught.value) and "Trace" not in str(caught.value)
    assert not microsoft.paths()


def test_missing_secrets_are_auth_failed_without_a_request():
    for account, kind in ((personal(), graph.OutlookSource), (online(), graph.ExchangeOnlineSource)):
        account.secrets.clear()
        microsoft = Microsoft()
        with pytest.raises(AuthFailed):
            source(microsoft, account, kind).folders()
        assert not microsoft.seen


def test_denied_access_names_permission_and_scope():
    denied = httpx.Response(403, json={"error": {"code": "ErrorAccessDenied", "message": "private words"}})
    with pytest.raises(SourceError, match="Application Mail.Read.*scope") as caught:
        list(source(Microsoft(routes(MAILBOX, {"/mailFolders/inbox": denied}))).refs(SINCE))
    assert not isinstance(caught.value, AuthFailed) and "private" not in str(caught.value)


def test_unknown_mailbox():
    unknown = httpx.Response(404, json={"error": {"code": "ErrorInvalidUser", "message": "The requested user 'x' is invalid."}})
    with pytest.raises(SourceError, match="no mailbox"):
        source(Microsoft(routes(MAILBOX, {"/mailFolders/junkemail": unknown}))).folders()


def test_short_wait_is_slept_through_once(naps):
    busy = httpx.Response(429, headers={"Retry-After": "3"})
    many = routes(MAILBOX, {"/mailFolders/inbox": [busy, {"id": "IN"}], "/mailFolders/IN/messages": {"value": []}})
    assert list(source(Microsoft(many)).refs(SINCE)) == [] and naps == [3]
    with pytest.raises(Unavailable) as caught:
        list(source(Microsoft(routes(MAILBOX, {"/mailFolders/inbox": busy}))).refs(SINCE))
    assert caught.value.retry_after == 3 and naps == [3, 3]


@pytest.mark.parametrize("header, wait", [("300", 300), (None, None), ("nan", None), ("soon", None), ("Mon, 01 Jan 2001 00:00:00 GMT", 0)])
def test_long_or_unknown_wait_is_the_fetchers(header, wait, naps):
    busy = httpx.Response(503, headers={"Retry-After": header} if header else {})
    with pytest.raises(Unavailable) as caught:
        list(source(Microsoft(routes(MAILBOX, {"/mailFolders/inbox": busy}))).refs(SINCE))
    assert caught.value.retry_after == wait
    assert naps == ([0] if wait == 0 else [])


def test_network_error_shows_no_address():
    def broken(request):
        raise httpx.ConnectError(f"no route to {request.url}")

    with pytest.raises(Unavailable) as caught:
        source(broken).folders()
    assert "https" not in str(caught.value) and caught.value.retry_after is None


@pytest.mark.parametrize(
    "settings",
    [
        {"tenant": "../common"}, {"tenant": "example.com/x"}, {"tenant": "example.com?a=b"}, {"tenant": ""}, {"tenant": "common"},
        {"client_id": "x"}, {"client_id": APP + "&a=b"},
        {"mailbox": "me"}, {"mailbox": "a/../b@example.com/messages"}, {"mailbox": "a@example.com\nx"},
    ],
)  # fmt: skip
def test_settings_that_would_change_the_address_are_refused(settings):
    microsoft = Microsoft()
    with pytest.raises(SourceError):
        source(microsoft, online(**settings)).folders()
    assert not microsoft.seen or "mailbox" in settings
    assert not microsoft.paths()


def test_special_characters_in_the_mailbox_stay_one_segment():
    microsoft = Microsoft()
    with pytest.raises(SourceError):
        list(source(microsoft, online(mailbox="a/b?c#d@example.com")).refs(SINCE))
    assert microsoft.seen[-1].url.raw_path.startswith(b"/v1.0/users/a%2Fb%3Fc%23d%40example.com/mailFolders/inbox")


# ---- OneDrive ---------------------------------------------------------------------


def drive_file(identifier, name, **more):
    dates = {"createdDateTime": "2026-12-05T00:00:00Z", "lastModifiedDateTime": "2020-01-01T00:00:00Z"}
    return {"id": identifier, "name": name, "size": 4, "cTag": "c1", "file": {"mimeType": "application/pdf"}, **dates, **more}


def drive(given, account=None):
    microsoft = Microsoft(routes("/me/drive", given))
    return microsoft, source(microsoft, account or personal("onedrive"), graph.OneDriveSource)


def test_drive_folders_are_bounded_and_survive_a_locked_one(monkeypatch):
    def sub(name):
        return {"id": name, "name": name, "folder": {"childCount": 1}}

    given = {
        "/root/children": {"value": [sub("Scans"), sub("Vault"), drive_file("f", "a.pdf")]},
        "/root:/Scans:/children": {"value": [sub("2026")]},
        "/root:/Scans/2026:/children": {"value": [sub("12")]},
        "/root:/Vault:/children": httpx.Response(403, json={"error": {"code": "accessDenied"}}),
    }
    microsoft, onedrive = drive(given)
    assert onedrive.folders() == ["/", "/Scans", "/Scans/2026", "/Scans/2026/12", "/Vault"]
    assert not [path for path in microsoft.paths() if "12:" in path]
    monkeypatch.setattr(graph, "MAX_DRIVE_FOLDERS", 2)
    assert drive(given)[1].folders() == ["/", "/Scans"]


def test_drive_refs_are_undated_pdfs_of_the_folder_itself():
    entries = [
        drive_file("f1", "a.PDF"),
        drive_file("f2", "a.txt", file={"mimeType": "text/plain"}),
        drive_file("f3", "bad.pdf", malware={"description": "x"}),
        drive_file("f4", "uploading.pdf", size=0),
        {"id": "d", "name": "Folder.pdf", "folder": {"childCount": 1}},
    ]
    microsoft, onedrive = drive({"/root/children": {"value": entries}})
    refs = list(onedrive.refs(SINCE))
    assert [(ref.key, ref.folder, ref.date) for ref in refs] == [("f1:c1", "/", None)]
    assert microsoft.paths() == ["/v1.0/me/drive/root/children"], "an empty choice doesn't mean the whole drive"
    assert onedrive.load(refs[0]).date == datetime(2026, 12, 5, tzinfo=UTC)
    assert microsoft.forms[0]["scope"] == "https://graph.microsoft.com/Files.Read offline_access"


def test_drive_folder_names_are_encoded_and_checked():
    account = personal("onedrive", tenant="example.com")
    account.folders = ["Scans/50% #1", "/Scans/50% #1/"]
    microsoft, onedrive = drive({"/root:/Scans/50% #1:/children": {"value": []}}, account)
    assert list(onedrive.refs(SINCE)) == []
    assert microsoft.seen[0].url.path == "/example.com/oauth2/v2.0/token"
    assert microsoft.seen[1].url.raw_path.startswith(b"/v1.0/me/drive/root:/Scans/50%25%20%231:/children?") and len(microsoft.paths()) == 1
    account.folders = ["/../../users/x"]
    with pytest.raises(SourceError):
        list(onedrive.refs(SINCE))
    account.folders = ["/Gone"]
    with pytest.raises(SourceError, match="/Gone"):
        list(onedrive.refs(SINCE))


def download(answer, elsewhere=None):
    microsoft, onedrive = drive({"/root/children": {"value": [drive_file("f1", "a.pdf")]}, "/items/f1/content": answer})
    microsoft.routes["files.example.com/get"] = elsewhere
    read = onedrive.load(next(onedrive.refs(SINCE))).attachments[0].read
    return microsoft, read


def test_download_link_on_another_host_gets_no_token():
    link = httpx.Response(302, headers={"Location": "https://files.example.com/get?tempauth=x"})
    microsoft, read = download(link, httpx.Response(200, content=b"%PDF"))
    assert read() == b"%PDF"
    assert microsoft.seen[-1].url.host == "files.example.com" and "authorization" not in microsoft.seen[-1].headers


def test_download_straight_from_graph():
    """As from April 2027 on, without the redirect."""
    assert download(httpx.Response(200, content=b"%PDF"))[1]() == b"%PDF"


@pytest.mark.parametrize("location", ["http://files.example.com/get", "https://u:p@files.example.com/get", "file:///etc/passwd", "https://[bad"])
def test_unsafe_download_link_is_refused(location):
    microsoft, read = download(httpx.Response(302, headers={"Location": location}))
    with pytest.raises(ItemError):
        read()
    assert not microsoft.paths("files.example.com")


def test_download_errors():
    link = httpx.Response(302, headers={"Location": "https://files.example.com/get?tempauth=x"})
    with pytest.raises(Unavailable) as caught:
        download(link, httpx.Response(401))[1]()
    assert "tempauth" not in str(caught.value)
    with pytest.raises(ItemError):
        download(link, httpx.Response(410))[1]()
    with pytest.raises(ItemError):
        download(httpx.Response(302, headers={"Location": f"{V1}/me/drive/items/f1/content"}))[1]()


# ---- device login --------------------------------------------------------------------

DEVICE = {"user_code": "ABCD1234", "device_code": "dev", "verification_uri": "https://login.example.com/device", "expires_in": 900, "interval": 5}


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(graph_auth.time, "monotonic", lambda: now[0])
    return now


def test_device_login_waits_slows_down_and_returns_the_secret(clock):
    microsoft, account = Microsoft(), personal()
    transport = httpx.MockTransport(microsoft)
    pending, slow = (httpx.Response(400, json={"error": error}) for error in ("authorization_pending", "slow_down"))
    granted = httpx.Response(200, json={"access_token": "a", "refresh_token": "new", "expires_in": 1})
    microsoft.token_answers = [httpx.Response(200, json=DEVICE), pending, slow, granted]
    login = graph_auth.start_login(account, transport=transport)
    assert (login.user_code, login.interval, login.expires_at.tzinfo) == ("ABCD1234", 5, UTC)
    assert microsoft.seen[0].url.path == "/consumers/oauth2/v2.0/devicecode"

    def poll(seconds):
        clock[0] += seconds
        return graph_auth.poll_login(account, "dev", transport=transport), len(microsoft.seen)

    assert poll(1) == (None, 1), "too early, Microsoft isn't asked"
    assert poll(5) == (None, 2)
    assert poll(5) == (None, 3)
    assert poll(9) == (None, 3), "slow_down adds 5 seconds"
    assert poll(1) == ({"refresh_token": "new"}, 4)
    assert "dev" not in graph_auth._polls


@pytest.mark.parametrize(
    "answer, text",
    [
        (httpx.Response(400, json={"error": "authorization_declined"}), "declined"),
        (httpx.Response(400, json={"error": "expired_token"}), "expired"),
        (refusal("invalid_client", 7000218, 401), "public client flows"),
        (httpx.Response(200, json={"access_token": "a"}), "no lasting access"),
    ],
)
def test_device_login_ends(answer, text):
    microsoft = Microsoft()
    microsoft.token_answers = [answer]
    with pytest.raises(AuthFailed, match=text):
        graph_auth.poll_login(personal(), "unknown-after-restart", transport=httpx.MockTransport(microsoft))


def test_device_login_refuses_a_strange_link():
    microsoft = Microsoft()
    microsoft.token_answers = [httpx.Response(200, json=DEVICE | {"verification_uri": "javascript:alert(1)"})]
    with pytest.raises(SourceError):
        graph_auth.start_login(personal("onedrive"), transport=httpx.MockTransport(microsoft))


def test_fields_mark_addresses_and_secrets():
    assert {field.name for field in graph.ONLINE_FIELDS if field.address} == {"tenant", "client_id", "mailbox"}
    assert [field.name for field in graph.ONLINE_FIELDS if field.secret] == ["client_secret"]
    assert all(field.address for field in graph.OUTLOOK_FIELDS + graph.ONEDRIVE_FIELDS)
    assert "s3cret" not in repr(online()) and json.dumps(online().settings)


@pytest.mark.parametrize("status", [500, 502, 503])
def test_an_outage_of_the_sign_in_service_does_not_pause_the_account(status):
    source = graph.OutlookSource(personal(), lambda *_: None, transport=httpx.MockTransport(lambda _: httpx.Response(status)))
    with pytest.raises(Unavailable):  # AuthFailed would pause it
        source.folders()
