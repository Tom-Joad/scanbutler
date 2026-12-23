"""Which input a document goes to: exclude list, then the rules from top to bottom, then the account's default."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from .model import SKIP, Account, Attachment, Item

# A subject can be megabytes long. What a pattern sees of a longer text: both ends, so "*.pdf" still matches.
MAX_TEXT = 2000
_SPACE = re.compile(r"\s+")

# File names no new account fetches: what shops attach to every order. "agb"
# alone would also catch names it is part of (Agbaria), so it has to be a word.
DEFAULT_EXCLUDE = (
    *(f"agb{after}*" for after in (".", " ", "_", "-")),
    *(f"*{around}agb{after}*" for around in (" ", "_", "-") for after in (".", around)),
    "geschäftsbedingungen",
    "geschaeftsbedingungen",
    "nutzungsbedingungen",
    "widerruf",
    "*datenschutz.*",
    "datenschutzerkl",
    "datenschutzhinweis",
    "datenschutzinfo",
    "datenschutzbestimmung",
    "pflegehinweis",
    "anleitung",
    "gebrauchsanweisung",
    "sicherheitshinweis",
    "sicherheitsdatenblatt",
    "batteriehinweis",
    "batterieentsorgung",
    "impressum",
    "*terms?and?conditions*",
    "*terms?of?service*",
    "*terms?of?use*",
    "*general?terms*",
    "*right?of?withdrawal*",
    "*withdrawal?form*",
    "*cancellation?policy*",
    "*return?policy*",
    "*privacy?policy*",
    "*privacy?notice*",
    "*care?instructions*",
    "*safety?instructions*",
    "*user?manual*",
    "*user?guide*",
    "*instruction?manual*",
)


@dataclass(frozen=True)
class Decision:
    target: str  # one of TARGETS, or SKIP
    reason: str  # for the preview


def _fold(text: str) -> str:
    if len(text) > MAX_TEXT:
        text = text[: MAX_TEXT // 2] + text[-MAX_TEXT // 2 :]
    # NFC: a Mac sends "ä" as a and a separate mark.
    return _SPACE.sub(" ", unicodedata.normalize("NFC", text).casefold())


def _find(part: str, text: str, start: int, end: int) -> int:
    """Where `part` (its "?" stand for any character) first appears in text[start:end], or -1."""
    if "?" not in part:
        return text.find(part, start, end)
    # No repetition in the expression, so nothing to backtrack into.
    found = re.compile("".join("." if ch == "?" else re.escape(ch) for ch in part), re.DOTALL).search(text, start, end)
    return found.start() if found else -1


def matches(pattern: str, text: str) -> bool:
    """Whether a condition holds; see model.Rule. Without backtracking over `*`: hostile names can't make it slow."""
    pattern, text = _fold(pattern), _fold(text)
    if "*" not in pattern and "?" not in pattern:
        return pattern in text
    if "*" not in pattern:
        return len(pattern) == len(text) and _find(pattern, text, 0, len(text)) == 0
    head, *middle, tail = pattern.split("*")
    start, end = len(head), len(text) - len(tail)
    if start > end or _find(head, text, 0, start) != 0 or _find(tail, text, end, len(text)) != end:
        return False
    for part in middle:
        # The first place is as good as any later one: what follows gets the most room.
        found = _find(part, text, start, end)
        if found < 0:
            return False
        start = found + len(part)
    return True


def decide(account: Account, item: Item, attachment: Attachment | None) -> Decision:
    """The target for one attachment, or for the mail's own text (`attachment` None), which has no file name."""
    name = attachment.name if attachment else ""
    if attachment:
        for pattern in account.exclude:
            if matches(pattern, name):
                return Decision(SKIP, f"excluded file name: {pattern}")
    for number, rule in enumerate(account.rules, 1):
        conditions = ((rule.folder, item.ref.folder), (rule.sender, item.sender), (rule.subject, item.subject), (rule.filename, name))
        if attachment is None and rule.filename:
            continue
        if all(matches(condition, text) for condition, text in conditions if condition):
            return Decision(rule.target, f"rule {number}")
    return Decision(account.default_target, "no rule matches")
