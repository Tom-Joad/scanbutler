"""The web interface: users, passwords, sessions, the lockout, the CSRF header,
the pages behind the login and the public counts."""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from scanbutler import accounts as accounts_module
from scanbutler import api, logging_setup, web
from scanbutler.__main__ import main
from scanbutler.accounts import AccountError, Accounts, LoginThrottle
from scanbutler.config import ConfigError, Settings
from scanbutler.notify import QueueReporter
from scanbutler.pause import PauseGate, PauseGates

PASSWORD = "correct horse battery"
HEADER = {"X-Scanbutler": "1"}


@pytest.fixture(autouse=True)
def fast_hashes(monkeypatch):
    """scrypt at 128 MiB takes a while; the tests use a cheaper cost (test_real_cost checks the real one)."""
    monkeypatch.setattr(accounts_module, "_N", 2**8)
    b64 = accounts_module._b64
    monkeypatch.setattr(accounts_module, "_DUMMY_HASH", f"scrypt${2**8}$8$1${b64(bytes(16))}${b64(bytes(32))}")


@pytest.fixture
def web_settings(tmp_path, monkeypatch) -> Settings:
    monkeypatch.setenv("MISTRAL_API_KEY", "test")
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("WORK_DIR", str(tmp_path / "work"))
    monkeypatch.delenv("WEB_UI_ENABLED", raising=False)
    return Settings.from_env()


def make_client(settings: Settings, reporter=None, **headers) -> tuple[TestClient, Accounts]:
    accounts = Accounts(settings.work_dir / "web")
    ui = web.WebUI(settings, accounts, web.StatusSource(reporter))
    return TestClient(api.create_app(settings, web=ui), headers={**HEADER, **headers}), accounts


@pytest.fixture
def client(web_settings):
    client, accounts = make_client(web_settings)
    accounts.add_user("anna", PASSWORD)
    return client


def log_in(client: TestClient, name: str = "anna", password: str = PASSWORD):
    return client.post("/api/session", json={"username": name, "password": password})


# ---- settings ------------------------------------------------------------


def test_web_settings(monkeypatch, web_settings):
    assert web_settings.web_ui_enabled and web_settings.http_enabled
    assert (web_settings.web_session_days, web_settings.web_trusted_proxies, web_settings.web_public_url) == (90, "*", "")
    for given, origin, host in (
        ("https://scan.example.com/", "https://scan.example.com", "scan.example.com"),
        # As the browser writes the origin it compares with.
        ("https://Scan.Example.com:443", "https://scan.example.com", "scan.example.com"),
        ("https://scan.example.com:8443", "https://scan.example.com:8443", "scan.example.com"),
        ("http://localhost:8484", "http://localhost:8484", "localhost"),
    ):
        monkeypatch.setenv("WEB_PUBLIC_URL", given)
        settings = Settings.from_env()
        assert (settings.web_public_url, settings.passkey_rp_id) == (origin, host)
    for bad in ("http://scan.example.com", "https://192.168.1.2", "https://scan.example.com/sub", "scan.example.com", "https://x:99999"):
        monkeypatch.setenv("WEB_PUBLIC_URL", bad)
        with pytest.raises(ConfigError, match="WEB_PUBLIC_URL"):
            Settings.from_env()
    monkeypatch.delenv("WEB_PUBLIC_URL")
    monkeypatch.setenv("WEB_SESSION_DAYS", "0")
    with pytest.raises(ConfigError, match="WEB_SESSION_DAYS"):
        Settings.from_env()
    monkeypatch.setenv("WEB_SESSION_DAYS", "7")
    monkeypatch.setenv("WEB_UI_ENABLED", "false")
    settings = Settings.from_env()
    assert settings.web_session_days == 7 and not settings.http_enabled


# ---- passwords and users -------------------------------------------------


def test_real_cost(monkeypatch):
    monkeypatch.undo()  # the real parameters: n=2**17, 128 MiB
    stored = accounts_module.hash_password(PASSWORD)
    scheme, n, r, p, salt, digest = stored.split("$")
    assert (scheme, n, r, p) == ("scrypt", str(2**17), "8", "1")
    assert len(accounts_module.base64.b64decode(salt)) == 16
    assert accounts_module.verify_password(PASSWORD, stored)
    assert not accounts_module.verify_password("wrong password", stored)


def test_users_file(tmp_path):
    store = Accounts(tmp_path / "web")
    first = store.add_user("anna", PASSWORD)
    second = store.add_user("ben", PASSWORD + "2")
    assert first.admin and not second.admin and first.id != second.id
    path = tmp_path / "web" / "users.json"
    assert (path.stat().st_mode & 0o777) == 0o600
    assert PASSWORD not in path.read_text()
    with pytest.raises(AccountError, match="exists"):
        store.add_user("anna", PASSWORD)
    with pytest.raises(AccountError, match="10 characters"):
        store.add_user("carl", "short")
    with pytest.raises(AccountError, match="user names"):
        store.add_user("../evil", PASSWORD)
    assert store.authenticate("anna", PASSWORD)[0] == first
    assert store.authenticate("anna", "wrong password") == (None, False)
    assert store.authenticate("nobody", PASSWORD) == (None, False)
    # Another process (docker exec) changes the file: the store sees it.
    Accounts(tmp_path / "web").remove_user("ben")
    assert [u.name for u in store.users()] == ["anna"]


def test_removing_the_admin_makes_the_oldest_user_admin(tmp_path):
    store = Accounts(tmp_path / "web")
    store.add_user("anna", PASSWORD)
    store.add_user("ben", PASSWORD + "2")
    store.add_user("carl", PASSWORD + "3")
    store.remove_user("anna")
    assert {u.name: u.admin for u in store.users()} == {"ben": True, "carl": False}
    store.remove_user("carl")
    assert [u.admin for u in store.users()] == [True]


def test_weaker_hash_is_replaced_once_and_only_if_unchanged(tmp_path, monkeypatch):
    store = Accounts(tmp_path / "web")
    monkeypatch.setattr(accounts_module, "_N", 2**6)
    store.add_user("anna", PASSWORD)
    monkeypatch.setattr(accounts_module, "_N", 2**8)
    user, allowed = store.authenticate("anna", PASSWORD)
    assert user and allowed
    stored = json.loads((tmp_path / "web" / "users.json").read_text())["users"][0]["password_hash"]
    assert stored.startswith(f"scrypt${2**8}$")
    # A wrong password against a weaker hash costs a dummy hash too.
    monkeypatch.setattr(accounts_module, "_N", 2**10)
    calls = []
    real = accounts_module.verify_password
    monkeypatch.setattr(accounts_module, "verify_password", lambda pw, h: calls.append(h) or real(pw, h))
    assert store.authenticate("anna", "wrong password") == (None, False)
    assert calls[-1] == accounts_module._DUMMY_HASH


def test_rehash_is_dropped_when_the_password_changed_meanwhile(tmp_path, monkeypatch):
    store = Accounts(tmp_path / "web")
    monkeypatch.setattr(accounts_module, "_N", 2**6)
    user = store.add_user("anna", PASSWORD)
    monkeypatch.setattr(accounts_module, "_N", 2**8)
    real = accounts_module.hash_password

    def change_meanwhile(password):
        monkeypatch.setattr(accounts_module, "hash_password", real)
        new = real(password)
        Accounts(tmp_path / "web").set_password(user.id, "another password")
        return new

    monkeypatch.setattr(accounts_module, "hash_password", change_meanwhile)
    assert store.authenticate("anna", PASSWORD) == (None, False)
    assert store.authenticate("anna", "another password")[0] is not None


def test_only_four_password_checks_wait(tmp_path, monkeypatch):
    store = Accounts(tmp_path / "web")
    store.add_user("anna", PASSWORD)
    release = threading.Event()
    real = accounts_module.hashlib.scrypt

    def slow(*args, **kwargs):
        release.wait(5)
        return real(*args, **kwargs)

    monkeypatch.setattr(accounts_module.hashlib, "scrypt", slow)
    threads = [threading.Thread(target=store.authenticate, args=("anna", PASSWORD)) for _ in range(4)]
    for thread in threads:
        thread.start()
    time.sleep(0.2)
    with pytest.raises(accounts_module.Busy):
        store.authenticate("anna", PASSWORD)
    release.set()
    for thread in threads:
        thread.join()


def test_a_change_starts_from_the_file_not_from_a_stale_cache(tmp_path):
    store = Accounts(tmp_path / "web")
    anna = store.add_user("anna", PASSWORD)
    token = store.start_session(anna.id, 90)
    cached = store._sessions.load()
    # Another writer ends the session; this store's cache still holds it, and
    # (as in a race with a reader) believes it is up to date.
    Accounts(tmp_path / "web").end_session(token)
    assert store._sessions._data is cached
    stat = store._sessions.path.stat()
    store._sessions._seen = (stat.st_mtime_ns, stat.st_size, stat.st_ino)
    store.start_session(anna.id, 90)
    assert store.session_user(token, 90) == (None, False)


def test_scrypt_out_of_memory_is_busy_not_a_wrong_password(client, monkeypatch):
    real = accounts_module.hashlib.scrypt

    def no_memory(*args, **kwargs):
        raise ValueError("memory limit exceeded")

    monkeypatch.setattr(accounts_module.hashlib, "scrypt", no_memory)
    for _ in range(7):
        answer = log_in(client)
        assert answer.status_code == 429 and answer.headers["Retry-After"] == "1"
    monkeypatch.setattr(accounts_module.hashlib, "scrypt", real)
    assert log_in(client).status_code == 200


def test_out_of_memory_for_the_dummy_hash_still_counts_as_a_wrong_password(client, monkeypatch):
    """A weaker stored hash fits into memory, the dummy hash after it doesn't:
    the password was checked, so guessing must run into the lockout."""
    monkeypatch.setattr(accounts_module, "_N", 2**9)
    monkeypatch.setattr(accounts_module, "_DUMMY_HASH", accounts_module._DUMMY_HASH.replace(f"${2**8}$", f"${2**9}$"))
    real = accounts_module.hashlib.scrypt

    def little_memory(*args, n, **kwargs):
        if n > 2**8:
            raise ValueError("memory limit exceeded")
        return real(*args, n=n, **kwargs)

    monkeypatch.setattr(accounts_module.hashlib, "scrypt", little_memory)
    for _ in range(5):
        assert log_in(client, password="wrong password").status_code == 401
    assert int(log_in(client).headers["Retry-After"]) > 1  # locked, not just busy


def full_disk(monkeypatch) -> list:
    """Writing the user and session files fails; returns the tries."""
    tries = []

    def full(*args):
        tries.append(1)
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(accounts_module, "write_private", full)
    return tries


def test_a_full_disk_logs_nobody_out(client, web_settings, monkeypatch):
    log_in(client)
    path = web_settings.work_dir / "web" / "sessions.json"
    data = json.loads(path.read_text())
    data["sessions"][0]["last_seen_at"] = "2020-01-01T00:00:00.000Z"
    path.write_text(json.dumps(data))
    tries = full_disk(monkeypatch)
    for _ in range(3):
        answer = client.get("/api/account")
        assert answer.status_code == 200 and "set-cookie" not in answer.headers
    assert len(tries) == 1  # not on every request
    data["sessions"][0]["expires_at"] = "2020-01-01T00:00:00.000Z"
    path.write_text(json.dumps(data))
    assert client.get("/api/account").status_code == 401


def test_a_full_disk_at_login_and_logout(client, monkeypatch):
    log_in(client)

    with monkeypatch.context() as m:
        full_disk(m)
        answer = client.delete("/api/session")
        assert answer.status_code == 204 and "Max-Age=0" in answer.headers["set-cookie"]
        for _ in range(6):
            assert log_in(client).status_code == 503
    assert log_in(client).status_code == 200  # none of them counted


def test_one_failed_read_of_the_users_is_not_remembered(tmp_path, monkeypatch):
    store = Accounts(tmp_path / "web")
    store.add_user("anna", PASSWORD)

    def broken(*args, **kwargs):
        raise OSError(5, "Input/output error")

    with monkeypatch.context() as m:
        m.setattr(accounts_module.Path, "read_text", broken)
        with pytest.raises(accounts_module.StoreUnreadable):
            store._users.load(fresh=True)
    assert [u.name for u in store.users()] == ["anna"]


def test_a_reset_meanwhile_beats_a_password_change(tmp_path):
    store = Accounts(tmp_path / "web")
    anna = store.add_user("anna", PASSWORD)
    checked = store.verify(anna.id, PASSWORD)
    store.reset_user("anna", "set by the owner")
    with pytest.raises(AccountError):
        store.set_password(anna.id, "from a thief", checked)
    assert store.verify(anna.id, "set by the owner")


def test_a_password_change_ends_a_login_under_way(client, web_settings, monkeypatch):
    real = Accounts.authenticate

    def change_after_the_check(self, name, password):
        result = real(self, name, password)
        self.set_password(result[0].id, "another password")
        return result

    monkeypatch.setattr(Accounts, "authenticate", change_after_the_check)
    answer = log_in(client)
    assert answer.status_code == 401 and "set-cookie" not in answer.headers
    assert not (web_settings.work_dir / "web" / "sessions.json").exists()  # never written


def test_odd_stored_hashes_are_wrong_passwords():
    for stored in ("", "bcrypt$x", "scrypt$3$8$1$AAAA$AAAA", "scrypt$0$8$1$AAAA$AAAA", "scrypt$16$8$1$!!$AAAA"):
        assert accounts_module.verify_password(PASSWORD, stored) is False


def test_lockout_counts_before_checking_and_takes_back_only_success():
    throttle = LoginThrottle(per_account=3, per_client=5)
    tokens = [throttle.begin("Anna", "10.0.0.1") for _ in range(3)]
    assert all(wait == 0 for wait, _ in tokens)
    wait, token = throttle.begin("anna", "10.0.0.2")  # the name is case-blind
    assert token is None and wait > 0
    throttle.succeeded("anna", "10.0.0.1", tokens[0][1])
    assert throttle.begin("anna", "10.0.0.3")[1] is not None
    # Per client: other names from the same address.
    for name in ("b", "c", "d", "e"):
        throttle.begin(name, "10.0.0.9")
    assert throttle.begin("f", "10.0.0.9")[1] is not None
    assert throttle.begin("g", "10.0.0.9")[1] is None


# ---- sessions ------------------------------------------------------------


def test_sessions_slide_and_expire(tmp_path, monkeypatch):
    store = Accounts(tmp_path / "web")
    user = store.add_user("anna", PASSWORD)
    token = store.start_session(user.id, 90)
    path = tmp_path / "web" / "sessions.json"
    assert token not in path.read_text() and (path.stat().st_mode & 0o777) == 0o600
    assert store.session_user(token, 90) == (user, False)  # fresh: not extended

    def age(**delta):
        data = json.loads(path.read_text())
        for session in data["sessions"]:
            for key in ("last_seen_at", "expires_at"):
                moment = datetime.fromisoformat(session[key].replace("Z", "+00:00")) - timedelta(**delta)
                session[key] = accounts_module.iso(moment)
        path.write_text(json.dumps(data))

    age(hours=2)
    found, extended = store.session_user(token, 90)
    assert found == user and extended
    expires = json.loads(path.read_text())["sessions"][0]["expires_at"]
    assert expires > accounts_module.iso(datetime.now(timezone.utc) + timedelta(days=89))
    age(days=91)
    assert store.session_user(token, 90) == (None, False)
    store.start_session(user.id, 90)
    assert len(json.loads(path.read_text())["sessions"]) == 1  # the expired one was cleared away


def test_login_cookie_and_logout(client):
    answer = log_in(client)
    assert answer.status_code == 200, answer.text
    cookie = answer.headers["set-cookie"]
    assert "scanbutler_session=" in cookie and "HttpOnly" in cookie and "SameSite=lax" in cookie
    assert "Path=/" in cookie and "Max-Age=7776000" in cookie
    assert "Secure" not in cookie  # plain http: password login works without a proxy
    assert client.get("/api/account").json()["name"] == "anna"
    assert client.delete("/api/session").status_code == 204
    assert client.get("/api/account").status_code == 401


def test_cookie_is_secure_over_https(web_settings):
    client, accounts = make_client(web_settings)
    client.base_url = "https://testserver"
    accounts.add_user("anna", PASSWORD)
    assert "Secure" in log_in(client).headers["set-cookie"]


def test_an_extended_session_sends_the_cookie_again(client, web_settings):
    log_in(client)
    path = web_settings.work_dir / "web" / "sessions.json"

    def make_stale():
        data = json.loads(path.read_text())
        data["sessions"][0]["last_seen_at"] = "2020-01-01T00:00:00.000Z"
        path.write_text(json.dumps(data))

    make_stale()
    assert "Max-Age=7776000" in client.get("/api/account").headers["set-cookie"]
    assert "set-cookie" not in client.get("/api/account").headers
    make_stale()
    page = client.get("/")
    assert page.status_code == 200 and "Max-Age=7776000" in page.headers["set-cookie"]


def test_wrong_logins_lock_the_account(client):
    for _ in range(5):
        assert log_in(client, password="wrong password").status_code == 401
    answer = log_in(client)
    assert answer.status_code == 429 and int(answer.headers["Retry-After"]) > 0
    assert log_in(client, name="nobody").status_code == 401  # other names still answer


def test_busy_hashing_answers_429_and_locks_nothing(client, monkeypatch):
    def busy(*args):
        raise accounts_module.Busy

    monkeypatch.setattr(Accounts, "authenticate", busy)
    for _ in range(8):
        answer = log_in(client)
        assert answer.status_code == 429 and answer.headers["Retry-After"] == "1"
    monkeypatch.undo()
    assert log_in(client).status_code == 200


def test_password_change_ends_other_sessions_and_counts_toward_the_lockout(web_settings):
    first, accounts = make_client(web_settings)
    accounts.add_user("anna", PASSWORD)
    second, _ = make_client(web_settings)
    log_in(first)
    log_in(second)
    assert first.post("/api/account/password", json={"current": "wrong password", "new": "x" * 12}).status_code == 400
    answer = first.post("/api/account/password", json={"current": PASSWORD, "new": "a new password"})
    assert answer.status_code == 204 and "scanbutler_session=" in answer.headers["set-cookie"]
    assert first.get("/api/account").status_code == 200  # goes on with the new cookie
    assert second.get("/api/account").status_code == 401
    assert log_in(second, password="a new password").status_code == 200
    for _ in range(4):
        first.post("/api/account/password", json={"current": "wrong password", "new": "x" * 12})
    assert first.post("/api/account/password", json={"current": "a new password", "new": "y" * 12}).status_code == 429


# ---- requests ------------------------------------------------------------


def test_changes_need_the_csrf_header(web_settings):
    bare, accounts = make_client(web_settings)
    bare.headers.pop("X-Scanbutler")
    accounts.add_user("anna", PASSWORD)
    assert log_in(bare).status_code == 403
    bare.headers["X-Scanbutler"] = "1"
    assert log_in(bare).status_code == 200
    bare.headers.pop("X-Scanbutler")
    assert bare.post("/api/account/password", json={"current": PASSWORD, "new": "a new password"}).status_code == 403
    assert bare.delete("/api/session").status_code == 403
    assert bare.get("/api/account").status_code == 200  # reading needs no header


def test_pages_after_the_login(client):  # without one: test_login_needed.py
    log_in(client)
    page = client.get("/")
    assert page.status_code == 200 and "Queue" in page.text and 'aria-current="page"' in page.text
    assert client.get("/account").status_code == 200
    assert client.get("/login", follow_redirects=False).status_code == 303


def test_security_headers(client):
    for path in ("/login", "/api/status", "/static/app.js"):
        answer = client.get(path)
        csp = answer.headers["content-security-policy"]
        assert "script-src 'self'" in csp and "frame-ancestors 'none'" in csp and "unsafe-inline" not in csp
        assert answer.headers["x-content-type-options"] == "nosniff"
        assert answer.headers["referrer-policy"] == "no-referrer"
    assert client.get("/api/status").headers["cache-control"] == "no-store"
    assert client.get("/login").headers["cache-control"] == "no-store"
    assert "max-age" in client.get("/static/css/tokens.css").headers["cache-control"]
    assert client.get("/static/css/fonts/Anton-Regular-latin.woff2").status_code == 200


def test_login_page_explains_the_first_user(web_settings):
    client, accounts = make_client(web_settings)
    page = client.get("/login")
    assert page.status_code == 200 and "docker exec -it documentbutler documentbutler user add NAME" in page.text
    assert client.get("/api/login").json() == {"has_users": False, "passkey_origin": None}
    accounts.add_user("anna", PASSWORD)
    assert client.get("/api/login").json()["has_users"] is True


def test_no_user_yet_is_logged(web_settings, caplog):
    accounts = Accounts(web_settings.work_dir / "web")
    ui = web.WebUI(web_settings, accounts, web.StatusSource())
    with caplog.at_level("WARNING"):
        ui.warn_if_no_user()
    assert [r.getMessage() for r in caplog.records] == ["no_user_yet"]
    accounts.add_user("anna", PASSWORD)
    caplog.clear()
    ui.warn_if_no_user()
    assert not caplog.records


def test_health_reads_the_user_file(client, web_settings):
    assert client.get("/health").json() == {"status": "ok"}
    (web_settings.work_dir / "web" / "users.json").write_text("{broken")
    assert client.get("/health").status_code == 503


# ---- status --------------------------------------------------------------


@pytest.fixture
def busy(web_settings):
    """A waiting file and a failed one with its error note, and a pause of
    Mistral, which the scanner (OCR only) doesn't call."""
    stacks, scanner = web_settings.profiles[:2]
    scanner = dataclasses.replace(scanner, naming=False, text_source="tesseract")
    web_settings = dataclasses.replace(web_settings, profiles=(stacks, scanner))
    for folder in (stacks.inbox, scanner.failed / "2026", scanner.duplicates):
        folder.mkdir(parents=True)
    (stacks.inbox / "letters.pdf").write_bytes(b"%PDF")
    (scanner.failed / "2026" / "Tax notice Smith.pdf").write_bytes(b"%PDF")
    (scanner.failed / "2026" / "Tax notice Smith.pdf.error.txt").write_text(
        "RuntimeError: the page could not be read\n\nTraceback (most recent call last):\n  secret details\n"
    )
    (scanner.duplicates / "again.pdf").write_bytes(b"%PDF")
    gate = PauseGate(60, provider="mistral")
    gate.pause("HTTP 402: spending limit reached for key sk-123")
    return web_settings, QueueReporter("", web_settings.profiles, gate=PauseGates.shared(gate))


def test_public_status_shows_numbers_only(busy):
    client, _ = make_client(*busy)
    answer = client.get("/api/status")
    assert answer.status_code == 200 and answer.headers["cache-control"] == "no-store"
    data = answer.json()
    assert data["queued"] == 1 and data["failed"] == 1 and data["duplicates"] == 1 and data["paused"] is True
    assert data["profiles"]["scanner"] == {"waiting": 0, "processing": 0, "failed": 1, "duplicates": 1}
    text = answer.text
    for private in ("Smith", "letters", "spending", "sk-123", "RuntimeError"):
        assert private not in text
    assert set(data) == {"version", "queued", "waiting", "processing", "failed", "duplicates", "paused", "paused_since", "profiles"}
    assert client.head("/api/status").status_code == 200
    assert client.post("/api/status").status_code == 405


def test_status_details_behind_the_login(busy):
    client, accounts = make_client(*busy)
    accounts.add_user("anna", PASSWORD)
    log_in(client)
    data = client.get("/api/status/details").json()
    assert data["paused"] and "spending limit" in data["pause_reason"]
    assert {p["name"]: p["paused"] for p in data["profiles"]} == {"stacks": True, "scanner": False}
    [error] = data["errors"]
    assert error == {
        "profile": "scanner",
        "file": "2026/Tax notice Smith.pdf",
        "time": error["time"],
        "message": "RuntimeError: the page could not be read",
    }
    assert data["usage"] is None


def test_status_details_show_the_usage(busy, counted):
    from scanbutler import usage

    usage.record("claude", "claude-haiku-5-5", "batch", input=1200, output=80, cache_read=300)
    client, accounts = make_client(*busy)
    accounts.add_user("anna", PASSWORD)
    log_in(client)
    data = client.get("/api/status/details").json()
    counts = data["usage"]["month"]["claude"]["claude-haiku-5-5"]["batch"]
    assert counts["input"] == 1200 and counts["output"] == 80 and counts["cache_read"] == 300
    assert data["usage"]["today"] == data["usage"]["month"]
    # The public status stays numbers of files only.
    assert "usage" not in client.get("/api/status").json()


def test_recent_errors_newest_first_and_capped(web_settings):
    scanner = web_settings.profiles[1]
    scanner.failed.mkdir(parents=True)
    for number in range(12):
        note = scanner.failed / f"f{number}.pdf.error.txt"
        note.write_text(f"ValueError: number {number}" + "x" * 1000)
        os.utime(note, (1_000_000 + number, 1_000_000 + number))
    errors = web.recent_errors(web_settings.profiles)
    assert len(errors) == 10 and errors[0]["file"] == "f11.pdf" and len(errors[0]["message"]) == web.ERROR_TEXT_MAX


def test_the_counts_are_cached_briefly():
    calls = []

    class Reporter:
        def snapshot(self):
            calls.append(1)
            return {"n": len(calls)}

    clock = [0.0]
    source = web.StatusSource(Reporter(), clock=lambda: clock[0])
    assert source.snapshot() == source.snapshot() == {"n": 1}
    clock[0] += web.STATUS_CACHE_SECONDS
    assert source.snapshot() == {"n": 2}


# ---- password login off --------------------------------------------------


def test_password_login_can_only_go_off_with_a_passkey(client, web_settings):
    log_in(client)
    answer = client.put("/api/account/password-login", json={"password": PASSWORD, "enabled": False})
    assert answer.status_code == 409 and "passkey" in answer.json()["detail"]
    accounts = Accounts(web_settings.work_dir / "web")
    user = accounts.users()[0]
    accounts.add_passkey(user.id, "cred-1", "key", 0, [], "Phone")
    answer = client.put("/api/account/password-login", json={"password": PASSWORD, "enabled": False})
    assert answer.status_code == 200 and answer.json()["password_login"] is False
    # The last passkey stays while the password can't log in.
    passkey_id = answer.json()["passkeys"][0]["id"]
    assert client.request("DELETE", f"/api/account/passkeys/{passkey_id}", json={"password": PASSWORD}).status_code == 409
    client.delete("/api/session")
    answer = log_in(client)
    assert answer.status_code == 403 and "passkey" in answer.json()["detail"]
    # The way back: `scanbutler user reset` from the container.
    accounts.reset_user("anna", "a reset password")
    assert accounts.users()[0].password_login is True
    assert log_in(client, password="a reset password").status_code == 200


def test_changes_need_the_current_password(client, web_settings):
    log_in(client)
    accounts = Accounts(web_settings.work_dir / "web")
    accounts.add_passkey(accounts.users()[0].id, "cred-1", "key", 0, [], "Phone")
    passkey_id = accounts.passkeys(1)[0]["id"]
    assert client.put("/api/account/password-login", json={"password": "wrong password", "enabled": False}).status_code == 400
    assert client.request("DELETE", f"/api/account/passkeys/{passkey_id}", json={"password": "wrong password"}).status_code == 400
    answer = client.request("DELETE", f"/api/account/passkeys/{passkey_id}", json={"password": PASSWORD})
    assert answer.status_code == 200 and answer.json()["passkeys"] == []


# ---- the user command ----------------------------------------------------


def test_user_commands(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("WORK_DIR", str(tmp_path))
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(PASSWORD + "\n"))
    assert main(["user", "add", "anna", "--password-stdin"]) == 0
    monkeypatch.setattr("getpass.getpass", lambda prompt: "second password")
    assert main(["user", "add", "ben"]) == 0
    capsys.readouterr()
    assert main(["user", "list"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert [line.split("\t")[0] for line in out] == ["anna", "ben"]
    assert "admin" in out[0] and "admin" not in out[1]

    store = Accounts(tmp_path / "web")
    token = store.start_session(1, 90)
    store.add_passkey(1, "cred", "key", 0, [], "Phone")
    store.set_password_login(1, False)
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO("a reset password\n"))
    assert main(["user", "reset", "anna", "--password-stdin"]) == 0
    err = capsys.readouterr().err
    assert '"event":"user_reset"' in err and "a reset password" not in err
    anna = store.users()[0]
    assert anna.password_login and store.session_user(token, 90) == (None, False)
    assert store.authenticate("anna", "a reset password")[1] is True

    def no_prompt(prompt):
        raise AssertionError("asked for a password")

    monkeypatch.setattr("getpass.getpass", no_prompt)
    assert main(["user", "add", "anna"]) == 2  # exists: refused before the password is asked for
    assert main(["user", "add", "bad name"]) == 2
    assert main(["user", "reset", "nobody"]) == 2
    capsys.readouterr()

    answers = iter(["one password", "other password"])
    monkeypatch.setattr("getpass.getpass", lambda prompt: next(answers))
    assert main(["user", "add", "carl"]) == 2
    assert "differ" in capsys.readouterr().err
    assert main(["user", "remove", "ben"]) == 0
    assert main(["user", "remove", "ben"]) == 2
    assert [u.name for u in store.users()] == ["anna"]


# ---- log -----------------------------------------------------------------


def test_log_buffer_numbers_lines_and_tells_of_a_gap():
    buffer = logging_setup.LogBuffer(size=3)
    buffer.setFormatter(logging_setup.JsonFormatter())
    log = logging.getLogger("scanbutler.test_log_buffer")
    log.addHandler(buffer)
    log.setLevel(logging.INFO)
    try:
        for n in range(5):
            log.info("line", extra={"n": n})
    finally:
        log.removeHandler(buffer)

    lines, last, gap = buffer.since(0)
    assert last == 5 and gap  # 1 and 2 are gone
    assert [seq for seq, _ in lines] == [3, 4, 5]
    assert json.loads(lines[0][1])["n"] == 2
    assert buffer.since(2)[2] is False
    assert buffer.since(4)[0] == [lines[2]] and buffer.since(5) == ([], 5, False)
    assert buffer.text().count("\n") == 3


def test_only_the_admin_reads_the_log(web_settings):
    client, accounts = make_client(web_settings)
    accounts.add_user("anna", PASSWORD)  # the first user: the admin
    accounts.add_user("ben", PASSWORD)
    logging_setup.BUFFER.setFormatter(logging_setup.JsonFormatter())
    logging.getLogger("scanbutler").addHandler(logging_setup.BUFFER)
    try:
        logging.getLogger("scanbutler.test").warning("visible line", extra={"file": "a.pdf"})
    finally:
        logging.getLogger("scanbutler").removeHandler(logging_setup.BUFFER)

    log_in(client, "ben")
    assert client.get("/api/log").status_code == 403
    assert client.get("/api/log/download").status_code == 403
    answer = client.get("/log", follow_redirects=False)
    assert answer.status_code == 303 and answer.headers["location"] == "/"
    assert 'href="/log"' not in client.get("/").text

    client.delete("/api/session")
    log_in(client, "anna")
    data = client.get("/api/log").json()
    entry = next(json.loads(item["line"]) for item in data["lines"] if "visible line" in item["line"])
    assert entry["level"] == "WARNING" and entry["file"] == "a.pdf"
    assert data["boot"] == logging_setup.BUFFER.boot
    assert client.get(f"/api/log?since={data['last']}").json()["lines"] == []
    assert client.get("/api/log?since=-1").status_code == 422
    download = client.get("/api/log/download")
    assert "visible line" in download.text and "attachment" in download.headers["content-disposition"]
    page = client.get("/log")
    assert page.status_code == 200 and 'id="log-lines"' in page.text and 'href="/log"' in page.text
