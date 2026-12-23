from __future__ import annotations

import errno
import os

import pytest

from scanbutler.ingress import deliver as module
from scanbutler.ingress.deliver import NotPdf, active_targets, clean_leftovers, deliver, finish

from .fake_ingress import pdf

DATA = pdf("one")


class Crash(BaseException):
    """The process ends here."""


@pytest.fixture
def inbox(settings):
    return settings.profile("scanner").inbox


def files(folder) -> list[str]:
    return sorted(os.listdir(folder))


@pytest.fixture(params=["links", "no links"])
def share(request, monkeypatch):
    if request.param == "no links":

        def refused(*_, **__):
            raise OSError(errno.EPERM, "Operation not permitted")

        monkeypatch.setattr(module.os, "link", refused)
    return request.param


@pytest.mark.parametrize(
    ("name", "stored"),
    [
        ("Bill.pdf", "Bill.pdf"),
        ("Bill.PDF", "Bill.pdf"),
        ("Bill", "Bill.pdf"),
        ("Bill.exe", "Bill.exe.pdf"),
        ("../../etc/passwd", "etc passwd.pdf"),
        ("..\\x.pdf", "x.pdf"),
        ("/abs/x.pdf", "abs x.pdf"),
        (".hidden.pdf", "hidden.pdf"),
        ("..", "Document.pdf"),
        ("", "Document.pdf"),
        (".pdf", "Document.pdf"),
        ("CON.pdf", "_CON.pdf"),
        ("nul.txt.pdf", "_nul.txt.pdf"),
        ("a\x00b\r\nc\x7f\x85.pdf", "ab c.pdf"),
        ("in\u202efdp.exe", "infdp.exe.pdf"),
        ("caf\udce9.pdf", "caf.pdf"),
        ("ä" * 300 + ".pdf", "ä" * 100 + ".pdf"),
    ],
)
def test_a_hostile_name_is_made_safe(settings, inbox, name, stored):
    path = deliver(settings, "scanner", name, DATA)
    assert path == inbox / stored
    assert files(inbox) == [stored] and path.read_bytes() == DATA


def test_no_file_is_ever_replaced(settings, inbox, share):
    inbox.mkdir(parents=True)
    (inbox / "a.pdf").write_text("other")
    (inbox / "a (2).pdf").symlink_to(inbox / "gone")
    assert deliver(settings, "scanner", "a.pdf", DATA).name == "a (3).pdf"
    assert (inbox / "a.pdf").read_text() == "other"
    assert files(inbox) == ["a (2).pdf", "a (3).pdf", "a.pdf"]


def test_a_name_taken_at_the_last_moment_is_left_alone(settings, inbox, share):
    def journal(tmp, path):
        if path.name == "a.pdf":
            path.write_text("scanner")

    assert deliver(settings, "scanner", "a.pdf", DATA, journal).name == "a (2).pdf"
    assert (inbox / "a.pdf").read_text() == "scanner"


def test_a_file_is_copied(settings, tmp_path, share):
    source = tmp_path / "upload"
    source.write_bytes(DATA)
    assert deliver(settings, "scanner", "a.pdf", source).read_bytes() == DATA
    assert source.exists()


def test_only_pdfs_and_active_inputs(settings, inbox, tmp_path):
    with pytest.raises(NotPdf):
        deliver(settings, "scanner", "a.pdf", b"MZ" + b"\0" * 1024 + DATA)
    (tmp_path / "x").write_bytes(b"<html>")
    with pytest.raises(NotPdf):
        deliver(settings, "scanner", "a.pdf", tmp_path / "x")
    assert deliver(settings, "scanner", "junk.pdf", b"\r\n" * 100 + DATA)
    for target in ("paperless", "stacks", "../x"):
        with pytest.raises(ValueError, match="not switched on"):
            deliver(settings, target, "a.pdf", DATA)
    assert active_targets(settings) == ["scanner"]
    assert files(inbox) == ["junk.pdf"]


def test_a_full_disk_leaves_nothing_behind(settings, inbox, monkeypatch):
    monkeypatch.setattr(module, "MIN_FREE", 2**62)
    with pytest.raises(OSError) as full:
        deliver(settings, "scanner", "a.pdf", DATA)
    assert full.value.errno == errno.ENOSPC
    monkeypatch.setattr(module, "MIN_FREE", 0)

    def fails(*_):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(module.os, "fsync", fails)
    with pytest.raises(OSError):
        deliver(settings, "scanner", "a.pdf", DATA)
    assert files(inbox) == []


# ---- a delivery that was cut off -----------------------------------------


def cut_off(settings, monkeypatch, where: str, name: str = "a.pdf"):
    """Deliver and crash at `where`; returns the journal's last entry."""
    entries = []

    def crash(*_, **__):
        raise Crash

    with monkeypatch.context() as patch:
        if where == "journaled":
            journal = lambda *entry: (entries.append(entry), crash())  # noqa: E731
        else:
            journal = lambda *entry: entries.append(entry)  # noqa: E731
        if where == "linked":
            patch.setattr(module.Path, "unlink", crash)
        if where == "reserved":
            patch.setattr(module.os, "link", lambda *_: (_ for _ in ()).throw(OSError(errno.EPERM, "no")))
            patch.setattr(module.Path, "replace", crash)
            patch.setattr(module.Path, "unlink", lambda *_, **__: None)
        if where == "renamed":
            patch.setattr(module, "_sync_folder", lambda *_: crash() if entries else None)
        with pytest.raises(Crash):
            deliver(settings, "scanner", name, DATA, journal)
    return entries


@pytest.mark.parametrize(
    ("where", "consumed"), [("journaled", False), ("linked", False), ("reserved", False), ("renamed", False), ("linked", True), ("renamed", True)]
)
def test_a_cut_off_delivery_is_completed_once(settings, inbox, monkeypatch, where, consumed):
    entries = cut_off(settings, monkeypatch, where)
    (tmp, path), = entries  # fmt: skip
    if consumed:  # the watcher took it before the restart
        path.rename(inbox.parent / "taken.pdf")

    done = finish(tmp, path, lambda *entry: entries.append(entry))

    assert done == path
    assert files(inbox) == ([] if consumed else ["a.pdf"])
    if not consumed:
        assert path.read_bytes() == DATA


def test_completing_takes_another_name_when_the_first_is_gone_to_someone_else(settings, inbox, monkeypatch, share):
    entries = cut_off(settings, monkeypatch, "journaled")
    (inbox / "a.pdf").write_text("scanner")
    done = finish(*entries[0], lambda *entry: entries.append(entry))
    assert done == inbox / "a (2).pdf" and entries[-1][1] == done
    assert (inbox / "a.pdf").read_text() == "scanner"
    assert files(inbox) == ["a (2).pdf", "a.pdf"]


def test_without_the_inbox_nothing_is_decided(settings, inbox, monkeypatch):
    entries = cut_off(settings, monkeypatch, "journaled")
    inbox.rename(inbox.with_name("away"))
    with pytest.raises(OSError):
        finish(*entries[0], lambda *_: None)


def test_leftovers_go_after_a_day_unless_journaled(settings, inbox):
    inbox.mkdir(parents=True)
    old, kept, fresh, foreign = (inbox / name for name in (".ingress-1.tmp", ".ingress-2.tmp", ".ingress-3.tmp", ".other"))
    for path in (old, kept, fresh, foreign):
        path.write_text("x")
        if path != fresh:
            os.utime(path, (0, 0))
    clean_leftovers(settings, {kept})
    assert files(inbox) == [".ingress-2.tmp", ".ingress-3.tmp", ".other"]
