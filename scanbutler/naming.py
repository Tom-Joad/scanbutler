"""File names that are safe on Linux, Windows/SMB shares and macOS."""

from __future__ import annotations

import os
import re
import unicodedata
from pathlib import Path

_FORBIDDEN = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_SPACES = re.compile(r"\s+")
_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}

MAX_STEM = 150
# File systems limit a name to 255 bytes, not characters (ext4, XFS, SMB): 150
# Cyrillic or Japanese characters are 300 bytes. Room is left for " (99).pdf".
MAX_STEM_BYTES = 200
# What a file system takes for one name.
MAX_NAME_BYTES = 255


def _clip(text: str) -> str:
    """At most MAX_STEM characters and MAX_STEM_BYTES UTF-8 bytes, never splitting a character."""
    text = text[:MAX_STEM]
    while len(text.encode("utf-8")) > MAX_STEM_BYTES:
        text = text[:-1]
    return text


def shorten(name: str, limit: int) -> str:
    """An existing file's name, cut to `limit` bytes on disk only if it is longer."""
    while len(os.fsencode(name)) > limit:
        name = name[:-1]
    return name


def readable(text: str) -> str:
    """`text` with what isn't UTF-8 as "?".

    A file name copied from an old Windows or Linux system may hold Latin-1
    bytes; Python reads them as lone surrogates, which no JSON answer, log
    line or state file can be written with.
    """
    return text.encode("utf-8", "replace").decode("utf-8")


def sanitize(text: str) -> str:
    text = unicodedata.normalize("NFC", text)
    # Titles come from a language model reading untrusted documents. Format
    # characters such as U+202E (right-to-left override) could make a name
    # display differently from what it is, so they are dropped.
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Cf")
    text = _FORBIDDEN.sub(" ", text)
    text = _SPACES.sub(" ", text).strip(" .")
    if text.upper() in _RESERVED:
        text = f"_{text}"
    return _clip(text).rstrip(" .")


def build_stem(pattern: str, title: str, date: str | None, no_date_label: str) -> str:
    stem = pattern.replace("{title}", title.strip() or "Document").replace("{date}", date or no_date_label)
    return sanitize(stem) or "Document"


def unique_path(directory: Path, stem: str, suffix: str = ".pdf", taken: set[Path] | None = None) -> Path:
    """First free `stem.pdf`, `stem (2).pdf`, ... not on disk and not in `taken`."""
    taken = taken or set()
    candidate = directory / f"{stem}{suffix}"
    counter = 2
    while candidate.exists() or candidate in taken:
        candidate = directory / f"{stem} ({counter}){suffix}"
        counter += 1
    return candidate
