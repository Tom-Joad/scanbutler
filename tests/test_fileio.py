from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from scanbutler import fileio
from scanbutler.pdfops import Ink
from scanbutler.pipeline import _read_ink


def test_write_json_replaces_the_file(tmp_path):
    path = tmp_path / "state.json"
    fileio.write_json(path, {"a": 1})
    fileio.write_json(path, {"a": 2}, indent=1)
    assert json.loads(path.read_text()) == {"a": 2}
    assert [p.name for p in tmp_path.iterdir()] == ["state.json"]


def test_a_failure_mid_write_keeps_the_old_file(tmp_path, monkeypatch):
    path = tmp_path / "state.json"
    fileio.write_json(path, {"job": "paid"})

    def full_disk(self, *args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(Path, "write_text", full_disk)
    with pytest.raises(OSError):
        fileio.write_json(path, {"job": "other"})
    monkeypatch.undo()

    assert json.loads(path.read_text()) == {"job": "paid"}
    assert [p.name for p in tmp_path.iterdir()] == ["state.json"]


def test_private_files_are_0600_even_over_an_old_tmp(tmp_path):
    path = tmp_path / "users.json"
    old = tmp_path / "users.json.tmp"
    old.write_text("left over")
    old.chmod(0o644)
    fileio.write_private(path, "secret")
    assert path.read_text() == "secret" and (path.stat().st_mode & 0o777) == 0o600
    assert [p.name for p in tmp_path.iterdir()] == ["users.json"]


def test_locked_queues_threads_of_one_process(tmp_path):
    lock = tmp_path / "sub" / ".lock"
    order = []

    def second():
        with fileio.locked(lock):
            order.append("second")

    with fileio.locked(lock):
        thread = threading.Thread(target=second)
        thread.start()
        thread.join(0.3)
        order.append("first")
    thread.join(5)
    assert order == ["first", "second"]
    assert (lock.stat().st_mode & 0o777) == 0o600


def test_an_unreadable_ink_file_is_measured_again(tmp_path):
    path = tmp_path / "ink.json"
    assert _read_ink(path) is None
    path.write_text("[0.1, 0.", encoding="utf-8")  # cut off
    assert _read_ink(path) is None
    path.write_text("[0.1, 0.2]", encoding="utf-8")  # an older version's: one number per page
    assert _read_ink(path) is None
    path.write_text('[{"pale": 0.1, "marks": 3, "words": 7}]', encoding="utf-8")
    assert _read_ink(path) == [Ink(pale=0.1, marks=3, words=7)]
