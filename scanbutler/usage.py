"""How much each provider was used, in tokens and pages, for today and this month.

Counted from the usage every answer carries, never priced: what a token
costs differs by account and changes, so the user multiplies the numbers by
his own prices (the queue webhook carries them, see notify.py).

Every client reports with one call, `record(provider, model, mode, ...)`.
The counts live in `$WORK_DIR/usage.json`, so they survive a restart and
the API's OCR processes (ocrmypdf's workers, see ocr_plugin.py) add to the
same numbers: each record locks `usage.json.lock`, reads the file, adds and
writes it back atomically. Answers come seconds apart, so that is cheap.

File layout, by local date (the container's TZ):

    {"version": 1,
     "days":   {"2026-12-12": {provider: {model: {mode: {counter: n}}}}},
     "months": {"2026-12":    {...the same...}}}

with mode "direct" or "batch" (half price) and the counters in COUNTERS.
Days of the current and the previous month are kept, months for two years;
older ones are dropped on the next write.
"""

from __future__ import annotations

import fcntl
import json
import logging
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable

from .fileio import write_json

log = logging.getLogger(__name__)

# input: prompt tokens read at full price, without cache reads and writes.
# pages: Mistral OCR bills per page, not per token.
COUNTERS = ("input", "output", "cache_read", "cache_write", "pages")
MODES = ("direct", "batch")
KEEP_MONTHS = 24
VERSION = 1


class UsageStore:
    """The counts in one file, shared by every thread and process that writes it."""

    def __init__(self, path: Path, now: Callable[[], datetime] = datetime.now) -> None:
        self.path = path
        self._lock_path = path.with_name(path.name + ".lock")
        self._now = now
        self._last_warning: str | None = None

    def record(self, provider: str, model: str, mode: str, counts: dict[str, int]) -> None:
        """Add `counts` (COUNTERS, all others ignored) to today and this month."""
        counts = {key: _int(counts.get(key)) for key in COUNTERS if _int(counts.get(key)) > 0}
        if not counts or mode not in MODES:
            return
        today = self._now().date()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Opened anew each time, so the lock also queues this process's threads;
        # closing the file releases it.
        with open(self._lock_path, "a", encoding="ascii") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            data = self._load(keep_bad=True)
            for period, key in (("days", today.isoformat()), ("months", today.isoformat()[:7])):
                entry = data[period].setdefault(key, {}).setdefault(provider, {}).setdefault(model or "unknown", {})
                totals = entry.setdefault(mode, dict.fromkeys(COUNTERS, 0))
                for name, value in counts.items():
                    totals[name] = totals.get(name, 0) + value
            _prune(data, today)
            write_json(self.path, data, indent=1, sort_keys=True)

    def report(self) -> dict[str, Any]:
        """Today's and this month's counts, for the queue webhook."""
        today = self._now().date()
        data = self._load()
        return {
            "day": today.isoformat(),
            "today": data["days"].get(today.isoformat(), {}),
            "month_start": today.replace(day=1).isoformat(),
            "month": data["months"].get(today.isoformat()[:7], {}),
        }

    def _load(self, keep_bad: bool = False) -> dict[str, Any]:
        """The file's counts; empty ones when it is missing or broken.

        Before a write (`keep_bad`) a broken file is moved to `usage.json.bad`
        rather than overwritten, and one that can't be read at all (its
        permissions, say) raises: its counts may be fine.
        """
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return _empty()
        except OSError as exc:
            if keep_bad:
                raise
            self._warn(f"{type(exc).__name__}: {exc}")
            return _empty()
        try:
            data = json.loads(raw)
        except ValueError as exc:  # not JSON, not UTF-8
            data, reason = None, f"{type(exc).__name__}: {exc}"
        else:
            reason = "unexpected content"
        if _valid(data):
            self._last_warning = None
            return data
        if keep_bad:
            bad = self.path.with_name(self.path.name + ".bad")
            self.path.replace(bad)
            log.warning("usage file unreadable, kept aside, counting starts again", extra={"file": str(bad), "reason": reason[:200]})
        else:
            self._warn(reason)
        return _empty()

    def _warn(self, reason: str) -> None:
        # Read on every webhook check: say it once, not every few seconds.
        if reason != self._last_warning:
            log.warning("usage file unreadable", extra={"file": str(self.path), "reason": reason[:200]})
            self._last_warning = reason


def _empty() -> dict[str, Any]:
    return {"version": VERSION, "days": {}, "months": {}}


def _valid(data: Any) -> bool:
    """True if every level of the file has the expected type; anything else is read as empty."""
    # Another version (written by a newer Scanbutler) is kept aside too.
    if not isinstance(data, dict) or data.get("version") != VERSION:
        return False
    # date -> provider -> model -> mode -> counter -> number
    return all(_tree(data.get(period), 5) for period in ("days", "months"))


def _tree(node: Any, depth: int) -> bool:
    if depth == 0:
        return isinstance(node, int) and not isinstance(node, bool)
    return isinstance(node, dict) and all(_tree(value, depth - 1) for value in node.values())


def _prune(data: dict[str, Any], today: date) -> None:
    """Drop days before the previous month and months older than KEEP_MONTHS."""
    first_day = _months_back(today, 1) + "-01"
    oldest_month = _months_back(today, KEEP_MONTHS - 1)
    data["days"] = {day: v for day, v in data["days"].items() if day >= first_day}
    data["months"] = {month: v for month, v in data["months"].items() if month >= oldest_month}


def _months_back(today: date, months: int) -> str:
    """The month `months` before today's, as YYYY-MM."""
    index = today.year * 12 + today.month - 1 - months
    return f"{index // 12:04d}-{index % 12 + 1:02d}"


# --- The process's store ---------------------------------------------------------

_store: UsageStore | None = None
_last_error: str | None = None


def configure(path: Path | None, now: Callable[[], datetime] = datetime.now) -> UsageStore | None:
    """Count into `path` from now on; None stops counting (tests, a command without WORK_DIR)."""
    global _store, _last_error
    _store = UsageStore(path, now) if path is not None else None
    _last_error = None
    return _store


def record(
    provider: str,
    model: str,
    mode: str = "direct",
    *,
    input: int = 0,
    output: int = 0,
    cache_read: int = 0,
    cache_write: int = 0,
    pages: int = 0,
) -> None:
    """Count one answer's usage. Never raises: a full disk must not fail the document."""
    global _last_error
    store = _store
    if store is None:
        return
    counts = {"input": input, "output": output, "cache_read": cache_read, "cache_write": cache_write, "pages": pages}
    try:
        store.record(provider, model, mode, counts)
    except Exception as exc:  # noqa: BLE001 - counting is a side matter
        error = f"{type(exc).__name__}: {exc}"[:200]
        if error != _last_error:
            log.warning("usage not counted", extra={"provider": provider, "error": error})
            _last_error = error
    else:
        _last_error = None


def report() -> dict[str, Any] | None:
    """Today's and this month's counts, or None when nothing is counted in this process."""
    store = _store
    return store.report() if store is not None else None


# --- Reading the usage out of an answer -------------------------------------------


def _int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def from_anthropic(usage: Any) -> dict[str, int]:
    """Counts from a Claude message's `usage`; its input_tokens already leave out the cache."""
    if not isinstance(usage, dict):
        return {}
    return {
        "input": _int(usage.get("input_tokens")),
        "output": _int(usage.get("output_tokens")),
        "cache_read": _int(usage.get("cache_read_input_tokens")),
        "cache_write": _int(usage.get("cache_creation_input_tokens")),
    }


def from_openai(usage: Any) -> dict[str, int]:
    """Counts from an OpenAI-style `usage` (Mistral chat, compatible servers).

    Its prompt_tokens include the cached ones, which are billed apart, so
    they are taken out of `input`.
    """
    if not isinstance(usage, dict):
        return {}
    details = usage.get("prompt_tokens_details")
    cached = _int(details.get("cached_tokens")) if isinstance(details, dict) else 0
    return {
        "input": max(0, _int(usage.get("prompt_tokens")) - cached),
        "output": _int(usage.get("completion_tokens")),
        "cache_read": cached,
    }
