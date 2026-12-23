"""The page "Sources": who may do what, what it never shows, and the sign-in with a code."""

from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from scanbutler import accounts as accounts_module
from scanbutler import api, web
from scanbutler.accounts import Accounts
from scanbutler.config import Settings
from scanbutler.ingress import graph_auth, sources
from scanbutler.ingress.fetcher import Fetcher
from scanbutler.ingress.model import AuthFailed, Unavailable

from .fake_ingress import Mailbox, ago, pdf

PASSWORD = "correct horse battery"
SECRET = "mailbox-secret-1"
APP = "11111111-2222-3333-4444-555555555555"
OTHER_APP = "99999999-2222-3333-4444-555555555555"


@pytest.fixture
def box(monkeypatch) -> Mailbox:
    box = Mailbox()
    monkeypatch.setitem(sources.REGISTRY, "imap", box.kind())
    return box


@pytest.fixture
def fetcher(tmp_path, monkeypatch, box) -> Fetcher:
    monkeypatch.setattr(accounts_module, "_N", 2**8)
    for name, value in {"WORK_DIR": tmp_path / "work", "DATA_DIR": tmp_path / "data", "MISTRAL_API_KEY": "test", "SCANNER_ENABLED": "true"}.items():
        monkeypatch.setenv(name, str(value))
    fetcher = Fetcher.create(Settings.from_env(), threading.Event())
    monkeypatch.setattr(fetcher, "wake", lambda: woken.append(True))
    woken: list[bool] = []
    fetcher.woken = woken
    return fetcher


@pytest.fixture
def app(fetcher):
    accounts = Accounts(fetcher.settings.work_dir / "web")
    accounts.add_user("anna", PASSWORD)
    accounts.add_user("ben", PASSWORD)
    return api.create_app(fetcher.settings, web=web.WebUI(fetcher.settings, accounts, web.StatusSource(), ingress=fetcher))


def browser(app, name="anna") -> TestClient:
    client = TestClient(app, headers={"X-Scanbutler": "1"}, raise_server_exceptions=False)
    assert client.post("/api/session", json={"username": name, "password": PASSWORD}).status_code == 200
    return client


@pytest.fixture
def client(app) -> TestClient:
    return browser(app)


def account(**values) -> dict:
    return {
        "name": "Bills", "kind": "imap", "settings": {"server": "mail.example.com", "user": "me@example.com"},
        "secrets": {"password": SECRET}, "default_target": "scanner", **values,
    }


def create(client, **values) -> dict:
    answer = client.post("/api/sources", json={"password": PASSWORD, "account": account(**values)})
    assert answer.status_code == 201, answer.text
    return answer.json()["account"]


# ---- who may -----------------------------------------------------------------

ROUTES = [
    ("GET", ""), ("GET", "/status"), ("POST", ""), ("PUT", "/x"), ("DELETE", "/x"), ("POST", "/x/fetch"), ("POST", "/x/resume"),
    ("POST", "/test"), ("POST", "/preview"), ("POST", "/x/login"), ("GET", "/x/login"),
]


def test_only_the_admin_with_the_header(app, client, fetcher):
    ui = web.WebUI(fetcher.settings, Accounts(fetcher.settings.work_dir / "web"), web.StatusSource(), ingress=fetcher)
    declared = {(m, r.path.replace("{account_id}", "x")) for r in ui.router().routes if r.path.startswith("/api/sources") for m in r.methods}
    assert declared == {(method, f"/api/sources{path}") for method, path in ROUTES}
    ben, stranger = browser(app, "ben"), TestClient(app, headers={"X-Scanbutler": "1"})
    bare = browser(app)
    bare.headers.pop("X-Scanbutler")
    body = {"password": PASSWORD, "account": account()}
    for method, path in ROUTES:
        assert stranger.request(method, f"/api/sources{path}", json=body).status_code == 401
        assert ben.request(method, f"/api/sources{path}", json=body).status_code == 403
        if method != "GET":
            assert bare.request(method, f"/api/sources{path}", json=body).status_code == 403
    assert client.get("/api/sources").json()["accounts"] == []
    assert ben.get("/sources", follow_redirects=False).status_code == 303
    assert "/sources" not in ben.get("/").text and "/sources" in client.get("/").text


def test_page_keeps_to_the_csp(client):
    page = client.get("/sources")
    assert page.status_code == 200 and "/static/sources.js" in page.text
    assert "style=" not in page.text and "<script>" not in page.text
    script = client.get("/static/sources.js").text
    assert "innerHTML" not in script and "confirm(" not in script and "alert(" not in script


def test_without_the_watcher(app, fetcher):
    ui = web.WebUI(fetcher.settings, Accounts(fetcher.settings.work_dir / "web"), web.StatusSource())
    client = browser(api.create_app(fetcher.settings, web=ui))
    assert client.get("/api/sources").json() == {"available": False}
    assert client.get("/api/status/details").json()["sources"] == []


# ---- accounts ----------------------------------------------------------------


def test_create_change_delete(client, fetcher):
    before = datetime.now(timezone.utc) - timedelta(seconds=2)
    made = create(client)
    assert made["secrets"] == {"password": True, "extra": False} and fetcher.woken
    assert datetime.fromisoformat(made["since"]) >= before
    page = client.get("/api/sources")
    assert SECRET not in page.text
    data = page.json()
    assert data["accounts"] == [made] and data["status"][0]["state"] == "waiting" and data["error"] == ""
    assert {"id": "scanner", "label": "Scan", "active": True} in data["targets"] and data["default_exclude"] and data["time_zone"]
    assert {k["kind"] for k in data["kinds"] if k["sign_in"]} == {"outlook", "onedrive"}

    path = f"/api/sources/{made['id']}"
    changed = client.put(path, json={"password": PASSWORD, "account": {"name": "Post", "secrets": {}}}).json()["account"]
    assert changed["name"] == "Post" and changed["since"] == made["since"]
    assert fetcher.store.get(made["id"]).secrets["password"] == SECRET
    # The address in the path counts, not an id in the body.
    assert client.put("/api/sources/0123", json={"password": PASSWORD, "account": {"id": made["id"], "name": "x"}}).status_code == 404

    assert client.request("DELETE", path, json={"password": PASSWORD}).status_code == 204
    assert client.request("DELETE", path, json={"password": PASSWORD}).status_code == 404
    assert client.get("/api/sources/status").json() == {"status": [], "error": ""}


def test_changes_need_the_password(client, fetcher):
    made = create(client)
    path = f"/api/sources/{made['id']}"
    for given, said in (("wrong", "current password is wrong"), ("", "enter your current password")):
        for method, where, body in (
            ("POST", "/api/sources", {"account": account(name="Other")}), ("PUT", path, {"account": {"name": "Other"}}),
            ("DELETE", path, {}), ("POST", "/api/sources/preview", {"account": {"id": made["id"]}}),
        ):
            answer = client.request(method, where, json={"password": given, **body})
            assert answer.status_code == 400 and said in answer.json()["detail"], where
    assert [a.name for a in fetcher.store.accounts()] == ["Bills"]


def test_refusals_say_why_and_repeat_no_secret(client, fetcher):
    answer = client.post("/api/sources", json={"password": PASSWORD, "account": account(settings={"server": ""})})
    assert answer.status_code == 400 and answer.json()["detail"] == "Server is missing"
    # A malformed request isn't sent back, as FastAPI would.
    answer = client.post("/api/sources", json={"account": account()})
    assert answer.status_code == 422 and SECRET not in answer.text
    made = create(client)
    fetcher.store.path.write_text("{broken " + SECRET)
    answer = client.put(f"/api/sources/{made['id']}", json={"password": PASSWORD, "account": {"name": "x"}})
    assert answer.status_code == 503 and "can't be read" in answer.json()["detail"] and SECRET not in answer.text
    assert "can't be read" in client.get("/api/sources/status").json()["error"]
    assert fetcher.store.path.read_text().startswith("{broken")


# ---- test and preview --------------------------------------------------------


def test_stored_secrets_go_to_the_stored_address_only(client, box, monkeypatch):
    connected = []
    kind = box.kind()
    fields, source = kind.load()

    def spy(account, save_secret):
        connected.append((account.settings["server"], account.secrets["password"]))
        return source(account, save_secret)

    monkeypatch.setitem(sources.REGISTRY, "imap", sources.Kind("Fake", lambda: (fields, spy)))
    made = create(client)
    stored = {"id": made["id"], "kind": "imap", "settings": made["settings"], "secrets": {}}
    assert client.post("/api/sources/test", json={"account": stored}).json() == {"folders": ["INBOX", "Bills"]}
    assert connected == [("mail.example.com", SECRET)]
    moved = {**stored, "settings": {**made["settings"], "server": "evil.example.com"}}
    for route in ("test", "preview"):
        answer = client.post(f"/api/sources/{route}", json={"account": moved, "password": PASSWORD})
        assert answer.status_code == 400 and "Enter Password again" in answer.json()["detail"]
    assert len(connected) == 1
    client.post("/api/sources/test", json={"account": {**moved, "secrets": {"password": "new"}}})
    assert connected[1] == ("evil.example.com", "new")


def test_test_ignores_unfinished_rules(client):
    raw = account(rules=[{"target": "paperless"}], default_target="paperless", name="")
    assert client.post("/api/sources/test", json={"account": raw}).status_code == 200
    assert client.post("/api/sources/preview", json={"account": raw}).status_code == 400


@pytest.mark.parametrize(
    ("error", "status", "said"),
    [(AuthFailed("The server refused the login."), 400, "The server refused the login"), (Unavailable("Can't be reached"), 502, "Can't be reached"),
     (RuntimeError("quotes " + SECRET), 400, "Unexpected error (RuntimeError); see the log")],
)
def test_errors_of_the_server(client, box, error, status, said):
    box.fail = error
    for route in ("test", "preview"):
        answer = client.post(f"/api/sources/{route}", json={"account": account()})
        assert (answer.status_code, answer.json()["detail"]) == (status, said)


def test_preview(client, box, fetcher):
    box.add("1", ("Invoice.pdf", pdf("1")), ("AGB.pdf", pdf("2")), date=ago(days=2), subject="<b>Invoice</b>")
    answer = client.post("/api/sources/preview", json={"account": account()})
    rows = {row["file"]: row for row in answer.json()["rows"]}
    assert rows["Invoice.pdf"]["target"] == "scanner" and rows["Invoice.pdf"]["before_start"] and rows["AGB.pdf"]["target"] == "skip"
    assert box.read == [] and not fetcher.settings.profile("scanner").inbox.exists()
    made = create(client)
    assert client.post("/api/sources/preview", json={"account": {"id": made["id"]}, "password": PASSWORD}).json()["rows"]


def test_only_two_checks_at_once(client, app, monkeypatch, fetcher):
    entered, go = threading.Semaphore(0), threading.Event()

    def slow(raw):
        entered.release()
        go.wait(10)
        return []

    monkeypatch.setattr(fetcher, "test", slow)
    answers = []
    threads = [threading.Thread(target=lambda: answers.append(client.post("/api/sources/test", json={"account": account()}).status_code)) for _ in range(2)]
    for thread in threads:
        thread.start()
    assert entered.acquire(timeout=5) and entered.acquire(timeout=5)
    refused = client.post("/api/sources/preview", json={"account": account()})
    assert refused.status_code == 429 and "still running" in refused.json()["detail"]
    go.set()
    for thread in threads:
        thread.join()
    assert answers == [200, 200] and client.post("/api/sources/test", json={"account": account()}).status_code == 200


# ---- fetching and the status page --------------------------------------------


def test_fetch_pause_resume(app, client, fetcher, box):
    made = create(client)
    path = f"/api/sources/{made['id']}"
    assert client.post(f"{path}/fetch").status_code == 200 and fetcher._due[made["id"]] == 0
    fetcher.state.stopped(made["id"], "The server refused the login", fetcher.store.revision(made["id"]))
    refused = client.post(f"{path}/fetch")
    assert refused.status_code == 400 and "paused" in refused.json()["detail"]
    [row] = client.get("/api/status/details").json()["sources"]
    assert row == {"name": "Bills", "state": "paused", "last_fetch": row["last_fetch"], "error": "The server refused the login"}
    assert "sources" not in browser(app, "ben").get("/api/status/details").json()
    assert "Bills" not in client.get("/api/status").text
    assert client.post(f"{path}/resume").json()["status"][0]["state"] == "waiting"
    assert client.post("/api/sources/0123/resume").status_code == client.post("/api/sources/0123/fetch").status_code == 404


def test_unreadable_record(client, fetcher, monkeypatch):
    create(client)

    def broken(*_):
        raise sqlite3.OperationalError("disk I/O error in /secret/path")

    monkeypatch.setattr(fetcher.state, "status", broken)
    answer = client.get("/api/sources/status")
    assert answer.status_code == 503 and "/secret" not in answer.text
    assert client.get("/api/status/details").json()["sources"] is None


# ---- sign-in with a code -----------------------------------------------------


class Microsoft:
    def __init__(self) -> None:
        self.answer: dict = {"error": "authorization_pending"}
        self.started = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/devicecode"):
            self.started += 1
            return httpx.Response(200, json={
                "user_code": f"CODE-{self.started}", "device_code": f"device-secret-{self.started}",
                "verification_uri": "https://microsoft.example.com/link", "expires_in": 900, "interval": 1,
            })
        return httpx.Response(400 if "error" in self.answer else 200, json=self.answer)


@pytest.fixture
def microsoft(monkeypatch) -> Microsoft:
    microsoft = Microsoft()
    new_client = graph_auth.new_client
    monkeypatch.setattr(graph_auth, "new_client", lambda transport=None: new_client(httpx.MockTransport(microsoft)))
    graph_auth._polls.clear()
    return microsoft


def ask_again() -> None:
    """As if the interval between two polls were over."""
    for poll in graph_auth._polls.values():
        poll.next = 0


def outlook(client) -> str:
    made = create(client, name="Private", kind="outlook", settings={"client_id": APP}, secrets={}, enabled=False)
    return f"/api/sources/{made['id']}"


def test_sign_in(client, fetcher, microsoft, monkeypatch):
    path = outlook(client)
    account_id = path.rsplit("/", 1)[1]
    resumed = []
    monkeypatch.setattr(fetcher, "resume", resumed.append)
    assert client.get(f"{path}/login").json() == {"state": "none"}
    assert client.post(f"{path}/login", json={"password": "wrong"}).status_code == 400 and microsoft.started == 0
    begun = client.post(f"{path}/login", json={"password": PASSWORD})
    assert begun.json()["user_code"] == "CODE-1" and begun.json()["link"] == "https://microsoft.example.com/link"
    ask_again()
    waiting = client.get(f"{path}/login")
    assert waiting.json()["state"] == "waiting" and "device-secret" not in begun.text + waiting.text
    # A fetch renewed the old token meanwhile: the sign-in still counts.
    fetcher.store.set_secret(account_id, "refresh_token", "renewed")
    microsoft.answer = {"access_token": "a", "refresh_token": "refresh-secret"}
    ask_again()
    done = client.get(f"{path}/login")
    assert done.json() == {"state": "signed_in"} and resumed == [account_id]
    assert fetcher.store.get(account_id).secrets == {"refresh_token": "refresh-secret"}
    assert client.get(f"{path}/login").json() == {"state": "none"}
    overview = client.get("/api/sources")
    assert overview.json()["accounts"][0]["secrets"] == {"refresh_token": True} and "refresh-secret" not in overview.text


def test_sign_in_belongs_to_one_address(client, fetcher, microsoft):
    path = outlook(client)
    client.post(f"{path}/login", json={"password": PASSWORD})
    client.put(path, json={"password": PASSWORD, "account": {"settings": {"client_id": OTHER_APP}}})
    microsoft.answer = {"access_token": "a", "refresh_token": "refresh-secret"}
    ask_again()
    answer = client.get(f"{path}/login").json()
    assert answer["state"] == "failed" and "changed meanwhile" in answer["message"]
    assert fetcher.store.accounts()[0].secrets == {}


def test_new_sign_in_replaces_the_old_and_failures_end_it(client, microsoft):
    path = outlook(client)
    client.post(f"{path}/login", json={"password": PASSWORD})
    client.post(f"{path}/login", json={"password": PASSWORD})
    assert client.get(f"{path}/login").json()["user_code"] == "CODE-2"
    microsoft.answer = {"error": "authorization_declined"}
    ask_again()
    assert client.get(f"{path}/login").json() == {"state": "failed", "message": "The sign-in was declined. Please start again"}
    assert client.get(f"{path}/login").json() == {"state": "none"}


def test_expired_sign_in(client, microsoft, monkeypatch):
    path = outlook(client)
    monkeypatch.setattr(graph_auth, "_number", lambda value, default, low, high: 0)
    client.post(f"{path}/login", json={"password": PASSWORD})
    answer = client.get(f"{path}/login").json()
    assert answer["state"] == "failed" and "expired" in answer["message"]


def test_sign_in_is_for_its_kinds_and_ends_with_the_account(client, microsoft):
    made = create(client)
    assert client.post(f"/api/sources/{made['id']}/login", json={"password": PASSWORD}).status_code == 400
    path = outlook(client)
    client.post(f"{path}/login", json={"password": PASSWORD})
    client.request("DELETE", path, json={"password": PASSWORD})
    assert client.get(f"{path}/login").status_code == 404
