"""Structured (JSON lines) logging to stdout.

Document contents and the API key are never passed to the logger: only file
names, page numbers, counts and timings are logged.

Every line logged while a file is being worked on carries that file as
`source`, also lines from helper threads and the Mistral client, which don't
know the file themselves: with several files in progress, a batch job id
alone doesn't say which file it belongs to.
"""

from __future__ import annotations

import json
import logging
import sys
import threading
import uuid
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime

from .naming import readable

_RESERVED = frozenset(logging.LogRecord("", 0, "", 0, "", None, None).__dict__)

# The file the current thread works on, as "folder/name" below the inbox.
# Thread pools carry it over through priority.keep.
_SOURCE: ContextVar[str | None] = ContextVar("source", default=None)


@contextmanager
def working_on(source: str):
    """Tag every log line in this block, and in pools it starts, with `source`."""
    token = _SOURCE.set(source)
    try:
        yield
    finally:
        _SOURCE.reset(token)


class JsonFormatter(logging.Formatter):
    """Render a log record as a single-line JSON object."""

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            # Local time with UTC offset; TZ selects the zone, UTC prints as Z.
            "ts": datetime.fromtimestamp(record.created)
            .astimezone()
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z"),
            "level": record.levelname,
            "event": record.getMessage(),
        }

        # Anything passed via logger.info(..., extra={...}) becomes a field.
        for key, value in record.__dict__.items():
            if key not in _RESERVED and key not in payload and not key.startswith("_"):
                # ocrmypdf tags every log record with an empty "pageno".
                if key == "pageno" and value is None:
                    continue
                # uvicorn repeats its message with terminal colours.
                if key == "color_message":
                    continue
                payload[key] = value

        source = _SOURCE.get()
        if source is not None and "source" not in payload:
            payload["source"] = source

        if record.exc_info:
            payload["error"] = self.formatException(record.exc_info).splitlines()[-1]

        return readable(json.dumps(payload, separators=(",", ":"), default=str, ensure_ascii=False))


class LogBuffer(logging.Handler):
    """The last lines of the log in memory, numbered, for the web interface's log page.

    Only since the process started: the container log keeps the rest.
    """

    def __init__(self, size: int = 2000) -> None:
        super().__init__()
        self._lines: deque[tuple[int, str]] = deque(maxlen=size)
        self._next = 1
        self._lock = threading.Lock()
        # Numbers start again with every process: this tells a page that it restarted.
        self.boot = uuid.uuid4().hex

    def emit(self, record: logging.LogRecord) -> None:
        try:
            line = self.format(record)
        except Exception:  # noqa: BLE001 - a line the formatter can't render must not stop the log
            self.handleError(record)
            return
        with self._lock:
            self._lines.append((self._next, line))
            self._next += 1

    def since(self, seq: int) -> tuple[list[tuple[int, str]], int, bool]:
        """Lines after number `seq`, the number of the last one, and whether lines in between were dropped."""
        with self._lock:
            lines = [item for item in self._lines if item[0] > seq]
            last = self._next - 1
            first = self._lines[0][0] if self._lines else self._next
        return lines, last, seq + 1 < first

    def text(self) -> str:
        with self._lock:
            return "".join(line + "\n" for _, line in self._lines)


BUFFER = LogBuffer()


def configure(level: str = "INFO", stream=None) -> None:
    """Install the JSON formatter on stdout (unless `stream` is given) and in BUFFER, as the only handlers."""
    handler = logging.StreamHandler(stream or sys.stdout)
    handler.setFormatter(JsonFormatter())
    BUFFER.setFormatter(JsonFormatter())

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.addHandler(BUFFER)
    root.setLevel(level.upper())

    # httpx logs every request URL at INFO; that is noise at this level.
    # Both stay at WARNING even with LOG_LEVEL=DEBUG: request URLs include the
    # webhook URL, whose ID is a secret.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("ocrmypdf").setLevel(logging.WARNING)
