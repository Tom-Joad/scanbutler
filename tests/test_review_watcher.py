from __future__ import annotations

import threading

import pytest

from scanbutler import watcher
from scanbutler.paperless import PaperlessUnavailable
from scanbutler.pause import PauseGate, PauseGates
from scanbutler.pipeline import AlreadyInProgress
from scanbutler.watcher import InboxWatcher

from .conftest import FakeBackend, make_pdf
from .test_watcher_threads import wait_until


def _in_progress(path):
    raise AlreadyInProgress("an identical file is being uploaded right now")


def _paperless_down(path):
    raise PaperlessUnavailable("connection refused")


def _changed(path):
    # The scanner was still writing: the file grows while it is being read.
    with path.open("ab") as handle:
        handle.write(b"\n% more")
    raise RuntimeError("truncated PDF")


@pytest.mark.parametrize("failure", [_in_progress, _paperless_down, _changed], ids=["in-progress", "paperless-down", "changed"])
def test_a_probe_that_says_nothing_about_the_account_is_given_back(settings, monkeypatch, failure):
    scanner = settings.profile("scanner")
    scanner.inbox.mkdir(parents=True)
    make_pdf(scanner.inbox / "a.pdf", 1)
    monkeypatch.setattr(watcher, "process_stack", lambda path, *a, **k: failure(path))
    now = [0.0]
    gate = PauseGate(retry_seconds=1800, clock=lambda: now[0])
    gate.pause("HTTP 401: Unauthorized")
    now[0] = 1800  # time for a probe
    probe = InboxWatcher(settings, scanner, FakeBackend([]), threading.Event(), gate=PauseGates.shared(gate))

    probe.poll_once()

    assert [p.name for p in scanner.inbox.iterdir()] == ["a.pdf"]
    assert gate.paused
    # Otherwise no file would ever probe again until a restart.
    assert gate.may_process()


def test_a_slow_cleanup_does_not_stop_the_heartbeat(settings, monkeypatch):
    touches = []
    monkeypatch.setattr(watcher, "HEARTBEAT", type("Beat", (), {"touch": lambda self: touches.append(1)})())
    monkeypatch.setattr(watcher, "HEARTBEAT_SECONDS", 0.02)
    monkeypatch.setattr(watcher.signal, "signal", lambda *a: None)
    cleaning, release = threading.Event(), threading.Event()

    def slow_clean(settings):
        cleaning.set()
        release.wait(5)  # a slow disk

    monkeypatch.setattr(watcher.retention, "clean", slow_clean)
    # The inputs end once released, which stops run_all.
    monkeypatch.setattr(InboxWatcher, "run", lambda self: release.wait(5))
    service = threading.Thread(target=watcher.run_all, args=(settings, FakeBackend([])), daemon=True)
    service.start()
    try:
        wait_until(cleaning.is_set)
        during = len(touches)
        wait_until(lambda: len(touches) >= during + 3, timeout=2)
    finally:
        release.set()
        service.join(5)
    assert not service.is_alive()
