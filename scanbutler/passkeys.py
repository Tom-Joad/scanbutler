"""Passkeys (WebAuthn) for the web interface, with py_webauthn.

A passkey logs in on its own: a discoverable credential, always unlocked by
the user (fingerprint, face or PIN). Passkeys need the address users open
the interface at (WEB_PUBLIC_URL, an https:// host name; http://localhost for
tests): the browser binds every passkey to that host name.

Challenges live in memory for a few minutes and are answered once, right or
wrong; a restart only ends logins that are in progress.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import threading
import time
from dataclasses import dataclass

import webauthn
from webauthn.helpers import bytes_to_base64url
from webauthn.helpers.exceptions import WebAuthnException
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    AuthenticatorTransport,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from .accounts import AccountError, Accounts

RP_NAME = "Documentbutler"
CHALLENGE_SECONDS = 300
# Login options are handed out without a login. Beyond this many, the oldest
# make room: a flood of requests can't lock everyone out of passkey login,
# it would have to outpace a real login (a few seconds) by thousands.
MAX_ANONYMOUS_CHALLENGES = 5000
# Registrations need a login; these are refused beyond the cap.
MAX_REGISTER_CHALLENGES = 1000


class PasskeyError(ValueError):
    """A passkey that can't be registered; the text says why."""


class TooManyChallenges(RuntimeError):
    """Too many passkey registrations are in progress at the same time."""


@dataclass(frozen=True)
class Challenge:
    purpose: str  # "login" or "register"
    user_id: int | None
    challenge: bytes
    expires: float


class Challenges:
    """Open challenges, by the SHA-256 of their ticket."""

    def __init__(self, clock=time.monotonic) -> None:
        self._open: dict[str, Challenge] = {}
        self._lock = threading.Lock()
        self._clock = clock

    @staticmethod
    def _key(ticket: str) -> str:
        return hashlib.sha256(ticket.encode()).hexdigest()

    def new(self, purpose: str, user_id: int | None, challenge: bytes) -> str:
        with self._lock:
            moment = self._clock()
            self._open = {k: c for k, c in self._open.items() if c.expires > moment}
            same = [k for k, c in self._open.items() if (c.user_id is None) == (user_id is None)]
            if user_id is None:
                # Dicts keep their order: the first ones are the oldest.
                for key in same[: max(0, len(same) - MAX_ANONYMOUS_CHALLENGES + 1)]:
                    del self._open[key]
            elif len(same) >= MAX_REGISTER_CHALLENGES:
                raise TooManyChallenges("too many passkey registrations in progress")
            ticket = secrets.token_urlsafe(32)
            self._open[self._key(ticket)] = Challenge(purpose, user_id, challenge, moment + CHALLENGE_SECONDS)
            return ticket

    def take(self, ticket: str, purpose: str) -> Challenge | None:
        """The challenge, removed: it is answered once, right or wrong."""
        with self._lock:
            found = self._open.pop(self._key(ticket), None)
        if found is None or found.purpose != purpose or found.expires <= self._clock():
            return None
        return found


def _descriptors(accounts: Accounts, user_id: int) -> list[PublicKeyCredentialDescriptor]:
    found = []
    for passkey in accounts.passkeys(user_id):
        transports = []
        for name in passkey.get("transports", []):
            try:
                transports.append(AuthenticatorTransport(name))
            except ValueError:
                pass
        found.append(
            PublicKeyCredentialDescriptor(id=webauthn.base64url_to_bytes(passkey["credential_id"]), transports=transports or None)
        )
    return found


def registration_options(accounts: Accounts, rp_id: str, user_id: int, name: str) -> tuple[dict, bytes]:
    """Options for navigator.credentials.create(), and the challenge to keep."""
    options = webauthn.generate_registration_options(
        rp_id=rp_id,
        rp_name=RP_NAME,
        user_name=name,
        user_id=webauthn.base64url_to_bytes(accounts.user_handle(user_id)),
        exclude_credentials=_descriptors(accounts, user_id),
        # A discoverable credential, so it can log in without a user name,
        # and always unlocked by the user (fingerprint, face or PIN).
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.REQUIRED,
            user_verification=UserVerificationRequirement.REQUIRED,
        ),
    )
    return json.loads(webauthn.options_to_json(options)), options.challenge


def register(accounts: Accounts, rp_id: str, origin: str, user_id: int, credential: dict, challenge: bytes, name: str) -> dict:
    try:
        verified = webauthn.verify_registration_response(
            credential=credential,
            expected_challenge=challenge,
            expected_rp_id=rp_id,
            expected_origin=origin,
            require_user_verification=True,
        )
    except (WebAuthnException, ValueError, KeyError, TypeError) as exc:
        raise PasskeyError("the passkey could not be registered") from exc
    response = credential.get("response") if isinstance(credential, dict) else None
    transports = response.get("transports") if isinstance(response, dict) else None
    transports = [t[:20] for t in transports if isinstance(t, str)][:8] if isinstance(transports, list) else []
    try:
        return accounts.add_passkey(
            user_id,
            bytes_to_base64url(verified.credential_id),
            bytes_to_base64url(verified.credential_public_key),
            verified.sign_count,
            transports,
            name,
        )
    except AccountError as exc:
        raise PasskeyError(str(exc)) from None


def authentication_options(rp_id: str) -> tuple[dict, bytes]:
    """Options for navigator.credentials.get(): the browser offers every
    passkey it has for this site."""
    options = webauthn.generate_authentication_options(rp_id=rp_id, user_verification=UserVerificationRequirement.REQUIRED)
    return json.loads(webauthn.options_to_json(options)), options.challenge


def authenticate(accounts: Accounts, rp_id: str, origin: str, credential: dict, challenge: bytes) -> int | None:
    """The id of the user a passkey response belongs to, or None when it doesn't hold."""
    if not isinstance(credential, dict) or not isinstance(credential.get("id"), str):
        return None
    found = accounts.credential(credential["id"])
    if found is None:
        return None
    row, passkey = found
    response = credential.get("response")
    handle = response.get("userHandle") if isinstance(response, dict) else None
    if handle and handle != row.get("webauthn_id"):
        return None
    try:
        verified = webauthn.verify_authentication_response(
            credential=credential,
            expected_challenge=challenge,
            expected_rp_id=rp_id,
            expected_origin=origin,
            credential_public_key=webauthn.base64url_to_bytes(passkey["public_key"]),
            credential_current_sign_count=passkey.get("sign_count", 0),
            require_user_verification=True,
        )
    except (WebAuthnException, ValueError, KeyError, TypeError):
        return None
    accounts.passkey_used(row["id"], passkey["id"], verified.new_sign_count)
    return row["id"]
