"""Puts a finished PDF into an input's inbox, where the watcher picks it up."""

from __future__ import annotations

import errno
import logging
import os
import secrets
import shutil
import time
from collections.abc import Callable, Iterator
from contextlib import suppress
from pathlib import Path

from ..config import Settings
from ..naming import _RESERVED, readable, sanitize
from .model import TARGETS

log = logging.getLogger(__name__)

TMP_PREFIX = ".ingress-"
TMP_SUFFIX = ".tmp"
# Left free on the inbox's disk: the inputs need room for their own copies.
MIN_FREE = 200 * 2**20
LEFTOVER_SECONDS = 86400

# Told the hidden file and the name it is about to get, before it gets it.
Journal = Callable[[Path, Path], None]


class NotPdf(ValueError):
    """The content isn't a PDF, whatever its name says."""


def active_targets(settings: Settings) -> list[str]:
    """The inputs that are switched on and take single documents."""
    enabled = {profile.name for profile in settings.profiles}
    return [name for name in TARGETS if name in enabled]


def safe_stem(name: str) -> str:
    """A file name from outside, without its .pdf, as one that is safe in an inbox."""
    name = readable(name).strip()
    if name.lower().endswith(".pdf"):
        name = name[:-4]
    stem = sanitize("".join(ch for ch in name if ch.isprintable() or ch.isspace())) or "Document"
    # Windows also reserves "con.txt", which sanitize() lets pass.
    return f"_{stem}" if stem.split(".")[0].strip().upper() in _RESERVED else stem


def _start(data: bytes | Path) -> bytes:
    if isinstance(data, bytes):
        return data[:1024]
    with data.open("rb") as handle:
        return handle.read(1024)


def _sync_folder(folder: Path) -> None:
    with suppress(OSError):  # not every share can
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _names(folder: Path, stem: str) -> Iterator[Path]:
    yield folder / f"{stem}.pdf"
    counter = 2
    while True:
        yield folder / f"{stem} ({counter}).pdf"
        counter += 1


def _publish(tmp: Path, stem: str, journal: Journal | None) -> Path:
    """Give the hidden file its name, without ever replacing another file."""
    for path in _names(tmp.parent, stem):
        if os.path.lexists(path):
            continue
        if journal:
            journal(tmp, path)
        try:
            os.link(tmp, path)
        except FileExistsError:
            continue
        except OSError:
            # A share without hard links: take the name with an empty file
            # (the watcher waits while a file is empty), then replace that.
            try:
                os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666))
            except FileExistsError:
                continue
            try:
                tmp.replace(path)
            except BaseException:
                path.unlink(missing_ok=True)
                raise
        else:
            with suppress(OSError):  # delivered already; clean_leftovers() removes it
                tmp.unlink()
        _sync_folder(tmp.parent)
        return path
    raise AssertionError("unreachable")


def deliver(settings: Settings, target: str, name: str, data: bytes | Path, journal: Journal | None = None) -> Path:
    """Store `data` (or a copy of that file) in the target's inbox; returns the path it got.

    Written under a hidden name the watcher skips, then renamed, so it never
    sees half a file. ValueError when the target isn't active, NotPdf for
    something else than a PDF, OSError when the inbox can't be written.

    With a `journal`, a hidden file it was told about stays when a later step
    fails: finish() completes that delivery.
    """
    if target not in active_targets(settings):
        raise ValueError(f"the input {target!r} is not switched on")
    if b"%PDF-" not in _start(data):
        raise NotPdf("not a PDF file")
    inbox = settings.profile(target).inbox
    inbox.mkdir(parents=True, exist_ok=True)
    size = len(data) if isinstance(data, bytes) else data.stat().st_size
    if shutil.disk_usage(inbox).free < size + MIN_FREE:
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC), str(inbox))
    tmp = inbox / f"{TMP_PREFIX}{secrets.token_hex(8)}{TMP_SUFFIX}"
    journaled = False

    def note(tmp: Path, path: Path) -> None:
        nonlocal journaled
        journaled = True  # even if it fails: the entry may have been written
        journal(tmp, path)

    try:
        with tmp.open("xb") as out:
            if isinstance(data, Path):
                with data.open("rb") as source:
                    shutil.copyfileobj(source, out, 2**20)
            else:
                out.write(data)
            out.flush()
            os.fsync(out.fileno())
        _sync_folder(inbox)
        return _publish(tmp, safe_stem(name), note if journal else None)
    except BaseException:
        if not journaled:
            tmp.unlink(missing_ok=True)
        raise


def finish(tmp: Path, path: Path, journal: Journal) -> Path:
    """Complete a journaled delivery that was cut off; returns the path it got.

    Without the hidden file it was already renamed, wherever the watcher has
    moved it since. OSError when the inbox can't be reached: nothing is known then.
    """
    if not tmp.parent.is_dir():
        raise OSError(errno.ENOENT, "the inbox is not there", str(tmp.parent))
    try:
        stat = tmp.lstat()
    except FileNotFoundError:
        return path
    if stat.st_nlink > 1:  # linked under its name; only the hidden one was left
        tmp.unlink()
        return path
    with suppress(FileNotFoundError):
        if path.lstat().st_size == 0:  # the empty file that took the name
            tmp.replace(path)
            _sync_folder(tmp.parent)
            return path
    return _publish(tmp, path.stem, journal)


def clean_leftovers(settings: Settings, keep: set[Path]) -> None:
    """Remove hidden files of deliveries that died before they were journaled, once they are a day old."""
    for target in active_targets(settings):
        for tmp in settings.profile(target).inbox.glob(f"{TMP_PREFIX}*{TMP_SUFFIX}"):
            with suppress(OSError):
                if tmp not in keep and time.time() - tmp.stat().st_mtime > LEFTOVER_SECONDS:
                    tmp.unlink()
