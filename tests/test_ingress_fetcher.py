from __future__ import annotations

import errno
import os
import sys
import threading
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from scanbutler.config import Settings
from scanbutler.ingress import deliver as deliver_module
from scanbutler.ingress import fetcher as module
from scanbutler.ingress import sources
from scanbutler.ingress.fetcher import Fetcher
from scanbutler.ingress.model import SKIP, AuthFailed, ItemError, SourceError, Unavailable
from scanbutler.ingress.store import Refused

from .fake_ingress import NOW, Mailbox, ago, pdf
from .test_watcher_threads import wait_until


class Crash(BaseException):
    """The process ends here."""


@pytest.fixture
def box(monkeypatch) -> Mailbox:
    box = Mailbox()
    monkeypatch.setitem(sources.REGISTRY, "imap", box.kind())
    monkeypatch.setitem(sources.REGISTRY, "nextcloud", box.kind())
    return box


@pytest.fixture
def both(settings, monkeypatch) -> Settings:
    """The settings with the scanner and the Paperless input."""
    monkeypatch.setenv("PAPERLESS_URL", "http://paperless.example.com")
    monkeypatch.setenv("PAPERLESS_TOKEN", "t")
    return Settings.from_env()


@pytest.fixture
def fetcher(both, box) -> Fetcher:
    return Fetcher.create(both, threading.Event())


def add(fetcher, **changes) -> str:
    raw = {
        "name": "Mail",
        "kind": "imap",
        "settings": {"server": "mail.example.com", "user": "me"},
        "secrets": {"password": "p"},
        "default_target": "scanner",
        "since": ago(days=30).isoformat(),
        "exclude": [],
    }
    return fetcher.store.save({**raw, **changes}, fetcher.settings).id


def fetch(fetcher, account_id: str) -> dict:
    """One fetch in this thread, as _work() does it; the account's status after it."""
    account, revision = next(entry for entry in fetcher.store.entries() if entry[0].id == account_id)
    fetcher._work(account, revision)
    return next(row for row in fetcher.status() if row["id"] == account_id)


def restarted(fetcher) -> Fetcher:
    fetcher.state.close()
    return Fetcher.create(fetcher.settings, threading.Event())


def inbox(fetcher, target="scanner") -> list[str]:
    folder = fetcher.settings.profile(target).inbox
    return sorted(os.listdir(folder)) if folder.is_dir() else []


# ---- what is fetched -----------------------------------------------------


def test_documents_are_fetched_once(fetcher, box):
    box.add("1", ("a.pdf", pdf("a")), ("logo.png", b"PNG"))
    box.add("2", ("b.pdf", pdf("b")))
    box.add("3")
    account = add(fetcher)

    status = fetch(fetcher, account)
    assert (status["state"], status["fetched"], status["skipped"], status["error"]) == ("ok", 2, 0, "")
    assert inbox(fetcher) == ["a.pdf", "b.pdf"] and box.read == ["a.pdf", "b.pdf"] and box.closed == 1

    fetch(restarted(fetcher), account)
    assert inbox(fetcher) == ["a.pdf", "b.pdf"]
    assert box.loaded == ["1", "2", "3"]


def test_rules_choose_the_input(fetcher, box):
    box.add("1", ("bill.pdf", pdf("a")), ("AGB.pdf", pdf("t")), ("note.pdf", pdf("n")))
    account = add(fetcher, rules=[{"target": "paperless", "filename": "bill"}], default_target=SKIP, exclude=["agb"])
    fetch(fetcher, account)
    assert (inbox(fetcher), inbox(fetcher, "paperless")) == ([], ["bill.pdf"])
    assert box.read == ["bill.pdf"]


def test_an_old_mail_put_into_the_folder_later_is_fetched(fetcher, box):
    account = add(fetcher, folders=["Bills"], since=ago(days=900).isoformat())
    box.add("1", ("new.pdf", pdf("new")), date=ago(days=1))
    fetch(fetcher, account)
    box.add("2", ("old.pdf", pdf("old")), date=ago(days=800))
    box.add("3", ("ancient.pdf", pdf("ancient")), date=ago(days=1000))
    fetch(fetcher, account)
    assert inbox(fetcher) == ["new.pdf", "old.pdf"] and box.loaded == ["1", "2"]


@pytest.mark.parametrize(
    ("change", "noted"),
    [({"folders": ["Bills"]}, True), ({}, False), ({"folders": ["Bills"], "default_target": SKIP}, False), ({"folders": ["Bills"], "exclude": ["agb"]}, True)],
)
def test_a_mail_without_a_pdf_is_noted_in_a_picked_folder(fetcher, box, change, noted):
    box.add("1", ("logo.png", b"x"), subject="Your bill is online")
    box.add("2", ("AGB.pdf", pdf("a")))
    status = fetch(fetcher, add(fetcher, **change))
    assert [(n["name"], n["note"]) for n in status["notes"]] == ([("Your bill is online", "no PDF attached")] if noted else [])


def test_a_skipped_mail_moved_to_another_folder_is_looked_at_again(fetcher, box):
    account = add(fetcher, folders=["INBOX", "Bills"], rules=[{"target": "paperless", "folder": "Bills"}], default_target=SKIP)
    box.add("1", ("bill.pdf", pdf("bill")))
    fetch(fetcher, account)
    fetch(fetcher, account)
    assert box.loaded == ["1"] and inbox(fetcher, "paperless") == []
    box.items.clear()
    box.add("1", ("bill.pdf", pdf("bill")), folder="Bills")
    fetch(fetcher, account)
    assert inbox(fetcher, "paperless") == ["bill.pdf"]
    box.items.clear()
    box.add("1", ("bill.pdf", pdf("bill")))  # delivered: wherever it goes
    fetch(fetcher, account)
    assert box.loaded == ["1", "1"]


def test_another_port_or_certificate_is_the_same_mailbox_another_user_is_not(fetcher, box):
    account = add(fetcher)
    box.add("1", ("a.pdf", pdf("a")))
    fetch(fetcher, account)
    own = {"server": "mail.example.com", "user": "me", "gate": "2"}
    for settings, loads in ((own, 1), (own | {"user": "you"}, 2)):
        add(fetcher, id=account, settings=settings)
        fetch(fetcher, account)
        assert len(box.loaded) == loads


def test_nothing_older_than_the_start_whatever_the_source_lists(fetcher, box):
    account = add(fetcher, since=ago(hours=1).isoformat())
    box.add("old", ("old.pdf", pdf("old")), date=ago(hours=2))
    # As a search by day would list it (IMAP).
    run = module._Run(fetcher, fetcher.store.get(account), ago(hours=1), True, lambda: None)
    source = SimpleNamespace(refs=lambda since: iter([box.items[0].ref]))
    assert run.all_of(source) and inbox(fetcher) == []


def test_undated_items_from_before_the_start_are_left_and_later_ones_count_whatever_their_date(fetcher, box):
    box.dated = False
    box.add("old", ("old.pdf", pdf("old")), date=ago(days=2))
    box.add("new", ("new.pdf", pdf("new")), date=ago(hours=1))
    account = add(fetcher, since=ago(days=1).isoformat())
    fetch(fetcher, account)
    assert inbox(fetcher) == ["new.pdf"]

    # A file put into the folder now, last changed a year ago.
    box.add("moved", ("moved.pdf", pdf("moved")), date=ago(days=365))
    fetch(fetcher, account)
    assert inbox(fetcher) == ["moved.pdf", "new.pdf"]
    assert box.loaded == ["old", "new", "moved"]

    fetcher.store.save({"id": account, "since": ago(days=3).isoformat()}, fetcher.settings)
    fetch(fetcher, account)
    assert inbox(fetcher) == ["moved.pdf", "new.pdf", "old.pdf"]


def test_the_baseline_waits_for_an_item_that_could_not_be_read(fetcher, box):
    box.dated = False
    box.add("old", ("old.pdf", pdf("old")), date=ago(days=2))
    box.fail_load["old"] = ItemError("broken")
    account = add(fetcher, since=ago(days=1).isoformat())
    assert not fetch(fetcher, account)["baseline"]
    del box.fail_load["old"]
    assert fetch(fetcher, account)["baseline"]
    assert inbox(fetcher) == []


def test_an_earlier_start_fetches_what_was_before(fetcher, box):
    box.add("1", ("a.pdf", pdf("a")), date=ago(days=20))
    box.add("2", ("b.pdf", pdf("b")), date=ago(days=1))
    account = add(fetcher, since=ago(days=10).isoformat())
    fetch(fetcher, account)
    fetcher.store.save({"id": account, "since": ago(days=25).isoformat()}, fetcher.settings)
    fetch(fetcher, account)
    assert inbox(fetcher) == ["a.pdf", "b.pdf"] and box.read == ["b.pdf", "a.pdf"]


def test_a_mail_in_two_folders_is_fetched_once(fetcher, box):
    box.add("1", ("a.pdf", pdf("a")), message_id="<1@example.com>", folder="INBOX")
    box.add("2", ("a.pdf", pdf("a")), message_id="<1@example.com>", folder="All")
    account = add(fetcher)
    assert fetch(fetcher, account)["fetched"] == 1
    assert box.read == ["a.pdf"]


def test_the_copy_in_another_folder_counts_when_a_rule_skipped_the_first(fetcher, box):
    box.add("1", ("a.pdf", pdf("a")), message_id="<1@example.com>", folder="INBOX")
    box.add("2", ("a.pdf", pdf("a")), message_id="<1@example.com>", folder="Bills")
    account = add(fetcher, default_target=SKIP, rules=[{"target": "scanner", "folder": "Bills"}])
    fetch(fetcher, account)
    assert inbox(fetcher) == ["a.pdf"]


def test_the_same_content_goes_to_an_input_once_across_accounts(fetcher, box):
    box.add("1", ("a.pdf", pdf("same")), ("b.pdf", pdf("same")))
    first, second = add(fetcher), add(fetcher, name="Other")
    third = add(fetcher, name="Third", default_target="paperless")
    assert fetch(fetcher, first)["fetched"] == 1
    assert fetch(fetcher, second)["fetched"] == 0
    assert fetch(fetcher, third)["fetched"] == 1
    assert (inbox(fetcher), inbox(fetcher, "paperless")) == (["a.pdf"], ["a.pdf"])


def test_the_limit_leaves_the_rest_for_the_next_fetches(fetcher, box):
    box.add("1", *((f"{n}.pdf", pdf(str(n))) for n in range(5)), date=ago(days=20))
    box.add("2", ("5.pdf", pdf("5")), date=ago(days=19))
    account = add(fetcher, limit=2)
    counts = []
    for _ in range(4):
        fetch(fetcher, account)
        counts.append(len(inbox(fetcher)))
    assert counts == [2, 4, 6, 6]
    assert box.read == [f"{n}.pdf" for n in range(6)]
    assert box.asked[2] == ago(days=30)  # not moved on while something was left


def test_a_file_that_is_no_pdf_is_noted(fetcher, box):
    box.add("1", ("fake.pdf", b"<html>"), ("real.pdf", pdf("r")))
    box.add("2", ("huge.pdf", pdf("h")), size=300 * 2**20)
    status = fetch(fetcher, add(fetcher))
    assert inbox(fetcher) == ["real.pdf"] and box.read == ["fake.pdf", "real.pdf"]
    assert {(n["name"], n["note"]) for n in status["notes"]} == {("fake.pdf", "not a PDF file"), ("huge.pdf", "larger than 200 MB")}
    assert status["skipped"] == 2


def test_the_mail_text_becomes_a_document(fetcher, box, monkeypatch):
    rendered = []

    def mail_to_pdf(item, body):
        rendered.append(body.text)
        return pdf(f"mail {len(rendered)}")

    monkeypatch.setitem(sys.modules, "scanbutler.mailpdf", SimpleNamespace(mail_to_pdf=mail_to_pdf))
    box.add("1", ("a.pdf", pdf("a")), subject="Re: Bill\r\n 1/2 ../x", date=datetime(2026, 5, 4, 12, tzinfo=timezone.utc))
    account = add(fetcher, whole_mail=True, since="2026-05-01T00:00:00+00:00")
    fetch(fetcher, account)
    fetch(fetcher, account)
    assert inbox(fetcher) == ["2026-05-04 Re Bill 1 2 .. x.pdf", "a.pdf"] and rendered == ["Hello"]


# ---- errors --------------------------------------------------------------


def test_one_bad_attachment_does_not_hold_up_the_others(fetcher, box):
    box.add("1", ("a.pdf", pdf("a")), ("bad.pdf", pdf("b")), ("c.pdf", pdf("c")))
    box.add("2", ("d.pdf", pdf("d")))
    box.fail_read["bad.pdf"] = ItemError("cut off")
    account = add(fetcher)
    for tries in (1, 2):
        status = fetch(fetcher, account)
        assert (status["state"], status["notes"], status["baseline"]) == ("ok", [], False)
        assert inbox(fetcher) == ["a.pdf", "c.pdf", "d.pdf"]
    status = fetch(fetcher, account)
    assert [(n["name"], n["note"]) for n in status["notes"]] == [("bad.pdf", "cut off")] and status["baseline"]
    fetch(fetcher, account)
    assert box.read == ["a.pdf", "bad.pdf", "c.pdf", "d.pdf", "bad.pdf", "bad.pdf"]


def test_an_attachment_that_can_be_read_later_is_not_lost(fetcher, box):
    box.add("1", ("a.pdf", pdf("a")), ("bad.pdf", pdf("b")))
    box.fail_read["bad.pdf"] = ItemError("cut off")
    account = add(fetcher)
    fetch(fetcher, account)
    box.fail_read.clear()
    fetch(fetcher, account)
    assert inbox(fetcher) == ["a.pdf", "bad.pdf"] and box.read.count("a.pdf") == 1


def test_an_error_nobody_foresaw_counts_against_the_item_and_is_not_quoted(fetcher, box, caplog):
    box.add("1", ("a.pdf", pdf("a")))
    box.add("2", ("b.pdf", pdf("b")))
    box.fail_load["1"] = ValueError("password hunter2")
    account = add(fetcher)
    for _ in range(3):
        status = fetch(fetcher, account)
    assert inbox(fetcher) == ["b.pdf"] and status["notes"][0]["note"] == "Can't be read (ValueError)"
    assert "hunter2" not in "".join(str(vars(r)) for r in caplog.records) + str(status)


def test_several_unforeseen_errors_in_a_row_end_the_fetch_but_block_nothing(fetcher, box):
    for n in range(5):
        box.add(str(n), (f"{n}.pdf", pdf(str(n))))
        if n < 4:
            box.fail_load[str(n)] = KeyError("x")
    account = add(fetcher)
    assert fetch(fetcher, account)["state"] == "error" and len(box.loaded) == 3
    for _ in range(6):
        status = fetch(fetcher, account)
    assert inbox(fetcher) == ["4.pdf"] and status["state"] == "ok"


def test_a_lost_connection_counts_against_no_item(fetcher, box):
    box.add("1", ("a.pdf", pdf("a")))
    box.fail_read["a.pdf"] = ConnectionResetError()
    account = add(fetcher)
    for _ in range(5):
        status = fetch(fetcher, account)
        assert "ConnectionResetError" in status["error"]
    box.fail_read.clear()
    fetch(fetcher, account)
    assert inbox(fetcher) == ["a.pdf"]


def test_a_refused_login_pauses_until_someone_acts(fetcher, box, caplog):
    box.fail = AuthFailed("wrong password")
    account = add(fetcher)
    status = fetch(fetcher, account)
    assert (status["state"], status["error"], status["next_fetch"]) == ("paused", "wrong password", None)

    again = restarted(fetcher)  # a restart is no reason to try again
    again.tick()
    assert not again._running and len(box.asked) == 1
    with pytest.raises(Refused, match="paused"):
        again.fetch_now(account)

    box.fail = None
    again.resume(account)
    again.tick()
    wait_until(lambda: len(box.asked) == 2 and not again._running)
    assert again.status()[0]["state"] == "ok"

    box.fail = AuthFailed("wrong password")
    assert fetch(again, account)["state"] == "paused"
    box.fail = None
    again.store.save({"id": account, "secrets": {"password": "right"}}, again.settings)
    again.tick()
    wait_until(lambda: len(box.asked) == 4 and not again._running)
    assert again.status()[0]["state"] == "ok"


def test_an_account_corrected_during_the_refused_login_is_not_paused(fetcher, box):
    account = add(fetcher)
    box.fail = AuthFailed("wrong password")
    box.on_refs = lambda *_: fetcher.store.save({"id": account, "secrets": {"password": "right"}}, fetcher.settings)
    assert fetch(fetcher, account)["state"] == "error"


def test_an_outage_is_logged_once_and_tried_less_often(fetcher, box, caplog):
    caplog.set_level("INFO")
    box.fail = Unavailable("no route")
    account = add(fetcher, interval_minutes=10)
    waits = []
    for _ in range(5):
        fetch(fetcher, account)
        waits.append(round((fetcher._due[account] - time.monotonic()) / 60))
    assert waits == [10, 20, 40, 60, 60]
    assert len([r for r in caplog.records if r.message == "ingress fetch failed"]) == 1
    box.fail = None
    fetch(fetcher, account)
    assert round((fetcher._due[account] - time.monotonic()) / 60) == 10
    assert [r.message for r in caplog.records].count("ingress fetch works again") == 1


def test_the_server_says_how_long_to_wait(fetcher, box):
    box.fail = Unavailable("busy", retry_after=7200)
    account = add(fetcher)
    status = fetch(fetcher, account)
    assert timedelta(minutes=119) < datetime.fromisoformat(status["next_fetch"]) - NOW < timedelta(minutes=125)
    with pytest.raises(Refused, match="asked to wait"):
        fetcher.fetch_now(account)


def test_a_switched_off_input_keeps_the_documents_at_the_source(fetcher, box, both):
    box.add("1", ("a.pdf", pdf("a")))
    account = add(fetcher)
    fetcher.settings = replace(both, profiles=tuple(p for p in both.profiles if p.name != "scanner"))
    assert "switched off" in fetch(fetcher, account)["error"]
    fetcher.settings = both
    fetch(fetcher, account)
    assert inbox(fetcher) == ["a.pdf"]


def test_a_full_disk_loses_nothing(fetcher, box, monkeypatch):
    box.add("1", ("a.pdf", pdf("a")))
    account = add(fetcher)
    with monkeypatch.context() as patch:
        patch.setattr(deliver_module, "MIN_FREE", 2**62)
        for _ in range(4):
            assert "No space left" in fetch(fetcher, account)["error"]
    assert fetch(fetcher, account)["error"] == ""
    assert inbox(fetcher) == ["a.pdf"]


def test_a_rename_that_fails_is_made_up_for_by_the_next_fetch(fetcher, box, monkeypatch):
    box.add("1", ("a.pdf", pdf("a")))
    account = add(fetcher)

    def fails(*_):
        raise OSError(errno.EIO, "Input/output error")

    with monkeypatch.context() as patch:
        patch.setattr(deliver_module.os, "link", fails)
        patch.setattr(deliver_module.Path, "replace", fails)
        assert "Input/output" in fetch(fetcher, account)["error"]
        assert "Input/output" in fetch(fetcher, account)["error"]
    assert fetch(fetcher, account)["fetched"] == 1
    assert inbox(fetcher) == ["a.pdf"] and box.read == ["a.pdf"]


# ---- crashes -------------------------------------------------------------


CRASHES = ["before the journal", "after the journal", "after the link", "after the rename", "before the item is recorded"]


# One gap stays: linked, then processed and deleted by the watcher before the hidden
# name went. Both names go within one step, so only a crash right there could tell.
@pytest.mark.parametrize(("where", "consumed"), [(w, c) for w in CRASHES for c in (False, True) if (w, c) != ("after the link", True)])
def test_a_crash_at_any_point_delivers_every_document_once(fetcher, box, monkeypatch, where, consumed):
    box.add("1", ("a.pdf", pdf("a")), ("b.pdf", pdf("b")), message_id="<1@example.com>")
    account = add(fetcher)
    real_journal, state = fetcher.state.journal, fetcher.state

    def crash(*_, **__):
        raise Crash

    with monkeypatch.context() as patch:
        if where == "before the journal":
            patch.setattr(state, "journal", crash)
            patch.setattr(deliver_module.Path, "unlink", crash)  # a killed process tidies nothing
        elif where == "after the journal":
            patch.setattr(state, "journal", lambda pending: (real_journal(pending), crash()))
        elif where == "after the link":
            patch.setattr(deliver_module.Path, "unlink", crash)
        elif where == "after the rename":
            patch.setattr(state, "arrived", crash)
        else:
            patch.setattr(state, "settle", crash)
        entry = fetcher.store.entries()[0]
        with pytest.raises(Crash):
            fetcher._fetch(*entry)
    visible = [name for name in inbox(fetcher) if not name.startswith(".")]
    taken = []
    if consumed:  # the watcher was faster than the restart
        for name in visible:
            (fetcher.settings.profile("scanner").inbox / name).unlink()
        taken = visible

    again = restarted(fetcher)
    fetch(again, account)
    fetch(again, account)

    assert sorted(taken + [name for name in inbox(again) if not name.startswith(".")]) == ["a.pdf", "b.pdf"]
    assert again.status()[0]["fetched"] == 2 and again.state.pending() == []
    if where != "before the journal":  # there a day-old hidden file is removed later
        assert not [name for name in inbox(again) if name.startswith(".")]


def test_a_stop_ends_the_fetch_between_documents(fetcher, box):
    box.add("1", ("a.pdf", pdf("a")))
    box.add("2", ("b.pdf", pdf("b")))
    account = add(fetcher)
    real = fetcher.put
    fetcher.put = lambda *a: (real(*a), fetcher.stop.set())[0]
    fetch(fetcher, account)
    assert inbox(fetcher) == ["a.pdf"]
    fetch(restarted(fetcher), account)
    assert inbox(fetcher) == ["a.pdf", "b.pdf"]


def test_a_damaged_record_does_not_fetch_everything_again(fetcher, box):
    box.add("1", ("a.pdf", pdf("a")))
    account = add(fetcher)
    fetch(fetcher, account)
    fetcher.state.close()
    fetcher.state.path.write_bytes(b"garbage" * 1000)
    (fetcher.settings.profile("scanner").inbox / "a.pdf").unlink()

    again = restarted(fetcher)
    with pytest.raises(module.StateLost):
        again.tick()
    again.tick()
    wait_until(lambda: len(box.asked) == 2 and not again._running)
    assert inbox(again) == []
    box.add("2", ("b.pdf", pdf("b")), date=datetime.now(timezone.utc) + timedelta(seconds=2))
    fetch(again, account)
    assert inbox(again) == ["b.pdf"]


# ---- accounts that change ------------------------------------------------


def test_a_deleted_account_is_forgotten_and_stops_its_fetch(fetcher, box):
    box.add("1", ("a.pdf", pdf("a")))
    box.add("2", ("b.pdf", pdf("b")))
    account = add(fetcher)
    real = fetcher.put
    fetcher.put = lambda *a: (real(*a), fetcher.store.delete(account))[0]
    entry = fetcher.store.entries()[0]
    fetcher._work(*entry)
    assert inbox(fetcher) == ["a.pdf"]
    fetcher.tick()
    assert fetcher.state.ids() == [] and fetcher.status() == []


def test_an_unreadable_or_missing_account_file_forgets_nothing(fetcher, box):
    account = add(fetcher)
    fetch(fetcher, account)
    good = fetcher.store.path.read_text()
    for spoil in (lambda: fetcher.store.path.write_text("{"), fetcher.store.path.unlink):
        spoil()
        again = restarted(fetcher)
        again.tick()
        assert again.state.ids() == [account]
        fetcher.store.path.write_text(good)


def test_a_renewed_token_is_stored(fetcher, box):
    account = add(fetcher)
    box.on_refs = lambda _, save: (save("refresh_token", "one"), save("refresh_token", "two"))
    fetch(fetcher, account)
    assert fetcher.store.get(account).secrets == {"password": "p", "refresh_token": "two"}


# ---- the schedule --------------------------------------------------------


def test_a_slow_account_holds_up_no_other_and_runs_once(fetcher, box):
    release, waiting = threading.Event(), []

    def slow(account, _):
        if account.name == "Slow":
            waiting.append(1)
            release.wait(5)

    box.on_refs = slow
    add(fetcher, name="Slow")
    add(fetcher, name="Fast")
    thread = threading.Thread(target=fetcher.run, daemon=True)
    thread.start()
    try:
        wait_until(lambda: [row["state"] for row in fetcher.status()] == ["fetching", "ok"])
        fetcher.fetch_now(fetcher.status()[0]["id"])
        fetcher.fetch_now(fetcher.status()[1]["id"])
        wait_until(lambda: len(box.asked) == 3)
        assert len(waiting) == 1
    finally:
        release.set()
        fetcher.stop.set()
        thread.join(5)
    assert not thread.is_alive()


def test_a_restart_keeps_the_rhythm(fetcher, box):
    account = add(fetcher, interval_minutes=60)
    fetch(fetcher, account)
    again = restarted(fetcher)
    again.tick()
    assert not again._running and 3500 < again._due[account] - time.monotonic() <= 3600


def test_accounts_that_are_off_are_left_alone(fetcher, box):
    account = add(fetcher, enabled=False)
    fetcher.tick()
    assert box.asked == [] and fetcher.status()[0]["state"] == "off"
    with pytest.raises(Refused, match="off"):
        fetcher.fetch_now(account)
    with pytest.raises(Refused, match="exist"):
        fetcher.fetch_now("0" * 16)


def test_the_loop_survives_every_error(fetcher, box, monkeypatch, caplog):
    monkeypatch.setattr(module, "CHECK_SECONDS", 0)
    ticks = []

    def broken():
        ticks.append(1)
        raise RuntimeError("secret text")

    monkeypatch.setattr(fetcher, "tick", broken)
    thread = threading.Thread(target=fetcher.run, daemon=True)
    thread.start()
    wait_until(lambda: len(ticks) > 5)
    assert thread.is_alive()
    fetcher.stop.set()
    thread.join(2)
    failures = [r for r in caplog.records if r.message == "ingress check failed, trying again"]
    assert len(failures) == 1 and failures[0].error == "RuntimeError"


def test_without_accounts_nothing_is_written(fetcher, both):
    fetcher.tick()
    assert not (both.work_dir / "ingress").exists()


# ---- test and preview ----------------------------------------------------


def candidate(**changes) -> dict:
    return {"kind": "imap", "settings": {"server": "s", "user": "u"}, "secrets": {"password": "p"}, "default_target": "scanner", **changes}


def test_the_connection_test_lists_the_folders(fetcher, box):
    assert fetcher.test(candidate()) == ["INBOX", "Bills"]
    box.fail = AuthFailed("wrong password")
    with pytest.raises(AuthFailed):
        fetcher.test(candidate())
    box.fail = ValueError("password p")
    with pytest.raises(SourceError, match=r"^Unexpected error \(ValueError\)"):
        fetcher.test(candidate())
    assert box.closed == 3 and fetcher.store.accounts() == []


def test_the_preview_shows_where_everything_would_go(fetcher, box):
    box.add("1", ("old.pdf", pdf("o")), date=ago(days=40))
    box.add("2", ("bill.pdf", pdf("b")), ("AGB.pdf", pdf("t")), ("x.png", b""), date=ago(days=3), subject="A\r\nB")
    box.add("3", ("c.pdf", pdf("c")), date=ago(days=1))
    box.add("4", ("broken.pdf", pdf("d")), date=ago(days=2))
    box.fail_load["4"] = ItemError("cut off")
    rows = fetcher.preview(candidate(whole_mail=True, rules=[{"target": "paperless", "filename": "bill"}]))

    assert [(r["file"], r["target"]) for r in rows] == [
        ("c.pdf", "scanner"),
        (f"{(NOW - timedelta(days=1)).astimezone():%Y-%m-%d} Your order.pdf", "scanner"),
        ("", SKIP),
        ("bill.pdf", "paperless"),
        ("AGB.pdf", SKIP),
        (f"{(NOW - timedelta(days=3)).astimezone():%Y-%m-%d} A B.pdf", "scanner"),
    ]
    assert rows[3] == {
        "date": ago(days=3).isoformat(), "sender": "Shop <shop@example.com>", "subject": "A B", "folder": "INBOX", "file": "bill.pdf",
        "size": len(pdf("b")), "target": "paperless", "reason": "rule 1", "already_fetched": False, "before_start": True,
    }  # fmt: skip
    assert "cut off" in rows[2]["reason"] and "agb" in rows[4]["reason"]
    assert box.read == [] and inbox(fetcher) == [] and fetcher.store.accounts() == []


def test_the_preview_of_a_saved_account_knows_what_was_fetched(fetcher, box):
    box.add("1", ("a.pdf", pdf("a")), date=ago(days=50))
    account = add(fetcher, since=ago(days=60).isoformat())
    fetch(fetcher, account)
    box.add("2", ("b.pdf", pdf("b")))
    rows = fetcher.preview({"id": account})
    assert [(r["file"], r["already_fetched"], r["before_start"]) for r in rows] == [("b.pdf", False, False), ("a.pdf", True, False)]
    fetch(fetcher, account)
    assert inbox(fetcher) == ["a.pdf", "b.pdf"]  # the preview recorded nothing


@pytest.mark.parametrize("dated", [True, False])
def test_the_preview_is_limited_to_the_newest(fetcher, box, dated):
    box.dated = dated
    for n in range(600):
        box.add(str(n), (f"{n}.pdf", b""), date=ago(minutes=600 - n))
    rows = fetcher.preview(candidate(), limit=5)
    assert [r["file"] for r in rows] == [f"{n}.pdf" for n in range(599, 594, -1)]
    assert len(box.loaded) == 5


def test_the_preview_ends_in_time(fetcher, box, monkeypatch):
    monkeypatch.setattr(module, "PREVIEW_SECONDS", -1)
    for n in range(50):
        box.add(str(n), (f"{n}.pdf", b""))
    assert len(fetcher.preview(candidate())) == 1


# ---- hostile items -------------------------------------------------------


def test_hostile_values_block_nothing(fetcher, box):
    box.add("\udcff" * 10, ("\udcff\x00../a.pdf", pdf("a")), subject="\udcff\x00" * 5000, sender="\udcff", folder="\udcff")
    box.add("k" * 5000, ("b.pdf", pdf("b")), date=ago(days=1))
    account = add(fetcher)
    status = fetch(fetcher, account)
    assert status["fetched"] == 2 and not status["error"] and len(inbox(fetcher)) == 2
    fetch(fetcher, account)
    assert status["fetched"] == 2 and len(box.loaded) == 2


def test_an_impossible_date_blocks_nothing(fetcher, box, monkeypatch):
    monkeypatch.setitem(sys.modules, "scanbutler.mailpdf", SimpleNamespace(mail_to_pdf=lambda item, body: pdf("m")))
    box.dated = False
    box.add("1", ("a.pdf", pdf("a")), date=datetime.max)
    account = add(fetcher, whole_mail=True)
    assert fetch(fetcher, account)["fetched"] == 2
    assert len(fetcher.preview({"id": account})) == 2


# ---- the service ---------------------------------------------------------


def test_the_service_runs_the_fetcher(both, box, monkeypatch, tmp_path):
    from scanbutler import watcher

    from .conftest import FakeBackend

    monkeypatch.setattr(watcher, "HEARTBEAT", tmp_path / "heartbeat")
    monkeypatch.setattr(watcher, "HEARTBEAT_SECONDS", 0.05)
    monkeypatch.setattr(watcher.signal, "signal", lambda *a: None)
    release = threading.Event()
    monkeypatch.setattr(watcher.InboxWatcher, "run", lambda self: release.wait(10))
    box.add("1", ("a.pdf", pdf("a")))
    setup = Fetcher.create(both, threading.Event())
    add(setup)
    service = threading.Thread(target=watcher.run_all, args=(both, FakeBackend([])), daemon=True)
    service.start()
    try:
        wait_until(lambda: inbox(setup) == ["a.pdf"])
        assert service.is_alive()
    finally:
        release.set()
        service.join(5)
    assert not service.is_alive()
