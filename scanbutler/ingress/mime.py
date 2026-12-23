"""Read raw mails as they really are: broken headers, unknown charsets, missing boundaries.

Not with the email package's parser: it copies a large mail several times and
its modern policy raises on headers that every mail program shows. Parts are
kept as positions in the raw mail and decoded when they are read.

IMAP builds the same Part tree from the server's description of a mail, so
names, text and keys come out the same whichever way a mail was read.
"""

from __future__ import annotations

import binascii
import codecs
import html
import mimetypes
import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import getaddresses, parsedate_to_datetime
from functools import partial
from itertools import islice
from urllib.parse import unquote, unquote_to_bytes

from . import model
from .model import Attachment, Item, ItemError, MailBody, Ref

# A mail nested or split further than this was made to cause trouble.
MAX_DEPTH = 30
MAX_PARTS = 2000
_MAX_HEADERS = 2**20
_MAX_VALUE = 64 * 1024
_MAX_TEXT = 5 * 2**20
_MAX_IMAGES = 50 * 2**20

_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")
# Python calls them text encodings, but no mail uses them and decoding some takes very long.
_NO_CHARSETS = {"punycode", "idna", "undefined", "unicode-escape", "raw-unicode-escape", "unicode_escape", "raw_unicode_escape"}


def raw_limit() -> int:
    """The most bytes to read for one file: base64 with its line breaks needs 37% more than the file."""
    return int(model.MAX_FILE_BYTES * 1.4) + 2**20


# ---- text ----------------------------------------------------------------


def to_text(data: bytes, charset: str = "") -> str:
    """Decode with the charset it claims, else with what it most likely is. Never fails."""
    name = charset.split("*")[0].strip().strip("\"'").lower()
    try:
        name = codecs.lookup(name).name if name else ""
    except (LookupError, ValueError):
        name = ""
    # What Windows programs label as Latin-1 or GB2312 is mostly the larger set.
    name = {"iso8859-1": "cp1252", "ascii": "", "gb2312": "gb18030"}.get(name, name)
    for candidate in (name, "utf-8"):
        if candidate and candidate not in _NO_CHARSETS:
            try:
                return data.decode(candidate).replace("\0", "")
            except (LookupError, ValueError):
                pass
    return data.decode("cp1252", "replace").replace("\0", "")


_WORD = re.compile(r"=\?([^?\s]{1,80})\?([bBqQ])\?([^?]*)\?=")


def _word_runs(value: str) -> Iterator[tuple[int, int, str]]:
    """Every run of encoded words (RFC 2047) with its text.

    Neighbours of the same charset are joined first: a character's bytes may be split between two."""
    start = end = -1
    chunks: list[tuple[str, bytes]] = []

    def text() -> str:
        return "".join(to_text(data, charset) for charset, data in chunks)

    for match in _WORD.finditer(value):
        charset, how, content = match[1].lower(), match[2].lower(), match[3].encode("utf-8", "replace")
        data = decode([content], "base64") if how == "b" else binascii.a2b_qp(content, header=True)
        if chunks and not value[end : match.start()].strip():
            if chunks[-1][0] == charset:
                chunks[-1] = (charset, chunks[-1][1] + data)
            else:
                chunks.append((charset, data))
        else:
            if chunks:
                yield start, end, text()
            start, chunks = match.start(), [(charset, data)]
        end = match.end()
    if chunks:
        yield start, end, text()


def _replace_words(value: str, replacement: Callable[[str], str]) -> str:
    out, last = [], 0
    for start, end, text in _word_runs(value):
        out += [value[last:start], replacement(text)]
        last = end
    return "".join([*out, value[last:]])


def one_line(value: str) -> str:
    return " ".join(_CONTROL.sub(" ", value).split())


def decode_words(value: str) -> str:
    """A header's text with its encoded words decoded, on one line."""
    return one_line(_replace_words(value, lambda text: text))


def addresses(value: str) -> str:
    """An address header as "Name <address>, ..."."""
    # A decoded name may hold commas and quotes, so it stands aside while the
    # header is taken apart.
    words: list[str] = []

    def aside(text: str) -> str:
        words.append(text)
        return f"\ue000{len(words) - 1}\ue001"

    value = _replace_words(value.replace("\ue000", "").replace("\ue001", ""), aside)

    def back(text: str) -> str:
        return one_line(re.sub("\ue000([0-9]+)\ue001", lambda match: words[int(match[1])], text))

    try:
        pairs = getaddresses([value], strict=False)
    except (RecursionError, ValueError, IndexError):  # thousands of nested brackets
        pairs = []
    found = []
    for name, address in pairs:
        name, address = back(name), back(address)
        if name or address:
            found.append(f"{name} <{address}>" if name and address else name or address)
    return ", ".join(found) or back(value)


def parse_date(value: str) -> datetime | None:
    """A date as mails and IMAP servers write it, with a time zone; None when it makes no sense."""
    try:
        date = parsedate_to_datetime(one_line(value))
        date = date if date.tzinfo else date.replace(tzinfo=UTC)
        return date if 1971 < date.astimezone(UTC).year < 9000 else None
    except (ValueError, TypeError, IndexError, OverflowError):
        return None


# ---- headers -------------------------------------------------------------

_HEADER = re.compile(rb"([!-9;-~]+)[ \t]*:(.*)", re.DOTALL)
_BLANK_LINE = re.compile(rb"\r?\n\r?\n")


class Headers:
    """A mail's or part's header fields, in their order; broken lines are left out."""

    def __init__(self, block: bytes) -> None:
        self.fields: list[tuple[str, str]] = []
        block = re.sub(rb"\r?\n[ \t]+", b" ", block[:_MAX_HEADERS].replace(b"\0", b""))
        for line in block.split(b"\n"):
            if match := _HEADER.match(line.rstrip(b"\r")):
                self.fields.append((match[1].decode("ascii").lower(), to_text(match[2][:_MAX_VALUE]).strip()))

    def get(self, name: str) -> str:
        """The first field of that name, or ""."""
        return next((value for field, value in self.fields if field == name), "")

    def joined(self, name: str) -> str:
        return ", ".join(value for field, value in self.fields if field == name)[:_MAX_VALUE]

    @property
    def received(self) -> datetime | None:
        """When the mail arrived: the topmost Received line, which the last server wrote, else its Date."""
        return parse_date(self.get("received").rpartition(";")[2]) or parse_date(self.get("date"))


Params = list[tuple[str, str]]
# Starts only where whitespace begins and never gives any back: a header full of it would take minutes otherwise.
_PARAM = re.compile(r"""(?:;|(?<![;\s])\s)\s*+([^=;\s"]++)\s*+=\s*+("(?:[^"\\]|\\.)*"|[^;]*)""")


def parse_value(value: str) -> tuple[str, Params]:
    """`attachment; filename="x.pdf"` as ("attachment", [("filename", "x.pdf")])."""
    head = re.match(r"[^;\s]*", value)
    params = []
    for match in _PARAM.finditer(value, head.end()):
        text = match[2].strip()
        if len(text) > 1 and text[0] == text[-1] == '"':
            text = re.sub(r'\\(["\\])', r"\1", text[1:-1])
        params.append((match[1].lower(), text.strip('"') if text.startswith('"') else text))
    return head[0].lower(), params


def param(params: Params, name: str) -> str:
    """One parameter's text, also when it is split and percent-encoded (RFC 2231) or holds encoded words."""
    pieces: dict[int, tuple[bool, str]] = {}
    plain = ""
    for key, value in params:
        base, star, rest = key.partition("*")
        if base != name:
            continue
        if not star:
            plain = plain or value
        elif match := re.fullmatch(r"([0-9]{0,4})(\*?)", rest):
            pieces.setdefault(int(match[1] or 0), (not match[1] or bool(match[2]), value))
    if not pieces:
        return decode_words(plain)
    charset, data = "", b""
    for number, (encoded, value) in sorted(pieces.items()):
        if encoded and number == 0 and value.count("'") >= 2:
            charset, _, value = value.split("'", 2)
        data += unquote_to_bytes(value) if encoded else value.encode("utf-8", "replace")
    return decode_words(to_text(data, charset))


# ---- content -------------------------------------------------------------

_NOT_BASE64 = bytes(set(range(256)) - set(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/="))


def _encoding(value: str) -> str:
    """The transfer encoding without what mailers put around it."""
    name = re.sub(r"[^a-z0-9]", "", value.split(";")[0].lower())
    return {"xuuencode": "uu", "uuencode": "uu", "xuue": "uu", "quotedprintable": "qp"}.get(name, name)


def _base64(chunks: Iterable[bytes]) -> Iterator[bytes]:
    """Skips everything foreign, and goes on after padding: some mailers encode a file in pieces."""

    def close(piece: bytes) -> bytes:
        # A single leftover character holds no whole byte.
        piece = piece[: len(piece) - (len(piece) % 4 == 1)]
        return binascii.a2b_base64(piece + b"=" * (-len(piece) % 4))

    open_piece = b""
    for number, chunk in enumerate(chunks):
        if number == 0 and chunk.lstrip()[:5] == b"%PDF-":  # labelled as base64, but sent as it is
            yield chunk
            yield from chunks
            return
        *closed, open_piece = (open_piece + chunk.translate(None, _NOT_BASE64)).split(b"=")
        for piece in closed:
            yield close(piece)
        whole = len(open_piece) & ~3
        yield binascii.a2b_base64(open_piece[:whole])
        open_piece = open_piece[whole:]
    yield close(open_piece)


def _uu(data: bytes) -> bytes:
    out = bytearray()
    started = False
    for line in data.splitlines():
        if not started:
            started = line.startswith(b"begin ")
        elif line.strip() == b"end":
            break
        elif line:
            try:
                out += binascii.a2b_uu(line)
            except binascii.Error:  # too many characters at the end, as some encoders add
                out += binascii.a2b_uu(line[: (((line[0] - 32) & 63) * 4 + 5) // 3])
    return bytes(out)


def limited(source: Iterable[bytes], limit: int) -> Iterator[bytes]:
    total = 0
    for chunk in source:
        total += len(chunk)
        if total > limit:
            raise too_large()
        yield chunk


def decode(chunks: Iterable[bytes], encoding: str) -> bytes:
    """Undo a transfer encoding; stops with ItemError as soon as the file is too large."""
    kind = _encoding(encoding)
    raw = limited(chunks, raw_limit())
    if kind == "base64":
        raw = _base64(raw)
    elif kind in ("qp", "uu"):
        data = b"".join(raw)
        try:
            raw = [_uu(data) if kind == "uu" else binascii.a2b_qp(data)]
        except binascii.Error:
            raise ItemError("An attachment is damaged and can't be decoded.") from None
    return b"".join(limited(raw, model.MAX_FILE_BYTES))


def too_large() -> ItemError:
    return ItemError(f"The file is larger than {model.MAX_FILE_BYTES // 2**20} MB.")


def decoded_size(octets: int, encoding: str) -> int | None:
    """About how large a part is once decoded, None if it can't be told; never more than it really is."""
    kind = _encoding(encoding)
    if not octets or kind not in ("base64", "qp", "uu"):
        return octets
    # Lines of 76 characters and a line break hold 57 bytes.
    return octets * 57 // 78 if kind == "base64" else None


# ---- parts ---------------------------------------------------------------


@dataclass(frozen=True)
class Part:
    number: str  # as in IMAP: 1, 2, 2.1, ...
    type: str  # image/png
    read: Callable[[], bytes] = bytes
    name: str = ""
    disposition: str = ""
    charset: str = ""
    cid: str = ""
    size: int | None = None
    children: tuple[Part, ...] = ()

    @property
    def is_text(self) -> bool:
        """Belongs to what the mail says, as opposed to a file with text in it."""
        return self.type in ("text/plain", "text/html") and not self.name and self.disposition != "attachment"

    def leaves(self) -> Iterator[Part]:
        """The parts with content. Attached mails (message/...) stay closed and are left out."""
        if self.type.startswith("multipart/"):
            for child in self.children:
                yield from child.leaves()
        elif not self.type.startswith("message/"):
            yield self


def part_type(value: str) -> str:
    return value if re.fullmatch(r"[^/\s]+/[^/\s]+", value) else "text/plain" if value in ("", "text") else "application/octet-stream"


def file_name(disposition: Params, content_type: Params) -> str:
    name = param(disposition, "filename") or param(content_type, "name") or param(content_type, "filename") or param(disposition, "name")
    return name[:1000]


def _boundary_lines(raw: bytes, start: int, end: int, boundary: bytes) -> Iterator[tuple[int, int, bool]]:
    """(start, end, whether it is the closing one) of the lines that separate parts."""
    needle = b"--" + boundary
    at = start
    while (at := raw.find(needle, at, end)) >= 0:
        after = at + len(needle)
        if at == start or raw[at - 1] == 10:
            line_end = raw.find(b"\n", after, end)
            line_end = end if line_end < 0 else line_end + 1
            rest = raw[after:line_end].strip()
            if rest in (b"", b"--"):
                yield at, line_end, rest == b"--"
        at = after


def _guess_boundary(raw: bytes, start: int, end: int) -> bytes:
    """The boundary of a multipart mail that doesn't name it, or names another: a "--" line that comes again."""
    lines = re.compile(rb"^--([^\s-][^\r\n]{0,200}|-+[^\s-][^\r\n]{0,200})\r?$", re.MULTILINE)
    for match in islice(lines.finditer(raw, start, end), 50):
        boundary = match[1].rstrip()
        if raw.find(b"\n--" + boundary, match.end(), end) >= 0:
            return boundary
    return b""


def _sections(raw: bytes, start: int, end: int, boundary: bytes) -> list[tuple[int, int]]:
    found = []
    begin = -1
    for at, line_end, closing in _boundary_lines(raw, start, end, boundary):
        if begin >= 0:
            # The line break before the boundary belongs to it.
            stop = at - 1 if at > begin and raw[at - 1 : at] == b"\n" else at
            found.append((begin, stop - 1 if stop > begin and raw[stop - 1 : stop] == b"\r" else stop))
        begin = -1 if closing else line_end
        if closing:
            break
        if len(found) > MAX_PARTS:
            raise ItemError("The mail has too many parts.")
    if begin >= 0:  # cut off, or the closing line is missing
        found.append((begin, end))
    return found


def parse(raw: bytes) -> tuple[Headers, Part]:
    """A raw mail as its headers and the tree of its parts."""
    count = 0

    def split_headers(start: int, end: int) -> tuple[Headers, int]:
        if raw[start : start + 2] == b"\r\n" or raw[start : start + 1] == b"\n":
            return Headers(b""), raw.index(b"\n", start) + 1
        blank = _BLANK_LINE.search(raw, start, end)
        if blank:
            return Headers(raw[start : min(blank.start(), start + _MAX_HEADERS)]), blank.end()
        return Headers(raw[start : min(end, start + _MAX_HEADERS)]), end

    def build(start: int, end: int, number: str, depth: int) -> tuple[Headers, Part]:
        nonlocal count
        count += 1
        if count > MAX_PARTS or depth > MAX_DEPTH:
            raise ItemError("The mail has too many parts.")
        headers, body = split_headers(start, end)
        content_type, type_params = parse_value(headers.get("content-type"))
        content_type = part_type(content_type)
        disposition, disposition_params = parse_value(headers.get("content-disposition"))
        if content_type.startswith("multipart/"):
            boundary = param(type_params, "boundary").encode("utf-8", "replace")
            sections = _sections(raw, body, end, boundary) if boundary else []
            if not sections and (guess := _guess_boundary(raw, body, end)):
                sections = _sections(raw, body, end, guess)
            if sections:
                children = tuple(
                    build(first, last, f"{number}.{n}" if number else str(n), depth + 1)[1] for n, (first, last) in enumerate(sections, 1)
                )
                return headers, Part(number, content_type, children=children)
            content_type = "text/plain"
        encoding = headers.get("content-transfer-encoding")

        def read() -> bytes:
            return decode((raw[at : min(at + 2**20, end)] for at in range(body, end, 2**20)), encoding)

        return headers, Part(
            number or "1",
            content_type,
            read,
            file_name(disposition_params, type_params),
            disposition,
            param(type_params, "charset"),
            headers.get("content-id").strip().strip("<>"),
            decoded_size(end - body, encoding),
        )

    return build(0, len(raw), "", 0)


# ---- the item ------------------------------------------------------------


def _texts(part: Part) -> tuple[str, str]:
    """What a part says as (plain, html); html is empty when it only has plain text."""
    if not part.type.startswith("multipart/"):
        if not part.is_text:
            return "", ""
        text = to_text(part.read()[:_MAX_TEXT], part.charset)
        return ("", text) if part.type == "text/html" else (text, "")
    found = [texts for texts in map(_texts, part.children) if texts[0].strip() or texts[1].strip()]
    if part.type == "multipart/alternative":
        # The same text several times; the last is the richest.
        return next((plain for plain, _ in found if plain), ""), next((rich for _, rich in reversed(found) if rich), "")
    plain = "\n".join(text for text, _ in found if text)
    if not any(rich for _, rich in found):
        return plain, ""
    return plain, "\n".join(rich or f"<pre>{html.escape(text)}</pre>" for text, rich in found)


def body(root: Part) -> MailBody:
    """The mail's text, and the pictures its HTML shows."""
    text, rich = _texts(root)
    images: dict[str, tuple[str, bytes]] = {}
    shown = html.unescape(rich)
    shown += unquote(shown)
    left = _MAX_IMAGES
    for part in root.leaves() if rich else ():
        kind = part.type if part.type.startswith("image/") else mimetypes.guess_type(part.name)[0] or ""
        if not kind.startswith("image/") or not part.cid or part.cid in images or f"cid:{part.cid}" not in shown:
            continue
        if part.size is not None and part.size > left:
            continue
        data = part.read()
        left -= len(data)
        images[part.cid] = (kind, data)
    return MailBody(text, rich, images)


def build_item(ref: Ref, headers: Headers, root: Part, received: datetime | None = None) -> Item:
    """The mail as an Item. Without any date in it, it counts as received now: better read once too often than lost."""
    sender = addresses(headers.get("from") or headers.get("sender"))
    subject = decode_words(headers.get("subject"))
    sent = parse_date(headers.get("date"))
    return Item(
        ref=ref,
        date=received or ref.date or headers.received or datetime.now(UTC),
        attachments=tuple(Attachment(part.number, part.name, part.read, part.size, part.type) for part in root.leaves() if not part.is_text),
        sender=sender,
        recipients=", ".join(filter(None, (addresses(headers.joined("to")), addresses(headers.joined("cc"))))),
        subject=subject,
        message_id=model.mail_id(headers.get("message-id"), sender, subject, sent.astimezone(UTC).isoformat() if sent else ""),
        body=partial(body, root),
    )


def parse_item(raw: bytes, ref: Ref, received: datetime | None) -> Item:
    """A whole raw mail as an Item; its attachments are decoded when they are read.

    `received`: when the server says it arrived; None takes it from the mail's headers."""
    return build_item(ref, *parse(raw), received)
