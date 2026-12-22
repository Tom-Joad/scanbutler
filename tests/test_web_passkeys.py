"""Passkeys, answered by a small software authenticator (P-256, attestation
"none"), so py_webauthn checks real signatures."""

from __future__ import annotations

import hashlib
import json
import secrets
import struct

import cbor2
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from webauthn.helpers import bytes_to_base64url

from scanbutler import passkeys
from scanbutler.config import Settings

from .test_web import PASSWORD, fast_hashes, log_in, make_client  # noqa: F401 - the fixture

ORIGIN = "http://localhost:8484"


class Authenticator:
    """A passkey on a fake device."""

    def __init__(self, origin: str = ORIGIN, rp_id: str = "localhost") -> None:
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.credential_id = secrets.token_bytes(16)
        self.origin = origin
        self.rp_id = rp_id
        self.sign_count = 0
        self.user_handle: str | None = None

    def _client_data(self, kind: str, challenge: str) -> bytes:
        return json.dumps({"type": kind, "challenge": challenge, "origin": self.origin}).encode()

    def _rp_hash(self) -> bytes:
        return hashlib.sha256(self.rp_id.encode()).digest()

    def create(self, options: dict) -> dict:
        self.user_handle = options["user"]["id"]
        numbers = self.key.public_key().public_numbers()
        cose = cbor2.dumps({1: 2, 3: -7, -1: 1, -2: numbers.x.to_bytes(32, "big"), -3: numbers.y.to_bytes(32, "big")})
        # Flags: user present, user verified, attested credential data.
        auth_data = (
            self._rp_hash() + bytes([0x45]) + struct.pack(">I", self.sign_count) + bytes(16)
            + struct.pack(">H", len(self.credential_id)) + self.credential_id + cose
        )
        attestation = cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth_data})
        cid = bytes_to_base64url(self.credential_id)
        return {
            "id": cid, "rawId": cid, "type": "public-key", "clientExtensionResults": {},
            "response": {
                "clientDataJSON": bytes_to_base64url(self._client_data("webauthn.create", options["challenge"])),
                "attestationObject": bytes_to_base64url(attestation),
                "transports": ["internal", "hybrid"],
            },
        }

    def get(self, options: dict, verified: bool = True) -> dict:
        self.sign_count += 1
        client_data = self._client_data("webauthn.get", options["challenge"])
        auth_data = self._rp_hash() + bytes([0x05 if verified else 0x01]) + struct.pack(">I", self.sign_count)
        signature = self.key.sign(auth_data + hashlib.sha256(client_data).digest(), ec.ECDSA(hashes.SHA256()))
        cid = bytes_to_base64url(self.credential_id)
        return {
            "id": cid, "rawId": cid, "type": "public-key", "clientExtensionResults": {},
            "response": {
                "clientDataJSON": bytes_to_base64url(client_data),
                "authenticatorData": bytes_to_base64url(auth_data),
                "signature": bytes_to_base64url(signature),
                "userHandle": self.user_handle,
            },
        }


@pytest.fixture
def passkey_settings(tmp_path, monkeypatch) -> Settings:
    monkeypatch.setenv("MISTRAL_API_KEY", "test")
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("WORK_DIR", str(tmp_path / "work"))
    monkeypatch.setenv("WEB_PUBLIC_URL", ORIGIN)
    return Settings.from_env()


@pytest.fixture
def setup(passkey_settings):
    client, accounts = make_client(passkey_settings)
    accounts.add_user("anna", PASSWORD)
    assert log_in(client).status_code == 200
    return client, accounts


def add_passkey(client, device: Authenticator, name: str = "Phone") -> dict:
    start = client.post("/api/account/passkeys/options", json={"password": PASSWORD})
    assert start.status_code == 200, start.text
    options = start.json()["options"]
    assert options["authenticatorSelection"]["residentKey"] == "required"
    assert options["authenticatorSelection"]["userVerification"] == "required"
    answer = client.post("/api/account/passkeys", json={"ticket": start.json()["ticket"], "credential": device.create(options), "name": name})
    assert answer.status_code == 201, answer.text
    return answer.json()


def passkey_login(client, device: Authenticator, **kwargs):
    start = client.post("/api/session/passkey/options").json()
    return client.post("/api/session/passkey", json={"ticket": start["ticket"], "credential": device.get(start["options"], **kwargs)})


def test_register_and_log_in_with_a_passkey(setup, passkey_settings):
    client, accounts = setup
    device = Authenticator()
    account = add_passkey(client, device)
    assert [p["name"] for p in account["passkeys"]] == ["Phone"]
    # The passkey keeps a random handle, never the user name.
    assert device.user_handle != bytes_to_base64url(b"anna")
    stored = (passkey_settings.work_dir / "web" / "users.json").read_text()
    assert bytes_to_base64url(device.credential_id) in stored
    client.delete("/api/session")
    assert client.get("/api/account").status_code == 401
    answer = passkey_login(client, device)
    assert answer.status_code == 200, answer.text
    assert answer.json() == {"name": "anna"} and "scanbutler_session=" in answer.headers["set-cookie"]
    assert client.get("/api/account").json()["passkeys"][0]["last_used_at"]
    # The counter moved on: the same answer again is refused.
    assert accounts.passkeys(1)[0]["sign_count"] == 1


def test_a_new_passkey_ends_other_sessions(setup, passkey_settings):
    client, _ = setup
    other, _ = make_client(passkey_settings)
    log_in(other)
    add_passkey(client, Authenticator())
    assert client.get("/api/account").status_code == 200
    assert other.get("/api/account").status_code == 401


def test_passkey_needs_user_verification_and_a_fresh_challenge(setup):
    client, _ = setup
    device = Authenticator()
    add_passkey(client, device)
    client.delete("/api/session")
    assert passkey_login(client, device, verified=False).status_code == 401
    start = client.post("/api/session/passkey/options").json()
    answer = device.get(start["options"])
    assert client.post("/api/session/passkey", json={"ticket": start["ticket"], "credential": answer}).status_code == 200
    # A challenge is answered once.
    assert client.post("/api/session/passkey", json={"ticket": start["ticket"], "credential": answer}).status_code == 401


def test_passkey_from_another_site_or_unknown_is_refused(setup):
    client, _ = setup
    device = Authenticator()
    add_passkey(client, device)
    client.delete("/api/session")
    device.origin = "https://evil.example.com"
    assert passkey_login(client, device).status_code == 401
    assert passkey_login(client, Authenticator()).status_code == 401  # never registered


def test_registration_needs_the_password_and_its_own_ticket(setup):
    client, _ = setup
    assert client.post("/api/account/passkeys/options", json={"password": "wrong password"}).status_code == 400
    device = Authenticator()
    start = client.post("/api/account/passkeys/options", json={"password": PASSWORD}).json()
    # A login ticket can't register.
    login = client.post("/api/session/passkey/options").json()
    answer = client.post("/api/account/passkeys", json={"ticket": login["ticket"], "credential": device.create(start["options"]), "name": "X"})
    assert answer.status_code == 400
    # A wrong origin is refused.
    device.origin = "https://evil.example.com"
    answer = client.post("/api/account/passkeys", json={"ticket": start["ticket"], "credential": device.create(start["options"]), "name": "X"})
    assert answer.status_code == 400 and client.get("/api/account").json()["passkeys"] == []


def test_password_off_then_passkey_only(setup):
    client, _ = setup
    device = Authenticator()
    add_passkey(client, device)
    assert client.put("/api/account/password-login", json={"password": PASSWORD, "enabled": False}).json()["password_login"] is False
    client.delete("/api/session")
    assert log_in(client).status_code == 403
    assert passkey_login(client, device).status_code == 200


def test_passkeys_are_off_without_a_public_address(tmp_path, monkeypatch):
    monkeypatch.setenv("MISTRAL_API_KEY", "test")
    monkeypatch.setenv("WORK_DIR", str(tmp_path / "work"))
    monkeypatch.delenv("WEB_PUBLIC_URL", raising=False)
    client, accounts = make_client(Settings.from_env())
    accounts.add_user("anna", PASSWORD)
    log_in(client)
    assert client.post("/api/session/passkey/options").status_code == 404
    assert client.post("/api/account/passkeys/options", json={"password": PASSWORD}).status_code == 404
    assert client.get("/api/account").json()["passkey_origin"] is None


def test_anonymous_passkey_options_are_throttled_per_client(setup):
    client, _ = setup
    answers = [client.post("/api/session/passkey/options").status_code for _ in range(31)]
    assert answers[:30] == [200] * 30 and answers[30] == 429


def test_old_anonymous_challenges_make_room(monkeypatch):
    monkeypatch.setattr(passkeys, "MAX_ANONYMOUS_CHALLENGES", 3)
    monkeypatch.setattr(passkeys, "MAX_REGISTER_CHALLENGES", 2)
    challenges = passkeys.Challenges()
    tickets = [challenges.new("login", None, b"c%d" % n) for n in range(4)]
    assert challenges.take(tickets[0], "login") is None  # the oldest made room
    assert challenges.take(tickets[3], "login").challenge == b"c3"
    challenges.new("register", 1, b"r")
    challenges.new("register", 1, b"r")
    with pytest.raises(passkeys.TooManyChallenges):
        challenges.new("register", 1, b"r")
    challenges.new("login", None, b"still")  # logins are not held up by registrations


@pytest.mark.parametrize("credential_id", ["schlüssel", "\U0001f511", "\ud800"])
def test_a_credential_id_that_is_not_ascii_is_not_accepted(setup, credential_id):
    client, _ = setup
    device = Authenticator()
    add_passkey(client, device)
    client.delete("/api/session")
    start = client.post("/api/session/passkey/options").json()
    credential = {**device.get(start["options"]), "id": credential_id}

    answer = client.post(
        "/api/session/passkey",
        content=json.dumps({"ticket": start["ticket"], "credential": credential}),
        headers={"Content-Type": "application/json"},
    )

    assert answer.status_code == 401
    assert passkey_login(client, device).status_code == 200
