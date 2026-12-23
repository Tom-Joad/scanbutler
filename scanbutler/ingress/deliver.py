"""Puts a finished PDF into an input's inbox, where the watcher picks it up."""

from __future__ import annotations

import os
import secrets
import shutil
from pathlib import Path

from ..config import Settings
from ..naming import sanitize, unique_path
from .model import TARGETS


def active_targets(settings: Settings) -> list[str]:
    """The inputs that are switched on and take single documents."""
    enabled = {profile.name for profile in settings.profiles}
    return [name for name in TARGETS if name in enabled]


def deliver(settings: Settings, target: str, name: str, data: bytes | Path) -> Path:
    """Store `data` (or a copy of that file) in the target's inbox; returns the path it got.

    Written under a hidden name the watcher skips, then renamed, so it never
    sees half a file. An existing file is never replaced. ValueError when the
    target isn't active, OSError when the inbox can't be written.
    """
    if target not in active_targets(settings):
        raise ValueError(f"the input {target!r} is not switched on")
    inbox = settings.profile(target).inbox
    inbox.mkdir(parents=True, exist_ok=True)
    stem = sanitize(name[:-4] if name.lower().endswith(".pdf") else name) or "Document"
    tmp = inbox / f".ingress-{secrets.token_hex(8)}.tmp"
    try:
        with tmp.open("xb") as out:
            if isinstance(data, Path):
                with data.open("rb") as source:
                    shutil.copyfileobj(source, out, 2**20)
            else:
                out.write(data)
            out.flush()
            os.fsync(out.fileno())
        while True:
            path = unique_path(inbox, stem)
            try:
                # Takes the name in one step, also on shares without hard
                # links; the watcher waits while a file is empty.
                os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666))
            except FileExistsError:
                continue
            try:
                tmp.replace(path)
            except BaseException:
                path.unlink(missing_ok=True)
                raise
            return path
    finally:
        tmp.unlink(missing_ok=True)
