"""Token and page counts: periods, the file, several writers, reading answers."""

from __future__ import annotations

import json
import logging
import subprocess
import sys
import threading
from datetime import datetime

from scanbutler import usage
from scanbutler.usage import UsageStore

ZERO = dict.fromkeys(usage.COUNTERS, 0)


class Clock:
    def __init__(self, when: str):
        self.now = datetime.fromisoformat(when)

    def __call__(self) -> datetime:
        return self.now


def test_counts_today_and_this_month_by_provider_model_and_mode(tmp_path):
    clock = Clock("2026-12-12T10:00")
    store = UsageStore(tmp_path / "usage.json", clock)

    store.record("claude", "claude-haiku-5-5", "direct", {"input": 100, "output": 20, "cache_read": 5, "cache_write": 7})
    store.record("claude", "claude-haiku-5-5", "direct", {"input": 1, "output": 2})
    store.record("claude", "claude-haiku-5-5", "batch", {"input": 1000, "output": 200})
    store.record("mistral", "mistral-ocr-latest", "batch", {"pages": 12})

    report = store.report()
    assert report["day"] == "2026-12-12" and report["month_start"] == "2026-12-01"
    expected = {
        "claude": {
            "claude-haiku-5-5": {
                "direct": {**ZERO, "input": 101, "output": 22, "cache_read": 5, "cache_write": 7},
                "batch": {**ZERO, "input": 1000, "output": 200},
            }
        },
        "mistral": {"mistral-ocr-latest": {"batch": {**ZERO, "pages": 12}}},
    }
    assert report["today"] == expected and report["month"] == expected


def test_a_new_day_and_a_new_month_start_from_zero(tmp_path):
    clock = Clock("2026-11-30T23:59")
    store = UsageStore(tmp_path / "usage.json", clock)
    store.record("claude", "m", "direct", {"input": 10})

    clock.now = datetime.fromisoformat("2026-12-01T00:01")
    report = store.report()  # nothing new counted yet
    assert report["day"] == "2026-12-01" and report["today"] == {} and report["month"] == {}

    store.record("claude", "m", "direct", {"input": 3})
    clock.now = datetime.fromisoformat("2026-12-02T08:00")
    store.record("claude", "m", "direct", {"input": 4})
    report = store.report()
    assert report["today"]["claude"]["m"]["direct"]["input"] == 4
    assert report["month"]["claude"]["m"]["direct"]["input"] == 7
    saved = json.loads((tmp_path / "usage.json").read_text())
    assert saved["days"]["2026-11-30"]["claude"]["m"]["direct"]["input"] == 10  # the previous month is kept
    assert saved["months"]["2026-11"]["claude"]["m"]["direct"]["input"] == 10


def test_old_days_and_months_are_dropped(tmp_path):
    clock = Clock("2024-12-31T12:00")
    store = UsageStore(tmp_path / "usage.json", clock)
    for when in ("2024-12-31", "2025-01-15", "2026-10-31", "2026-11-01", "2026-12-12"):
        clock.now = datetime.fromisoformat(f"{when}T12:00")
        store.record("mistral", "ocr", "direct", {"pages": 1})

    saved = json.loads((tmp_path / "usage.json").read_text())
    assert sorted(saved["days"]) == ["2026-11-01", "2026-12-12"]
    # Two years of months: January 2025 to December 2026.
    assert sorted(saved["months"]) == ["2025-01", "2026-10", "2026-11", "2026-12"]


def test_counts_survive_a_restart(tmp_path):
    clock = Clock("2026-12-12T10:00")
    UsageStore(tmp_path / "usage.json", clock).record("claude", "m", "batch", {"output": 9})

    again = UsageStore(tmp_path / "usage.json", clock)
    again.record("claude", "m", "batch", {"output": 1})
    assert again.report()["today"]["claude"]["m"]["batch"]["output"] == 10


def test_a_corrupt_file_is_reported_once_and_kept_aside_when_counting_starts_again(tmp_path, caplog):
    path = tmp_path / "usage.json"
    clock = Clock("2026-12-12T10:00")
    broken = (
        b"{not json",
        b"\xff\xfe",
        json.dumps({"version": 1, "days": [], "months": {}}).encode(),
        json.dumps({"version": 1, "days": {"2026-12-12": {"claude": {"m": {"direct": {"input": "many"}}}}}, "months": {}}).encode(),
        json.dumps({"version": 2, "days": {}, "months": {}}).encode(),  # from a newer Scanbutler
    )
    for content in broken:
        path.write_bytes(content)
        store = UsageStore(path, clock)
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            assert store.report()["today"] == {}
            store.report()
            assert [r.getMessage() for r in caplog.records] == ["usage file unreadable"]  # once

            store.record("claude", "m", "direct", {"input": 2})
        assert caplog.records[-1].getMessage() == "usage file unreadable, kept aside, counting starts again"
        assert (tmp_path / "usage.json.bad").read_bytes() == content
        assert store.report()["today"]["claude"]["m"]["direct"]["input"] == 2


def test_a_file_that_cannot_be_read_is_not_overwritten(tmp_path, monkeypatch):
    path = tmp_path / "usage.json"
    store = UsageStore(path, Clock("2026-12-12T10:00"))
    store.record("claude", "m", "direct", {"input": 2})
    saved = path.read_bytes()

    def refuse(self):
        raise PermissionError("denied")

    monkeypatch.setattr(type(path), "read_bytes", refuse)
    assert store.report()["today"] == {}
    usage.configure(path)
    usage.record("claude", "m", input=5)  # logged as not counted, never raised
    monkeypatch.undo()
    assert path.read_bytes() == saved


def test_record_never_raises_and_does_nothing_unconfigured(tmp_path, caplog):
    usage.configure(None)
    usage.record("claude", "m", input=5)  # nothing to count into
    assert usage.report() is None

    blocked = tmp_path / "file"
    blocked.write_text("")
    usage.configure(blocked / "usage.json")  # its folder can't be created
    with caplog.at_level(logging.WARNING):
        usage.record("claude", "m", input=5)
        usage.record("claude", "m", input=5)
    assert [r.getMessage() for r in caplog.records] == ["usage not counted"]


def test_zero_counts_and_unknown_modes_write_nothing(tmp_path):
    store = UsageStore(tmp_path / "usage.json", Clock("2026-12-12T10:00"))
    store.record("claude", "m", "direct", {"input": 0, "output": 0})
    store.record("claude", "m", "bulk", {"input": 5})
    assert not (tmp_path / "usage.json").exists()


def test_threads_and_processes_add_up(tmp_path):
    path = tmp_path / "usage.json"
    usage.configure(path)
    script = (
        "import sys; from pathlib import Path; from scanbutler import usage\n"
        "usage.configure(Path(sys.argv[1]))\n"
        "for _ in range(50): usage.record('mistral', 'ocr', pages=1)\n"
    )
    processes = [subprocess.Popen([sys.executable, "-c", script, str(path)]) for _ in range(3)]
    threads = [
        threading.Thread(target=lambda: [usage.record("mistral", "ocr", pages=1) for _ in range(50)]) for _ in range(3)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert all(process.wait(60) == 0 for process in processes)

    assert usage.report()["today"]["mistral"]["ocr"]["direct"]["pages"] == 300


def test_reading_answers():
    assert usage.from_anthropic(
        {"input_tokens": 10, "output_tokens": 2, "cache_read_input_tokens": 300, "cache_creation_input_tokens": 40}
    ) == {"input": 10, "output": 2, "cache_read": 300, "cache_write": 40}
    assert usage.from_openai({"prompt_tokens": 100, "completion_tokens": 7}) == {"input": 100, "output": 7, "cache_read": 0}
    assert usage.from_openai(
        {"prompt_tokens": 100, "completion_tokens": 7, "prompt_tokens_details": {"cached_tokens": 60}}
    ) == {"input": 40, "output": 7, "cache_read": 60}
    assert usage.from_anthropic(None) == usage.from_openai("x") == {}
