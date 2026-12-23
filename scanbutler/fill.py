"""Fill in title, date, tags, correspondent, type and custom fields of Paperless documents.

One chat call per document, before the upload: the model reads the document's
text and proposes values, framed by the lists of what exists in Paperless.
After Paperless confirms the document, one PATCH writes them.

Proposed names go through a rule-based guard first: "Müller GmbH" is the
existing correspondent "Mueller", "Rechnungen" the existing tag "Rechnung",
"Example" the correspondent "Example Online" or one that lists it in its
Paperless match field.
Kinds limited to existing names drop what matches nothing; the others are
created, after the upload only, so a rejected upload leaves nothing behind.

Titles, names, tags and the text come from documents: the log gets ids and
counts, never those.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import date, timedelta
from collections.abc import Iterator
from pathlib import PurePath
from typing import Any

from .config import FILL_FIELDS, PaperlessFill, Profile, Settings
from .fileio import read_prompt
from .metadata import document_text, normalize_date
from .ocr import Page
from .paperless import PaperlessClient, PaperlessError, PaperlessForbidden, PaperlessUnavailable
from .provider import ApiError, ApiLimitError, ApiUnavailable

log = logging.getLogger(__name__)

# Fewer characters of text than this: nothing to read, no model is asked.
MIN_TEXT_CHARS = 10
# How long the lists of tags, correspondents and so on are reused.
CATALOG_SECONDS = 120
# Paperless limits a title to 128 characters.
MAX_TITLE = 128
MAX_TEXT_VALUE = 128

# PAPERLESS_FILL's names of the object fields -> Paperless API kinds.
KINDS = {"tags": "tags", "correspondent": "correspondents", "document_type": "document_types"}
# Custom field types the model can fill; documentlink can't come from a text.
CUSTOM_TYPES = ("string", "longtext", "url", "date", "boolean", "integer", "float", "monetary", "select")

DEFAULT_PROMPT = """\
You file scanned documents in a personal Paperless-ngx archive. You get the text of one document.

- title: a short title in the language of the document that says what it is and what makes it
  different from similar ones, such as "Electricity bill March" or "Kfz-Steuerbescheid 2026".
  No addresses, no account or customer numbers, no dates unless they tell documents apart.
- document_date: the date the document was written or issued, as YYYY-MM-DD. Leave it empty when
  the text doesn't state one; never guess or use today's date.
- correspondent: the company, authority or person who sent or issued the document, in its shortest
  common form: "Telekom", not "Telekom Deutschland GmbH".
- tags: up to four tags that someone would search for later.
- document_type: what kind of document it is, such as an invoice, a contract or a letter.
"""


# --- Name guard -----------------------------------------------------------------

# Legal forms and articles: "Example GmbH", "The Example Company" and
# "Example" are one correspondent.
_LEGAL_FORMS = frozenset(
    "gmbh mbh ag kg kgaa ohg gbr ug haftungsbeschraenkt ev eg se co cokg gmbhco und and "
    "sarl sa sas srl spa bv nv ab as oy aps inc ltd llc plc corp corporation limited company "
    "the der die das le la les el".split()
)
# Endings of a plural, tried in this order on the last word of a tag or type.
_PLURALS = (("ies", "y"), ("en", ""), ("es", ""), ("s", ""), ("n", ""), ("e", ""))
_MIN_STEM = 4
_SEPARATORS = re.compile(r"[\W_]+")
_UMLAUTS = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue"})
# Loose correspondent matching: the shorter name needs this many letters to
# lead a longer one ("Example" leads "Example Online", "Auto" doesn't lead
# "Auto Example"), and a word this long with a one-letter slip is the same:
# long enough that "Müller" and "Möller" or "Schmidt" and "Schmitt" stay apart.
_MIN_LEADING = 5
_MIN_SLIP = 8
# Paperless matching algorithms whose match text is words or phrases:
# any, all, exact, fuzzy. Not none, regular expression or auto.
_MATCH_NAMES = (1, 2, 3, 5)


def _singular(word: str) -> str:
    for ending, replacement in _PLURALS:
        if word.endswith(ending) and len(word) - len(ending) >= _MIN_STEM:
            return word[: -len(ending)] + replacement
    return word


def name_keys(name: str, field_name: str) -> tuple[str, str, str]:
    """Three ever looser forms of a name: as written, without accents, and by its words.

    The words drop punctuation and their order; for correspondents also
    legal forms and articles, for tags and types the plural of the last word.
    """
    plain = " ".join(unicodedata.normalize("NFKC", name).casefold().split())
    folded = _fold(plain)
    words = _words(folded)
    if field_name == "correspondent":
        words = [word for word in words if word not in _LEGAL_FORMS] or words
    elif words:
        words[-1] = _singular(words[-1])
    return plain, folded, " ".join(sorted(words))


def _fold(plain: str) -> str:
    """Umlauts as two letters, other accents dropped; casefold() already turned ß into ss."""
    folded = unicodedata.normalize("NFD", plain.translate(_UMLAUTS))
    return "".join(ch for ch in folded if not unicodedata.combining(ch))


def _words(folded: str) -> list[str]:
    # Dots go without a gap: "e.V." is "ev", "Co.KG" one word.
    return [word for word in _SEPARATORS.split(folded.replace(".", "")) if word]


class NameIndex:
    """Existing objects of one kind, found by any spelling of their name.

    Correspondents are also found more loosely, as long as one object fits:
    by a name in their Paperless match field, by leading words ("Example"
    is "Example Online", "Example Bank" is "Example"), written together
    ("ExampleShop" is "Example Shop") and with a one-letter slip in a long
    word. Two objects that fit as well make the name ambiguous.
    """

    def __init__(self, objects: list[dict], field_name: str) -> None:
        self.field = field_name
        self._levels: tuple[dict[str, dict], ...] = ({}, {}, {})
        self._loose: list[tuple[dict, tuple[str, ...], tuple[tuple[str, ...], ...]]] = []
        for obj in sorted(objects, key=lambda o: o.get("id", 0)):
            self.add(obj)

    def add(self, obj: dict) -> None:
        name = obj.get("name")
        if not isinstance(name, str) or not name.strip():
            return
        for level, key in zip(self._levels, name_keys(name, self.field)):
            # The oldest object wins when two share a key.
            level.setdefault(key, obj)
        if self.field == "correspondent":
            aliases = tuple(words for alias in match_names(obj) if (words := loose_words(alias)))
            self._loose.append((obj, loose_words(name), aliases))

    def find(self, name: str) -> dict | None:
        """The object of that name, the closest spelling first."""
        return self.lookup(name)[0]

    def lookup(self, name: str) -> tuple[dict | None, bool]:
        """The object of that name, and whether the name fits several objects loosely."""
        for level, key in zip(self._levels, name_keys(name, self.field)):
            if key and key in level:
                return level[key], False
        words = loose_words(name) if self._loose else ()
        if not words:
            return None, False
        for fits in (
            lambda own, aliases: any(_same_words(words, alias) for alias in aliases),
            lambda own, aliases: _leading_words(words, own),
            lambda own, aliases: _written_together(words, own),
        ):
            found = [obj for obj, own, aliases in self._loose if fits(own, aliases)]
            if len(found) == 1:
                return found[0], False
            if found:
                return None, True
        return None, False


def match_names(obj: dict) -> list[str]:
    """The names in a correspondent's Paperless match field: quoted phrases and comma-separated parts.

    Only for algorithms that match words: a regular expression is no list of
    names, and Paperless ignores the text under auto and none.
    """
    text = obj.get("match")
    if not isinstance(text, str) or obj.get("matching_algorithm") not in _MATCH_NAMES:
        return []
    phrases = re.findall(r'"([^"]+)"', text)
    rest = re.sub(r'"[^"]*"', ",", text)
    return [part.strip() for part in [*phrases, *rest.split(",")] if part.strip()]


def loose_words(name: str) -> tuple[str, ...]:
    """A correspondent name's words in order, folded, without legal forms and single letters."""
    words = _words(_fold(" ".join(unicodedata.normalize("NFKC", name).casefold().split())))
    return tuple(w for w in words if w not in _LEGAL_FORMS and len(w) > 1)


def _leading_words(words: tuple[str, ...], own: tuple[str, ...]) -> bool:
    """One name starts with all the words of the other, which is long enough to mean something."""
    short, long = sorted((words, own), key=len)
    return len("".join(short)) >= _MIN_LEADING and _same_words(short, long[: len(short)])


def _written_together(words: tuple[str, ...], own: tuple[str, ...]) -> bool:
    joined, other = "".join(words), "".join(own)
    return len(words) != len(own) and _near(joined, other)


def _same_words(a: tuple[str, ...], b: tuple[str, ...]) -> bool:
    return len(a) == len(b) and all(_near(x, y) for x, y in zip(a, b))


def _near(a: str, b: str) -> bool:
    """Equal, or one letter apart in a word long enough that a slip is likelier than another word."""
    if a == b:
        return True
    return min(len(a), len(b)) >= _MIN_SLIP and _one_edit(a, b)


def _one_edit(a: str, b: str) -> bool:
    """One letter replaced, added or dropped, or two neighbours swapped.

    Stricter than the similarity ratio of hybrid.agreement(): a ratio would
    let two different short names through as well.
    """
    if len(a) > len(b):
        a, b = b, a
    i = 0
    while i < len(a) and a[i] == b[i]:
        i += 1
    if len(a) == len(b):
        return a[i + 1 :] == b[i + 1 :] or (a[i : i + 2] == b[i : i + 2][::-1] and a[i + 2 :] == b[i + 2 :])
    return a[i:] == b[i + 1 :]


# --- Lists from Paperless --------------------------------------------------------


@dataclass
class Catalog:
    """What exists in Paperless, as the fill token sees it; objects by PAPERLESS_FILL field name."""

    objects: dict[str, list[dict]]
    custom_fields: list[dict]
    fetched: float = field(default_factory=time.monotonic)
    indexes: dict[str, NameIndex] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for field_name in KINDS:
            self.indexes[field_name] = NameIndex(self.objects.get(field_name, []), field_name)

    def names(self, field_name: str, leave_out: tuple[str, ...] = ()) -> list[str]:
        skip = {name.casefold() for name in leave_out if name}
        names = {o["name"] for o in self.objects.get(field_name, []) if o.get("name") and o["name"].casefold() not in skip}
        return sorted(names, key=str.casefold)

    def named(self, field_name: str, name: str) -> dict | None:
        """The object of exactly that name, case aside."""
        wanted = name.strip().casefold()
        return next((o for o in self.objects.get(field_name, []) if str(o.get("name", "")).casefold() == wanted), None)

    def name_of(self, field_name: str, object_id: Any) -> Any:
        """An object's name for the dry run; its id if the token can't see it, None for none."""
        if object_id is None:
            return None
        for obj in self.objects.get(field_name, []):
            if obj.get("id") == object_id:
                return obj.get("name")
        return object_id

    def custom_names(self) -> dict[Any, Any]:
        return {d.get("id"): d.get("name") for d in self.custom_fields}

    def add(self, field_name: str, obj: dict) -> None:
        self.objects.setdefault(field_name, []).append(obj)
        self.indexes[field_name].add(obj)


_CATALOGS: dict[tuple[str, str], Catalog] = {}
_CATALOG_LOCK = threading.Lock()
# Held while the lists are fetched, so parallel uploads wait for one fetch.
_FETCH_LOCK = threading.Lock()
_CREATE_LOCK = threading.Lock()


def make_client(url: str, token: str) -> PaperlessClient:
    """The client of the fill user; a seam for the tests."""
    return PaperlessClient(url, token, token_setting="PAPERLESS_FILL_TOKEN")


# The fill user's client per Paperless address, shared by both inputs like the lists.
_FILL_CLIENTS: dict[str, Any] = {}


def close_clients() -> None:
    """Close the fill user's clients: the service or the dry run is ending."""
    with _CATALOG_LOCK:
        clients = list(_FILL_CLIENTS.values())
        _FILL_CLIENTS.clear()
    for client in clients:
        client.close()


# --- Request and answer ----------------------------------------------------------


def user_prompt(fill: PaperlessFill) -> str:
    """The user's own prompt from PAPERLESS_FILL_PROMPT_FILE, else the built-in one.

    Read for every document, so an edit applies without a restart.
    """
    try:
        text = read_prompt(fill.prompt_file)
    except OSError:
        text = ""
    return text or DEFAULT_PROMPT


_HINTS = {
    "date": "a date as YYYY-MM-DD",
    "boolean": "true or false",
    "integer": "a whole number",
    "float": "a number with a decimal point and no thousands separators",
    "monetary": "an amount with its ISO currency code, such as EUR12.50",
    "url": "a web address",
}


def _hint(definition: dict) -> str:
    if definition.get("data_type") == "select":
        return "one of " + json.dumps([label for _, label in _options(definition)], ensure_ascii=False)
    return _HINTS.get(definition.get("data_type"), "text")


def _options(definition: dict) -> list[tuple[Any, str]]:
    """(the value Paperless stores, label) of a select field's options.

    Paperless 2.15 and later keep option ids; older ones the position.
    """
    options = (definition.get("extra_data") or {}).get("select_options") or []
    return [
        (o.get("id"), o.get("label", "")) if isinstance(o, dict) else (position, str(o))
        for position, o in enumerate(options)
    ]


def custom_definitions(fill: PaperlessFill, catalog: Catalog, warn: bool = False) -> list[dict]:
    """The configured custom fields that exist and can be filled, in the configured order.

    `warn`: name the ones that can't be filled in the log (names are settings, not document content).
    """
    by_name = {d.get("name", "").casefold(): d for d in catalog.custom_fields}
    found = []
    for name in fill.custom_fields:
        definition = by_name.get(name.casefold())
        if definition is None:
            if warn:
                log.warning("custom field not found in Paperless, not filled", extra={"custom_field": name})
        elif definition.get("data_type") not in CUSTOM_TYPES:
            if warn:
                log.warning(
                    "custom field type can't be filled",
                    extra={"custom_field": name, "data_type": definition.get("data_type")},
                )
        elif definition not in found:
            found.append(definition)
    return found


def build_request(fill: PaperlessFill, catalog: Catalog) -> tuple[str, dict]:
    """The system prompt (the user's, then the rules and lists) and the answer's schema.

    Nothing of the document goes in here, so the prompt stays the same from
    one document to the next and a provider can cache it.
    """
    nullable = {"type": ["string", "null"]}
    properties: dict[str, Any] = {}
    rules = []
    lists = []
    if "title" in fill.fields:
        properties["title"] = {"type": "string"}
        rules.append("- title: the document's title; empty if you can't tell.")
    if "created" in fill.fields:
        properties["document_date"] = nullable
        rules.append("- document_date: the document's own date as YYYY-MM-DD, or null when the text doesn't state one.")
    for field_name, label, empty in (
        ("tags", "tags", "an empty list"),
        ("correspondent", "correspondents", "null"),
        ("document_type", "document types", "null"),
    ):
        if field_name not in fill.fields:
            continue
        properties[field_name] = {"type": "array", "items": {"type": "string"}} if field_name == "tags" else nullable
        if fill.restricted(field_name):
            rules.append(f"- {field_name}: only names from the existing {label} below, written as listed; {empty} if none fits.")
        elif field_name == "correspondent":
            rules.append(
                "- correspondent: a name from the existing correspondents below, written as listed, when one is the sender,"
                " also when the text names a longer or shorter form, a branch or a subsidiary of it; a new name only when none fits."
            )
        else:
            rules.append(
                f"- {field_name}: a name from the existing {label} below when one means the same; a new name only when none fits."
            )
        leave_out = (fill.marker_tag, fill.unfilled_tag) if field_name == "tags" else ()
        lists.append(f"Existing {label}: {json.dumps(catalog.names(field_name, leave_out), ensure_ascii=False)}")
    definitions = custom_definitions(fill, catalog) if "custom_fields" in fill.fields else []
    if definitions:
        properties["custom_fields"] = {
            "type": "object",
            "properties": {d["name"]: nullable for d in definitions},
            "required": [d["name"] for d in definitions],
            "additionalProperties": False,
        }
        rules.append("- custom_fields: for each field the value the document gives, or null when it gives none:")
        rules += [f"  - {d['name']}: {_hint(d)}" for d in definitions]
    schema = {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}
    framing = "\n".join(
        [
            "",
            "## The answer",
            "Answer with one JSON object with exactly these keys; anything else the instructions above ask for is left out:",
            *rules,
            "",
            *lists,
        ]
    )
    return user_prompt(fill).rstrip() + "\n" + framing, schema


def _clean_text(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    # Format characters (a right-to-left override, say) could make a title read
    # differently from what it is.
    text = "".join(ch for ch in value if unicodedata.category(ch) not in ("Cf", "Cc"))
    return " ".join(text.split())[:limit].strip()


def document_date(value: Any) -> str | None:
    """A real date, not before 1900 and not in the future."""
    found = normalize_date(value)
    if found is None:
        return None
    parsed = date.fromisoformat(found)
    if parsed.year < 1900 or parsed > date.today() + timedelta(days=1):
        return None
    return found


@dataclass
class Proposal:
    """What the model proposed, as names; the guard maps them to ids later."""

    title: str = ""
    created: str | None = None
    tags: list[str] = field(default_factory=list)
    correspondent: str = ""
    document_type: str = ""
    custom_fields: dict[str, Any] = field(default_factory=dict)

    @property
    def empty(self) -> bool:
        return not (self.title or self.created or self.tags or self.correspondent or self.document_type or self.custom_fields)

    @classmethod
    def from_answer(cls, answer: Any, fill: PaperlessFill) -> "Proposal":
        """Only the fields switched on; extra keys (a language, say) are ignored."""
        if not isinstance(answer, dict):
            raise ValueError("the answer is not a JSON object")
        on = fill.fields
        tags = answer.get("tags") if "tags" in on else None
        cleaned = [_clean_text(tag, MAX_TEXT_VALUE) for tag in tags] if isinstance(tags, list) else []
        custom = answer.get("custom_fields") if "custom_fields" in on else None
        return cls(
            title=_clean_text(answer.get("title"), MAX_TITLE) if "title" in on else "",
            created=document_date(answer.get("document_date")) if "created" in on else None,
            tags=list(dict.fromkeys(tag for tag in cleaned if tag)),
            correspondent=_clean_text(answer.get("correspondent"), MAX_TEXT_VALUE) if "correspondent" in on else "",
            document_type=_clean_text(answer.get("document_type"), MAX_TEXT_VALUE) if "document_type" in on else "",
            custom_fields={k: v for k, v in custom.items() if v not in (None, "")} if isinstance(custom, dict) else {},
        )


# --- Custom field values ---------------------------------------------------------

_TRUE = {"true", "yes", "ja", "1", "y", "x"}
_FALSE = {"false", "no", "nein", "0", "n"}
_CURRENCY_SIGNS = {"€": "EUR", "$": "USD", "£": "GBP", "¥": "JPY"}
# ISO 4217 codes in common use; any other three capitals ("NET", "VAT") are words.
_CURRENCIES = frozenset(
    "EUR USD GBP CHF JPY CNY AUD CAD NZD SEK NOK DKK ISK PLN CZK HUF RON BGN TRY RUB UAH "
    "INR KRW SGD HKD TWD THB MXN BRL ARS ZAR ILS AED SAR".split()
)
_AMOUNT = re.compile(r"\d[\d.,' ]*")
# A minus (hyphen or U+2212) right before the digits or before the currency
# ("-€12.50", "-EUR 12.50"), or right after an amount with two decimals
# ("12,50-"). "12,-", "49,--" and "50-Euro" are whole positive amounts.
# Parentheses are left alone: "(12.50)" is as often a note as a negative.
_MINUS = "-\u2212"
_MINUS_BEFORE = re.compile(rf"(?:(?<!\w)[{_MINUS}]([€$£¥]|[A-Z]{{3}})\s*|[{_MINUS}])$")
_MINUS_AFTER = re.compile(rf"(?<=\d[.,]\d\d)[{_MINUS}](?![{_MINUS}\w])")
# Paperless keeps integers in a 32-bit column.
_MAX_INT = 2**31 - 1


def _number(text: str) -> float | None:
    """A number written with a decimal comma or point and maybe thousands separators."""
    text = text.replace(" ", "").replace("'", "")
    if "," in text and "." in text:
        decimal = "," if text.rfind(",") > text.rfind(".") else "."
        text = text.replace("." if decimal == "," else ",", "").replace(decimal, ".")
    elif re.fullmatch(r"-?[1-9]\d{0,2}([.,]\d{3})+", text):
        # "1.234" or "1,234": thousands, as amounts are written in Germany or
        # the US; a decimal with exactly three places is rare in documents.
        text = re.sub(r"[.,]", "", text)
    else:
        text = text.replace(",", ".")
    try:
        return float(text)
    except ValueError:
        return None


def _negative(text: str, amount: re.Match) -> bool:
    """Whether a minus belongs to the amount: before it or its currency, or right after it."""
    before = _MINUS_BEFORE.search(text[: amount.start()])
    if before and before.group(1) in (None, *_CURRENCY_SIGNS, *_CURRENCIES):
        return True
    # "12,50-", but not "12,-", "12-15" (a range) or "12,50-15,00".
    return bool(_MINUS_AFTER.match(text, amount.start() + len(amount.group(0).rstrip())))


def custom_value(definition: dict, raw: Any) -> Any:
    """The value in the form Paperless takes for the field's type; None if it doesn't fit."""
    kind = definition.get("data_type")
    if isinstance(raw, bool):
        raw = "true" if raw else "false"
    text = str(raw).strip() if isinstance(raw, (str, int, float)) else ""
    if not text:
        return None
    if kind in ("string", "longtext"):
        return _clean_text(text, MAX_TEXT_VALUE) if kind == "string" else text
    if kind == "url":
        return text if re.fullmatch(r"https?://\S+", text) else None
    if kind == "date":
        return normalize_date(text)
    if kind == "boolean":
        lowered = text.casefold()
        return True if lowered in _TRUE else False if lowered in _FALSE else None
    if kind in ("integer", "float"):
        if kind == "float" and re.fullmatch(r"-?\d+[.,]\d+", text):
            # One separator is the decimal one here, also with three places:
            # "1.234" is a meter reading or a rate, not an amount.
            return float(text.replace(",", "."))
        number = _number(text)
        if number is None:
            return None
        if kind == "float":
            return number
        return int(number) if number.is_integer() and abs(number) <= _MAX_INT else None
    if kind == "monetary":
        codes = [code for code in re.findall(r"(?<![A-Za-z])[A-Z]{3}(?![A-Za-z])", text) if code in _CURRENCIES]
        currency = codes[0] if codes else next((c for s, c in _CURRENCY_SIGNS.items() if s in text), "")
        amount = _AMOUNT.search(text)
        number = _number(amount.group(0).strip()) if amount else None
        if number is None:
            return None
        if number and _negative(text, amount):
            number = -number
        return f"{currency}{number:.2f}"
    if kind == "select":
        wanted = name_keys(text, "select")[1]
        return next((value for value, label in _options(definition) if name_keys(label, "select")[1] == wanted), None)
    return None


# --- Filling one document --------------------------------------------------------


@dataclass
class Resolved:
    """A proposal mapped onto Paperless: ids to set, and what was left out or created."""

    fields: dict[str, Any] = field(default_factory=dict)
    tag_ids: list[int] = field(default_factory=list)
    # field -> names left out: they matched nothing (restricted kinds) or
    # several correspondents equally well.
    dropped: dict[str, list[str]] = field(default_factory=dict)
    # field -> names to create (dry run) or the ids created.
    created: dict[str, list[Any]] = field(default_factory=dict)
    custom: dict[int, Any] = field(default_factory=dict)


class Filler:
    """Fills in the documents of one Paperless input."""

    def __init__(self, settings: Settings, profile: Profile, input_client) -> None:
        self.fill = settings.paperless_fill
        self.settings = settings
        self.input_client = input_client
        if self.fill.token:
            url = profile.paperless.url
            with _CATALOG_LOCK:
                if url not in _FILL_CLIENTS:
                    _FILL_CLIENTS[url] = make_client(url, self.fill.token)
                self.client = _FILL_CLIENTS[url]
            self._key = (url, self.fill.token)
        else:
            self.client = input_client
            self._key = (profile.paperless.url, profile.paperless.token)
        # Clients (by id) whose bulk_edit was refused: their tags go in by PATCH.
        self._patch_tags: set[int] = set()

    @property
    def shares_client(self) -> bool:
        """Whether the fill acts as the input's own user, so one PATCH can also carry the content."""
        return self.client is self.input_client

    def _cached(self) -> Catalog | None:
        with _CATALOG_LOCK:
            known = _CATALOGS.get(self._key)
        return known if known is not None and time.monotonic() - known.fetched < CATALOG_SECONDS else None

    def catalog(self) -> Catalog:
        """The lists, fetched at most every CATALOG_SECONDS per Paperless user."""
        if (known := self._cached()) is not None:
            return known
        with _FETCH_LOCK:
            # Another upload may have fetched them while this one waited.
            if (known := self._cached()) is not None:
                return known
            objects = {
                field_name: self.client.objects(KINDS[field_name], full_perms=False)
                for field_name in KINDS
                if field_name == "tags" or field_name in self.fill.fields
            }
            custom = self.client.custom_fields() if "custom_fields" in self.fill.fields else []
            catalog = Catalog(objects, custom)
            with _CATALOG_LOCK:
                first = self._key not in _CATALOGS
                _CATALOGS[self._key] = catalog
        if first:
            custom_definitions(self.fill, catalog, warn=True)
        return catalog

    def analyse(self, pages: list[Page], chat, catalog: Catalog | None = None) -> tuple[Proposal | None, str]:
        """The model's proposal, or None and why not.

        A paused or unreachable provider and an unreachable Paperless raise:
        the file then waits in the inbox. An answer that is no use for this
        one document gives None: it is uploaded without the fields.
        """
        request, reason = self.prepare(pages, catalog)
        if request is None:
            return None, reason
        try:
            answer = chat.chat_json(*request, "paperless_fill")
        except (ApiLimitError, ApiUnavailable):
            raise
        except ApiError as exc:
            # A refusal, a cut-off or malformed answer, a request the
            # provider won't take for this document.
            return None, f"no usable answer: {str(exc)[:200]}"
        return self.interpret(answer)

    def prepare(self, pages: list[Page], catalog: Catalog | None = None) -> tuple[tuple[str, str, dict] | None, str]:
        """(system, text, schema) to ask the model, or None and why there is nothing to ask."""
        if sum(page.text_chars() for page in pages) < MIN_TEXT_CHARS:
            return None, "too little text"
        try:
            catalog = catalog or self.catalog()
        except (PaperlessError, PaperlessForbidden) as exc:
            # Not an outage: an answer retrying won't change, such as a user
            # without view permission for correspondents, or an old Paperless
            # without custom fields. Waiting would hold up every upload.
            return None, f"lists not readable: {str(exc)[:200]}"
        system, schema = build_request(self.fill, catalog)
        if not schema["properties"]:
            # Only custom fields, and none of them found in Paperless: nothing to ask for.
            return None, "nothing to fill"
        return (system, document_text(pages, self.settings.metadata_max_chars), schema), ""

    def interpret(self, answer: Any) -> tuple[Proposal | None, str]:
        """The proposal in the model's answer, or None and why it is no use."""
        try:
            proposal = Proposal.from_answer(answer, self.fill)
        except ValueError as exc:
            return None, str(exc)
        if proposal.empty:
            return None, "nothing in the answer"
        return proposal, ""

    def _share_with(self, document: dict) -> tuple[int, ...]:
        """Who else gets to see what the fill user creates for this document: its owner."""
        owner = document.get("owner")
        return (owner,) if not self.shares_client and isinstance(owner, int) else ()

    def _object(self, catalog: Catalog, field_name: str, name: str, share_with: tuple[int, ...], exact: bool = False) -> dict:
        """The object of that name, created if there is none; `exact`: a similar name is another one."""

        def find(known: Catalog) -> dict | None:
            return known.named(field_name, name) if exact else known.indexes[field_name].find(name)

        # Two documents at once must not create the same name twice.
        with _CREATE_LOCK:
            obj = find(catalog)
            if obj is not None:
                return obj
            try:
                obj = self.client.create(KINDS[field_name], name, share_with)
            except PaperlessError:
                # Paperless refuses a second object of a name: someone created
                # it since the lists were read. Take that one.
                obj = find(Catalog({field_name: self.client.objects(KINDS[field_name], full_perms=False)}, []))
                if obj is None:
                    raise
            catalog.add(field_name, obj)
            return obj

    def resolve(self, proposal: Proposal, catalog: Catalog, create: bool, share_with: tuple[int, ...] = ()) -> Resolved:
        """Map names to existing objects; create the unmatched ones of unrestricted kinds when `create`."""
        result = Resolved()
        if proposal.title:
            result.fields["title"] = proposal.title
        if proposal.created:
            result.fields["created"] = proposal.created
        for field_name in ("correspondent", "document_type", "tags"):
            if field_name == "tags":
                names = proposal.tags
            else:
                names = [getattr(proposal, field_name)] if getattr(proposal, field_name) else []
            ids = []
            for name in names:
                obj, ambiguous = catalog.indexes[field_name].lookup(name)
                if obj is None:
                    if ambiguous or self.fill.restricted(field_name):
                        result.dropped.setdefault(field_name, []).append(name)
                        continue
                    if not create:
                        result.created.setdefault(field_name, []).append(name)
                        continue
                    try:
                        obj = self._object(catalog, field_name, name, share_with)
                    except PaperlessForbidden as exc:
                        # The user may not add this kind: the other fields still go in.
                        log.warning("paperless object not created", extra={"kind": KINDS[field_name], "error": str(exc)[:300]})
                        result.dropped.setdefault(field_name, []).append(name)
                        continue
                    result.created.setdefault(field_name, []).append(obj["id"])
                ids.append(obj["id"])
            if field_name == "tags":
                result.tag_ids = list(dict.fromkeys(ids))
            elif ids:
                result.fields[field_name] = ids[0]
        definitions = {d["name"].casefold(): d for d in custom_definitions(self.fill, catalog)}
        for name, raw in proposal.custom_fields.items():
            definition = definitions.get(str(name).casefold())
            value = custom_value(definition, raw) if definition else None
            if value is not None:
                result.custom[definition["id"]] = value
        return result

    def _own_tags(self, catalog: Catalog, names: list[str], share_with: tuple[int, ...]) -> list[int]:
        """Ids of the tags Documentbutler sets itself (marker, unfilled, progress), created if missing.

        By their exact name: a run looks for them that way to skip what is done.
        """
        return [self._object(catalog, "tags", name, share_with, exact=True)["id"] for name in names if name]

    def apply(self, document_id: int, proposal: Proposal | None, content: str | None = None) -> bool:
        """Write the proposal (None: only the unfilled tag) in one PATCH; True if `content` went with it.

        Nothing here fails the file: the document exists in Paperless either way.
        """
        try:
            self.write(document_id, proposal, content)
        except (PaperlessError, PaperlessUnavailable) as exc:
            # A 403: the fill user may not change this document (yet).
            log.warning("paperless fields not filled", extra={"document": document_id, "error": str(exc)[:300]})
            return self._mark_unfilled(document_id, content)
        return content is not None

    def write(self, document_id: int, proposal: Proposal | None, content: str | None = None, choice: RunChoice | None = None) -> None:
        """One PATCH: the proposal, cut to `choice` for the document as it is now, and the choice's own tags.

        PaperlessError and PaperlessUnavailable go to the caller.
        """
        choice = choice or RunChoice()
        current = self.client.document(document_id)
        catalog = self.catalog()
        own_names = choice.own_names(self.fill, proposal is not None)
        if proposal is not None:
            proposal = choice.restrict(proposal, current, catalog)
        share = self._share_with(current)
        resolved = self.resolve(proposal, catalog, create=True, share_with=share) if proposal else Resolved()
        own = self._own_tags(catalog, own_names, share)
        fields = dict(resolved.fields)
        if resolved.custom:
            values = {item["field"]: item.get("value") for item in current.get("custom_fields") or [] if "field" in item}
            values.update(resolved.custom)
            fields["custom_fields"] = [{"field": key, "value": value} for key, value in values.items()]
        if content is not None:
            fields["content"] = content
        try:
            if fields:
                self.client.update_document(document_id, fields)
        except PaperlessError as exc:
            if "custom_fields" not in fields:
                raise
            # One value Paperless won't take must not cost the title and the rest.
            log.warning("paperless custom fields not accepted", extra={"document": document_id, "error": str(exc)[:300]})
            del fields["custom_fields"]
            resolved.custom.clear()
            if fields:
                self.client.update_document(document_id, fields)
        # Tags after the fields: the marker only goes on once they are in.
        self._add_tags(self.client, document_id, [*resolved.tag_ids, *own], current.get("tags"))
        log.info(
            "paperless fields filled" if proposal else "paperless document marked unfilled",
            extra={
                "document": document_id,
                "fields": sorted(k for k in fields if k not in ("content", "custom_fields")),
                "tags": len(resolved.tag_ids),
                "custom_fields": len(resolved.custom),
                "dropped": sum(len(names) for names in resolved.dropped.values()),
                "new_objects": resolved.created,
            },
        )

    def _mark_unfilled(self, document_id: int, content: str | None) -> bool:
        """After a failed PATCH: the unfilled tag (and the content) as the input's own user."""
        try:
            current = self.input_client.document(document_id)
            own: list[int] = []
            try:
                own = self._own_tags(self.catalog(), [self.fill.unfilled_tag, self.fill.marker_tag], self._share_with(current))
            except (PaperlessError, PaperlessUnavailable) as exc:
                # The content still goes in, without the tags.
                log.warning("paperless unfilled tag not available", extra={"document": document_id, "error": str(exc)[:300]})
            if content is not None:
                self.input_client.update_document(document_id, {"content": content})
            self._add_tags(self.input_client, document_id, own, current.get("tags"))
        except (PaperlessError, PaperlessUnavailable) as exc:
            log.warning("paperless document not marked unfilled", extra={"document": document_id, "error": str(exc)[:300]})
            return False
        log.info("paperless document marked unfilled", extra={"document": document_id, "tags": len(own)})
        return content is not None

    def _add_tags(self, client, document_id: int, add: list[int], present: Any) -> None:
        """Add tags without sending the whole list, so tags set meanwhile (by a user or a workflow) stay.

        `present`: the document's tags as read before. They need no request:
        adding a tag the document has changes nothing.
        """
        have = set(_union(present, []))
        add = [tag for tag in dict.fromkeys(add) if tag not in have]
        if not add:
            return
        if id(client) not in self._patch_tags:
            try:
                client.modify_tags([document_id], add=add, remove=[])
                return
            except (PaperlessError, PaperlessForbidden) as exc:
                # bulk_edit may be refused where a PATCH of the one document is
                # allowed: then for the rest of this run, without asking again,
                # read the tags as late as possible and write the whole list.
                log.warning("paperless tags added by patch", extra={"document": document_id, "error": str(exc)[:300]})
                self._patch_tags.add(id(client))
        current = client.document(document_id)
        client.update_document(document_id, {"tags": _union(current.get("tags"), add)})


def own_tag_names(fill: PaperlessFill, filled: bool) -> list[str]:
    """The tags Documentbutler adds itself: the marker, and the unfilled tag when nothing was filled."""
    return [fill.marker_tag] if filled else [fill.marker_tag, fill.unfilled_tag]


@dataclass(frozen=True)
class RunChoice:
    """What one run over existing documents may change (`documentbutler fill`)."""

    # None: every field of PAPERLESS_FILL.
    fields: frozenset[str] | None = None
    # Leave values the document already has; tags are only ever added anyway.
    only_empty: bool = False
    # Set for a run that writes: a document done gets this tag instead of the marker.
    progress_tag: str = ""

    def own_names(self, fill: PaperlessFill, filled: bool) -> list[str]:
        """The tags this run adds itself: the progress tag, or the unfilled tag when nothing was filled."""
        if not self.progress_tag:
            return own_tag_names(fill, filled)
        return [self.progress_tag] if filled else [fill.unfilled_tag]

    def restrict(self, proposal: Proposal, document: dict, catalog: Catalog) -> Proposal:
        """The proposal without the fields this run leaves alone."""
        keep = {name for name in FILL_FIELDS if self.fields is None or name in self.fields}
        if self.only_empty:
            # Paperless always has a date and starts the title as the file
            # name: a title still equal to it counts as empty, the date never.
            keep.discard("created")
            if not _title_is_file_name(document):
                keep.discard("title")
            for field_name in ("correspondent", "document_type"):
                if document.get(field_name) is not None:
                    keep.discard(field_name)
        custom = proposal.custom_fields if "custom_fields" in keep else {}
        if custom and self.only_empty:
            names = catalog.custom_names()
            filled = {
                str(names.get(item.get("field"), "")).casefold()
                for item in document.get("custom_fields") or []
                if item.get("value") not in (None, "")
            }
            custom = {name: value for name, value in custom.items() if str(name).casefold() not in filled}
        return Proposal(
            title=proposal.title if "title" in keep else "",
            created=proposal.created if "created" in keep else None,
            tags=proposal.tags if "tags" in keep else [],
            correspondent=proposal.correspondent if "correspondent" in keep else "",
            document_type=proposal.document_type if "document_type" in keep else "",
            custom_fields=dict(custom),
        )


def _title_is_file_name(document: dict) -> bool:
    """Whether the title is still what Paperless takes from the file name (or nothing)."""
    title = str(document.get("title") or "").strip()
    stem = PurePath(str(document.get("original_file_name") or "")).stem
    return not title or title.casefold() == stem.strip().casefold()


def _union(current: Any, add: list[int]) -> list[int]:
    """The document's tags (PAPERLESS_TAGS, workflow tags) plus `add`."""
    tags = [t for t in current if isinstance(t, int)] if isinstance(current, list) else []
    return list(dict.fromkeys([*tags, *add]))


# --- Dry run ---------------------------------------------------------------------


def content_page(document: dict) -> Page:
    """A Paperless document's content as the one page the model reads."""
    return Page(index=0, markdown=str(document.get("content") or ""), header="", footer="", has_images=False)


def dry_run(filler: Filler, document_ids: list[int], chat, choice: RunChoice | None = None) -> Iterator[dict]:
    """Current and proposed values of existing documents, one by one; writes nothing to Paperless."""
    choice = choice or RunChoice()
    catalog = filler.catalog()
    for document_id in document_ids:
        try:
            current = filler.client.document(document_id)
        except (PaperlessError, PaperlessForbidden) as exc:
            # Such as a 404 or 403: no such document, or the token may not see it.
            yield {"document": document_id, "error": str(exc)[:300]}
            continue
        proposal, reason = filler.analyse([content_page(current)], chat, catalog)
        entry: dict[str, Any] = {"document": document_id, "current": _current(current, catalog), "proposed": None}
        if proposal is None:
            entry["unfilled"] = reason
        else:
            proposal = choice.restrict(proposal, current, catalog)
            resolved = filler.resolve(proposal, catalog, create=False)
            entry["proposed"] = _proposed(resolved, proposal, catalog, filler.fill)
        own = choice.own_names(filler.fill, proposal is not None)
        entry["result"] = _result(entry["current"], entry["proposed"], catalog, own)
        yield entry


def _current(document: dict, catalog: Catalog) -> dict:
    custom_names = catalog.custom_names()
    return {
        "title": document.get("title"),
        "created": str(document.get("created") or "")[:10] or None,
        "tags": [catalog.name_of("tags", t) for t in document.get("tags") or []],
        "correspondent": catalog.name_of("correspondent", document.get("correspondent")),
        "document_type": catalog.name_of("document_type", document.get("document_type")),
        "custom_fields": {custom_names.get(i.get("field"), i.get("field")): i.get("value") for i in document.get("custom_fields") or []},
    }


def _result(current: dict, proposed: dict | None, catalog: Catalog, own_names: list[str]) -> dict:
    """The document as `apply` would leave it: the proposal over the current values, tags added to."""
    proposed = proposed or {}
    out = dict(current, custom_fields={**current["custom_fields"], **proposed.get("custom_fields", {})})
    for field_name in ("title", "created", "correspondent", "document_type"):
        if proposed.get(field_name) is not None:
            out[field_name] = proposed[field_name]
    own = [_own_tag(catalog, name) for name in own_names if name]
    out["tags"] = list(dict.fromkeys([*current["tags"], *proposed.get("tags", []), *own]))
    return out


def _own_tag(catalog: Catalog, name: str) -> str:
    """The name of an existing tag as Paperless spells it, or the name marked as new."""
    obj = catalog.named("tags", name)
    return obj["name"] if obj is not None else f"{name} (new)"


def _proposed(resolved: Resolved, proposal: Proposal, catalog: Catalog, fill: PaperlessFill) -> dict:
    out: dict[str, Any] = {}
    if "title" in fill.fields:
        out["title"] = resolved.fields.get("title")
    if "created" in fill.fields:
        out["created"] = resolved.fields.get("created")
    if "tags" in fill.fields:
        out["tags"] = [catalog.name_of("tags", t) for t in resolved.tag_ids] + [f"{n} (new)" for n in resolved.created.get("tags", [])]
    for field_name in ("correspondent", "document_type"):
        if field_name in fill.fields:
            if field_name in resolved.fields:
                out[field_name] = catalog.name_of(field_name, resolved.fields[field_name])
            else:
                new = resolved.created.get(field_name)
                out[field_name] = f"{new[0]} (new)" if new else None
    if "custom_fields" in fill.fields:
        custom_names = catalog.custom_names()
        out["custom_fields"] = {custom_names.get(k, k): v for k, v in resolved.custom.items()}
    if resolved.dropped:
        out["left_out"] = resolved.dropped
    return out
