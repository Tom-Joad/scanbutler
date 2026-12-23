from __future__ import annotations

import json
import stat
import threading
from datetime import datetime, timedelta, timezone

import pytest

from scanbutler.ingress import sources
from scanbutler.ingress.model import KINDS, SKIP
from scanbutler.ingress.rules import DEFAULT_EXCLUDE
from scanbutler.ingress.store import AccountStore, Refused, StoreUnreadable, view

from .fake_ingress import Mailbox


@pytest.fixture
def store(settings, monkeypatch) -> AccountStore:
    monkeypatch.setitem(sources.REGISTRY, "imap", Mailbox().kind())
    monkeypatch.setitem(sources.REGISTRY, "nextcloud", Mailbox().kind())
    return AccountStore(settings.work_dir / "ingress" / "accounts.json")


def new(**changes) -> dict:
    raw = {
        "name": "Mail",
        "kind": "imap",
        "settings": {"server": "mail.example.com", "user": "me"},
        "secrets": {"password": " pass "},
        "default_target": "scanner",
    }
    return {**raw, **changes}


def test_every_kind_is_registered():
    assert tuple(sources.REGISTRY) == KINDS


def test_a_new_account_gets_the_defaults(store, settings):
    account = store.save(new(), settings)

    assert store.accounts() == [account]
    assert len(account.id) == 16 and int(account.id, 16) >= 0
    assert abs(datetime.fromisoformat(account.since) - datetime.now(timezone.utc)) < timedelta(seconds=5)
    assert account.exclude == list(DEFAULT_EXCLUDE)
    assert (account.interval_minutes, account.limit, account.enabled, account.settings["mode"]) == (10, 50, True, "a")
    assert account.secrets == {"password": " pass "}  # spaces belong to it
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600


def test_the_view_has_no_secrets(store, settings):
    account = store.save(new(), settings)
    store.set_secret(account.id, "refresh_token", "tok-123")
    shown = view(store.get(account.id))

    assert shown["secrets"] == {"password": True, "extra": False, "refresh_token": True}
    assert "tok-123" not in json.dumps(shown) and " pass " not in json.dumps(shown)
    assert "tok-123" not in repr(store.get(account.id))


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"kind": "ftp"}, "kind"),
        ({"kind": ["imap"]}, "kind"),
        ({"name": "  "}, "name"),
        ({"name": "x" * 101}, "longer"),
        ({"name": "a\nb"}, "one line"),
        ({"surprise": 1}, "Unknown entry"),
        ({"settings": {"server": "mail.example.com"}}, "User is missing"),
        ({"settings": {"server": "a", "user": "b", "port": "1"}}, "Unknown setting"),
        ({"settings": {"server": "a", "user": "b", "password": "x"}}, "Unknown setting"),
        ({"settings": {"server": "a", "user": "b", "mode": "c"}}, "one of"),
        ({"settings": {"server": "a\r\nb", "user": "b"}}, "one line"),
        ({"settings": {"server": "a" * 2001, "user": "b"}}, "longer"),
        ({"settings": []}, "settings"),
        ({"secrets": {}}, "Password is missing"),
        ({"secrets": {"password": "x", "refresh_token": "y"}}, "Unknown secret"),
        ({"secrets": {"password": 5}}, "text"),
        ({"default_target": "stacks"}, "one of"),
        ({"default_target": "paperless"}, "switched off"),
        ({"default_target": None}, "one of"),
        ({"interval_minutes": 0}, "1 to 1440"),
        ({"interval_minutes": 1441}, "1 to 1440"),
        ({"interval_minutes": True}, "1 to 1440"),
        ({"limit": 501}, "1 to 500"),
        ({"limit": "5"}, "1 to 500"),
        ({"enabled": "yes"}, "on or off"),
        ({"since": "yesterday"}, "date"),
        ({"since": "0001-01-01"}, "date|1970"),
        ({"since": "2999-01-01"}, "future"),
        ({"folders": "INBOX"}, "list"),
        ({"folders": ["x"] * 201}, "at most"),
        ({"folders": ["x\x00"]}, "one line"),
        ({"exclude": ["x" * 201]}, "longer"),
        ({"rules": [{"target": "scanner"}]}, "needs a condition"),
        ({"rules": [{"target": "scanner", "subject": "  "}]}, "needs a condition"),
        ({"rules": [{"target": "nowhere", "subject": "a"}]}, "Rule 1"),
        ({"rules": [{"target": "scanner", "body": "a"}]}, "Rule 1"),
        ({"rules": [{"subject": "a", "target": "scanner"}] * 101}, "at most"),
        ({"kind": "nextcloud", "whole_mail": True}, "mail"),
        ({"id": "0" * 16}, "exist"),
        ({"id": {}, "name": 5}, "text"),
    ],
)
def test_refused(store, settings, changes, message):
    with pytest.raises(Refused, match=message):
        store.save(new(**changes), settings)
    assert store.accounts() == []


def test_an_update_keeps_what_it_leaves_out(store, settings):
    first = store.save(new(rules=[{"target": SKIP, "subject": "spam"}], since="2026-01-01T00:00:00+01:00"), settings)
    changed = store.save({"id": first.id, "name": "Other"}, settings)

    assert changed.name == "Other"
    assert (changed.secrets, changed.rules, changed.since, changed.settings) == (first.secrets, first.rules, "2025-12-31T23:00:00+00:00", first.settings)
    # Everything as the page got it, with an empty password.
    raw = {**view(changed), "secrets": {"password": ""}, "settings": {"mode": "b"}}
    assert store.save(raw, settings).secrets == first.secrets
    with pytest.raises(Refused, match="kind"):
        store.save({"id": first.id, "kind": "nextcloud"}, settings)


def test_a_new_address_needs_every_stored_secret_again(store, settings):
    account = store.save(new(secrets={"password": "one", "extra": "two"}), settings)
    store.set_secret(account.id, "refresh_token", "tok")
    move = {"id": account.id, "settings": {"server": "evil.example.com"}}

    for secrets in ({}, {"password": "new"}, {"extra": "new"}, {"password": "", "extra": "new"}, {"password": "new", "extra": ""}):
        with pytest.raises(Refused, match="again"):
            store.save({**move, "secrets": secrets}, settings)
        with pytest.raises(Refused, match="again"):  # nor may a test send them there
            store.candidate({**move, "secrets": secrets}, settings)
    assert store.get(account.id).secrets == {"password": "one", "extra": "two", "refresh_token": "tok"}

    moved = store.save({**move, "secrets": {"password": "new", "extra": None}}, settings)
    assert moved.secrets == {"password": "new"}


def test_other_settings_keep_the_secrets(store, settings):
    account = store.save(new(), settings)
    store.set_secret(account.id, "refresh_token", "tok")
    assert store.save({"id": account.id, "settings": {"mode": "b"}}, settings).secrets == {"password": " pass ", "refresh_token": "tok"}


def test_an_input_that_was_switched_off_can_still_be_left(store, settings):
    from dataclasses import replace

    account = store.save(new(), settings)
    off = replace(settings, profiles=tuple(p for p in settings.profiles if p.name != "scanner"))
    with pytest.raises(Refused, match="switched off"):
        store.save({"id": account.id, "name": "Other"}, off)
    assert not store.save({"id": account.id, "enabled": False}, off).enabled
    with pytest.raises(Refused, match="switched off"):
        store.save({"id": account.id, "enabled": True}, off)


def test_two_accounts_can_not_share_a_name(store, settings):
    store.save(new(), settings)
    with pytest.raises(Refused, match="name"):
        store.save(new(name="MAIL"), settings)


def test_a_candidate_is_not_saved_and_needs_no_name(store, settings):
    raw = new()
    del raw["name"]
    assert store.candidate(raw, settings).settings["server"] == "mail.example.com"
    assert store.accounts() == [] and not store.path.exists()


def test_a_renewed_token_brings_no_deleted_account_back(store, settings):
    account = store.save(new(), settings)
    assert store.delete(account.id)
    assert not store.set_secret(account.id, "refresh_token", "tok", account)
    assert store.accounts() == [] and not store.delete(account.id)


def test_a_renewed_token_keeps_edits_and_never_reaches_another_address(store, settings):
    seen = store.save(new(), settings)
    revision = store.revision(seen.id)
    store.save({"id": seen.id, "name": "Renamed"}, settings)
    assert store.revision(seen.id) != revision

    revision = store.revision(seen.id)
    assert store.set_secret(seen.id, "refresh_token", "tok", seen)
    assert store.get(seen.id).name == "Renamed"
    assert store.revision(seen.id) == revision  # not an edit

    # Someone signed in again meanwhile: the old session's token must not replace the new one.
    assert not store.set_secret(seen.id, "refresh_token", "stale", seen)
    store.save({"id": seen.id, "settings": {"user": "other"}, "secrets": {"password": "x"}}, settings)
    assert not store.set_secret(seen.id, "refresh_token", "tok2", seen)
    assert store.get(seen.id).secrets == {"password": "x"}


def test_edits_at_the_same_time_are_all_kept(store, settings):
    account = store.save(new(), settings)
    others = [AccountStore(store.path) for _ in range(8)]
    threads = [threading.Thread(target=other.set_secret, args=(account.id, f"token_{n}", "v")) for n, other in enumerate(others)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(store.get(account.id).secrets) == 9


@pytest.mark.parametrize("broken", ["{", "[]", '{"version": 2, "accounts": []}', '{"version": 1, "accounts": [{"id": "x"}]}', '{"version": 1, "accounts": null}'])
def test_a_broken_file_is_never_written_over(store, settings, caplog, broken):
    account = store.save(new(), settings)
    store.path.write_text(broken)

    assert store.accounts() == [account]  # the last good list
    assert store.error and not store.complete()
    for change in (lambda: store.save(new(name="B"), settings), lambda: store.delete(account.id), lambda: store.set_secret(account.id, "a", "b")):
        with pytest.raises(StoreUnreadable):
            change()
    assert AccountStore(store.path).accounts() == []
    assert store.path.read_text() == broken
    assert len([r for r in caplog.records if r.message == "ingress accounts unreadable"]) == 2  # once per store


def test_a_repaired_file_is_read_again(store, settings):
    account = store.save(new(), settings)
    good = store.path.read_text()
    store.path.write_text("{")
    assert store.accounts() and store.error
    store.path.write_text(good)
    assert store.accounts() == [account] and not store.error


def test_a_full_disk_keeps_the_old_file(store, settings, monkeypatch):
    account = store.save(new(), settings)

    def full(*_):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr("scanbutler.ingress.store.write_private", full)
    with pytest.raises(Refused, match="No space"):
        store.save({"id": account.id, "name": "B"}, settings)
    assert store.accounts() == [account]


def test_describe_leaves_out_what_is_not_installed(store):
    kinds = {kind["kind"]: kind for kind in sources.describe()}
    assert kinds["imap"]["mail"] and not kinds["nextcloud"]["mail"]
    assert kinds["imap"]["fields"][3] == {
        "name": "password", "label": "Password", "hint": "", "secret": True, "required": True, "address": False, "choices": [], "default": "", "multiline": False,
    }  # fmt: skip
