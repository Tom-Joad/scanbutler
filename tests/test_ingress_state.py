from __future__ import annotations

import stat
from pathlib import Path

import pytest

from scanbutler.ingress.state import DONE, FAILED, NO_PDF, OLD, SKIPPED, Pending, State, StateLost

from .fake_ingress import NOW, ago

A, B = "a" * 16, "b" * 16


@pytest.fixture
def state(tmp_path) -> State:
    return State(tmp_path / "ingress" / "state.sqlite3")


def begin(state, since=None, address="x", folders="[]", account=A):
    return state.begin(account, since or ago(days=30), address, folders)


def test_the_file_is_private_and_uses_no_wal(state):
    begin(state)
    assert stat.S_IMODE(state.path.stat().st_mode) == 0o600
    assert state._db.execute("PRAGMA journal_mode").fetchone()[0] == "delete"


def test_every_fetch_starts_at_the_start_date(state):
    since = ago(days=30)
    assert (begin(state).start, begin(state).baseline) == (since, False)
    state.succeeded(A, complete=False)
    assert (begin(state).start, begin(state).baseline) == (since, False)
    state.succeeded(A, complete=True)
    assert (begin(state).start, begin(state).baseline) == (since, True)
    assert begin(state, ago(days=1)).start == ago(days=1)  # a later start counts


def test_mails_without_a_pdf_do_not_push_out_failures(state):
    state.settle(A, "bad", FAILED, name="bad.pdf", note="cut off")
    for number in range(30):
        state.settle(A, str(number), SKIPPED, name="Hello", note=NO_PDF)
    notes = state.status(A)["notes"]
    assert (len(notes), notes[0]["name"], notes[1]["note"]) == (20, "bad.pdf", NO_PDF)


@pytest.mark.parametrize(
    ("change", "left"),
    [({"since": ago(days=60)}, ["done"]), ({"folders": '["a"]'}, ["done"]), ({"address": "y"}, []), ({"since": ago(days=2)}, ["done", "failed", "old", "skipped"])],
)
def test_what_a_change_of_the_account_makes_new_again(state, change, left):
    begin(state)
    for outcome in (DONE, OLD, SKIPPED, FAILED):
        state.settle(A, outcome, outcome)
    state.succeeded(A, complete=True)

    progress = begin(state, **change)

    assert [key for key in ("done", "failed", "old", "skipped") if state.known(A, key)] == left
    assert progress.baseline is (len(left) == 4)
    if len(left) < 4:
        assert progress.start == change.get("since", ago(days=30))


def test_only_a_delivered_mail_counts_in_its_other_folders(state):
    state.settle(A, "1", SKIPPED, "mid")
    assert not state.delivered(A, "2", "mid")
    state.settle(A, "3", DONE, "mid")
    assert state.delivered(A, "2", "mid") and not state.delivered(B, "2", "mid")
    state.settle(A, "4", DONE, "")
    assert not state.delivered(A, "5", "")


def test_forget_removes_everything_of_one_account(state, tmp_path):
    tmp = tmp_path / ".ingress-x.tmp"
    tmp.write_text("x")
    for account in (A, B):
        begin(state, account=account)
        state.settle(account, "1", DONE)
        state.failed(account, "2")
        state.arrived(Pending(Path("/t"), Path("/p"), account, "3", "p", "scanner", account))
    state.journal(Pending(tmp, tmp_path / "a.pdf", A, "4", "p", "scanner", "c"))

    state.forget(A)

    assert state.ids() == [B] and not tmp.exists() and state.pending() == []
    assert not state.known(A, "1") and state.known(B, "1")
    assert not state.has_content("scanner", A) and state.has_content("scanner", B)
    assert state.parts(A, "3") == set() and state.parts(B, "3") == {"p"}
    assert state.failed(A, "2") == 1 and state.failed(B, "2") == 2


def damage(state):
    state.close()
    state.path.write_bytes(b"garbage" * 1000)


def test_a_damaged_database_starts_anew_from_now(state, caplog):
    begin(state)
    state.settle(A, "1", DONE)
    damage(state)

    with pytest.raises(StateLost):
        state.known(A, "1")
    assert state.epoch == 1
    assert [p.name for p in state.path.parent.glob("*.broken-*")]
    assert any(r.levelname == "ERROR" for r in caplog.records)
    # Not before it is known which accounts were there: they'd be fetched from their start.
    with pytest.raises(StateLost):
        begin(state)

    again = State(state.path)  # also after a restart in between
    again.stopped(A, "the connection was lost")  # a fetch that was still running
    again.claim_reset([A])
    assert begin(again).start >= NOW
    assert begin(again, account=B).start == ago(days=30)  # one set up later
    assert begin(again, ago(days=60)).start == ago(days=60)  # asked for by the user
    again.claim_reset([A, B])
    assert begin(again, account=B).start == ago(days=30)


def test_damage_inside_the_file_is_noticed_at_the_start(state):
    begin(state)
    for n in range(2000):
        state.settle(A, f"key-{n}", DONE, f"mid-{n}")
    state.close()
    data = bytearray(state.path.read_bytes())
    data[8192:40960] = b"\xff" * 32768
    state.path.write_bytes(data)
    with pytest.raises(StateLost):
        state.known(A, "key-1")


def test_a_locked_database_is_not_a_damaged_one(state, monkeypatch):
    import sqlite3

    begin(state)
    state.close()
    other = sqlite3.connect(state.path)
    other.execute("BEGIN EXCLUSIVE")
    real = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: real(*a, **{**k, "timeout": 0.05}))
    with pytest.raises(sqlite3.OperationalError):
        state.known(A, "1")
    other.rollback()
    assert state.epoch == 0 and state.ids() == [A]
