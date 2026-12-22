"""Originals: a scan that changes while it is worked on, and one that can't be moved."""

from __future__ import annotations

import errno
import json
import os
import shutil
import threading
from dataclasses import replace
from pathlib import PurePosixPath

import pytest

from scanbutler import watcher as watcher_module
from scanbutler.config import Settings
from scanbutler.pipeline import LEDGER, work_dir_for
from scanbutler.watcher import InboxWatcher

from .conftest import FakeBackend, make_pdf
from .test_paperless import FakePaperless, paperless_settings, watcher_for  # noqa: F401 - a fixture


def scanner_watcher(settings, monkeypatch, process):
    profile = settings.profile("scanner")
    profile.inbox.mkdir(parents=True)
    monkeypatch.setattr(watcher_module, "process_stack", process)
    return InboxWatcher(settings, profile, FakeBackend([]), threading.Event()), profile


def test_a_new_scan_under_the_same_name_is_processed_too(settings, monkeypatch):
    seen = []

    def process(path, *_):
        seen.append(path.read_bytes())
        if len(seen) == 1:  # the scanner writes its next file meanwhile, under the same name
            make_pdf(path, 2)

    watcher, profile = scanner_watcher(settings, monkeypatch, process)
    make_pdf(profile.inbox / "scan.pdf", 1)

    watcher.poll_once()
    second = (profile.inbox / "scan.pdf").read_bytes()  # not archived as if it were done
    assert not profile.archive.exists() or not any(profile.archive.iterdir())

    watcher.poll_once()
    assert seen[1] == second
    assert (profile.archive / "scan.pdf").read_bytes() == second
    assert not any(profile.inbox.iterdir())


def test_a_new_scan_under_the_same_name_is_uploaded_too(paperless_settings):  # noqa: F811
    client = FakePaperless()
    watcher, profile, _ = watcher_for(paperless_settings, client)
    path = profile.inbox / "scan.pdf"
    make_pdf(path, 1)
    wait = client.wait

    def wait_and_scan(*args):
        if len(client.uploads) == 1:
            make_pdf(path, 2)
        return wait(*args)

    client.wait = wait_and_scan
    watcher.poll_once()
    assert path.exists()
    watcher.poll_once()

    assert client.page_counts == [1, 2]
    assert (profile.archive / "scan.pdf").exists() and not path.exists()


@pytest.fixture
def undeletable(monkeypatch):
    """Files in an inbox can be read but not removed, as on a share with the wrong permissions."""
    state = {"on": True}
    real_rename, real_unlink = os.rename, os.unlink

    def denied(path):
        return state["on"] and "inbox" in os.fspath(path).split(os.sep)

    def rename(src, dst, **kwargs):
        if denied(src):
            raise PermissionError(errno.EACCES, "Permission denied", str(src))
        return real_rename(src, dst, **kwargs)

    def unlink(path, **kwargs):
        if denied(path):
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return real_unlink(path, **kwargs)

    monkeypatch.setattr(shutil.os, "rename", rename)
    monkeypatch.setattr(shutil.os, "unlink", unlink)
    return state


def test_a_file_that_cant_be_removed_is_processed_once(settings, monkeypatch, undeletable, caplog):
    calls = []
    watcher, profile = scanner_watcher(settings, monkeypatch, lambda path, *_: calls.append(path.name))
    now = [1000.0]
    monkeypatch.setattr(watcher_module.time, "monotonic", lambda: now[0])
    make_pdf(profile.inbox / "scan.pdf", 1)
    original = (profile.inbox / "scan.pdf").read_bytes()

    for _ in range(40):
        watcher.poll_once()
        now[0] += 30

    assert calls == ["scan.pdf"]
    assert (profile.inbox / "scan.pdf").read_bytes() == original
    assert not any(profile.archive.iterdir())  # no copy per round, which would fill the disk
    assert len([r for r in caplog.records if r.getMessage() == "file can't be moved out of the inbox"]) == 1

    # The permissions are fixed: it is moved without being processed again.
    undeletable["on"] = False
    now[0] += watcher_module.MOVE_RETRY_SECONDS
    watcher.poll_once()
    assert calls == ["scan.pdf"]
    assert (profile.archive / "scan.pdf").read_bytes() == original
    assert not any(profile.inbox.iterdir())


def test_another_scan_under_the_name_of_one_that_cant_be_moved_is_processed(settings, monkeypatch, undeletable):
    calls = []
    watcher, profile = scanner_watcher(settings, monkeypatch, lambda path, *_: calls.append(path.read_bytes()))
    make_pdf(profile.inbox / "scan.pdf", 1)
    watcher.poll_once()
    make_pdf(profile.inbox / "scan.pdf", 2)
    watcher.poll_once()
    assert len(calls) == 2 and calls[0] != calls[1]


def test_a_failing_file_that_cant_be_removed_gets_its_error_note_later(settings, monkeypatch, undeletable):
    calls = []

    def process(path, *_):
        calls.append(path.name)
        raise RuntimeError("damaged")

    watcher, profile = scanner_watcher(settings, monkeypatch, process)
    make_pdf(profile.inbox / "scan.pdf", 1)
    watcher.poll_once()
    watcher.poll_once()
    assert calls == ["scan.pdf"] and not any(profile.failed.iterdir())

    undeletable["on"] = False
    monkeypatch.setattr(watcher_module, "MOVE_RETRY_SECONDS", 0)
    watcher._unmoved[profile.inbox / "scan.pdf"].retry_at = 0
    watcher.poll_once()
    assert (profile.failed / "scan.pdf").exists()
    assert "damaged" in (profile.failed / "scan.pdf.error.txt").read_text(encoding="utf-8")


def test_an_uploaded_file_that_cant_be_removed_is_not_uploaded_again(paperless_settings, undeletable):  # noqa: F811
    client = FakePaperless()
    watcher, profile, _ = watcher_for(paperless_settings, client)
    make_pdf(profile.inbox / "a.pdf", 1)
    watcher.poll_once()
    watcher.poll_once()
    assert len(client.uploads) == 1 and (profile.inbox / "a.pdf").exists()

    undeletable["on"] = False
    watcher._unmoved[profile.inbox / "a.pdf"].retry_at = 0
    watcher.poll_once()
    assert len(client.uploads) == 1 and (profile.archive / "a.pdf").exists()
    ledger = json.loads((paperless_settings.work_dir / profile.name / LEDGER).read_text(encoding="utf-8"))
    assert not any("pending_archive" in entry for entry in ledger.values())


LONG = "ä" * 125 + "x"  # 251 bytes: with ".pdf" the longest name most file systems take


@pytest.mark.parametrize("name", ["scanner", "paperless"])
def test_a_very_long_file_name_is_processed(paperless_settings, monkeypatch, name):  # noqa: F811
    monkeypatch.setenv("SCANNER_NAMING", "off")
    monkeypatch.setenv("OCRMYPDF_ENABLED", "true")
    settings = replace(Settings.from_env(), ocrmypdf_enabled=False)
    profile = settings.profile(name)
    profile.inbox.mkdir(parents=True)
    make_pdf(profile.inbox / f"{LONG}.pdf", 1)
    client = FakePaperless()

    InboxWatcher(settings, profile, FakeBackend([]), threading.Event(), paperless=client).poll_once()

    assert not list(profile.failed.rglob("*"))
    [archived] = profile.archive.iterdir()
    assert archived.name.startswith("ä" * 100) and archived.suffix == ".pdf"


def test_a_very_long_file_name_that_fails_gets_its_error_note(settings, monkeypatch):
    def process(path, *_):
        raise RuntimeError("damaged")

    watcher, profile = scanner_watcher(settings, monkeypatch, process)
    for _ in range(2):  # the second one gets " (2)" on top
        make_pdf(profile.inbox / f"{LONG}.pdf", 1)
        watcher.poll_once()

    names = sorted(p.name for p in profile.failed.iterdir())
    pdfs = [n for n in names if n.endswith(".pdf")]
    assert len(pdfs) == 2 and not any(profile.inbox.iterdir())
    assert names == sorted([*pdfs, *(n + ".error.txt" for n in pdfs)])


def test_a_work_folder_keeps_its_name_unless_it_is_too_long(settings, tmp_path):
    profile = settings.profile("scanner")
    fits = work_dir_for(settings, profile, PurePosixPath("."), tmp_path / ("a" * 246 + ".pdf"), "0123456789")
    assert fits.name == "a" * 246 + "-01234567"  # as before: its cache is found again
    long = work_dir_for(settings, profile, PurePosixPath("."), tmp_path / f"{LONG}.pdf", "0123456789")
    assert len(os.fsencode(long.name)) <= 255 and long.name.endswith("-01234567")
