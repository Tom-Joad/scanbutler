"""File names that aren't UTF-8, copied from an old system."""

from __future__ import annotations

import json
import logging
import os
import threading

from scanbutler import web
from scanbutler.logging_setup import JsonFormatter
from scanbutler.watcher import InboxWatcher

from .conftest import FakeBackend, make_pdf

NAME = os.fsdecode(b"M\xfcller.pdf")


def test_the_status_page_shows_a_failed_file_whose_name_is_not_utf8(settings):
    profile = settings.profile("scanner")
    profile.failed.mkdir(parents=True)
    (profile.failed / f"{NAME}.error.txt").write_text("RuntimeError: damaged\n\ntraceback", encoding="utf-8")

    [error] = web.recent_errors(settings.profiles)

    json.dumps(error, ensure_ascii=False).encode("utf-8")  # as the answer is sent
    assert error["file"] == "M?ller.pdf" and error["message"] == "RuntimeError: damaged"


def test_a_file_whose_name_is_not_utf8_fails_with_a_note(settings, monkeypatch):
    profile = settings.profile("scanner")
    profile.inbox.mkdir(parents=True)
    make_pdf(profile.inbox / "plain.pdf", 1)
    (profile.inbox / "plain.pdf").rename(profile.inbox / NAME)

    def process(path, *_):
        raise RuntimeError(f"can't read {path}")

    monkeypatch.setattr("scanbutler.watcher.process_stack", process)
    InboxWatcher(settings, profile, FakeBackend([]), threading.Event()).poll_once()

    assert (profile.failed / NAME).exists()
    assert "M?ller.pdf" in (profile.failed / f"{NAME}.error.txt").read_text(encoding="utf-8")


def test_a_log_line_with_such_a_name_can_be_written():
    record = logging.makeLogRecord({"msg": "stack failed", "levelname": "ERROR", "source": NAME})
    line = JsonFormatter().format(record)
    line.encode("utf-8")
    assert json.loads(line)["source"] == "M?ller.pdf"
