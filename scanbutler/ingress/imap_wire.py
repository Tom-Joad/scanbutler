"""The IMAP protocol below imap.py: a bounded connection, answers taken apart, folder names."""

from __future__ import annotations

import base64
import binascii
import imaplib
import re
import socket
import ssl

from .model import TIMEOUT, SourceError


class Overflow(SourceError):
    """The server sent more than was asked for; the connection is out of step and has to be closed."""


class Client(imaplib.IMAP4):
    """imaplib with verified TLS, and with a limit on what one command may bring into memory.

    imaplib itself fails on lines over 1 MB (a search in a large mailbox) and
    reads whatever size the server announces."""

    def __init__(self, host: str, port: int, context: ssl.SSLContext, starttls: bool) -> None:
        self._context = context
        self._implicit_tls = not starttls
        self._buffer = bytearray()
        self.allow(2**20)
        super().__init__(host, port, TIMEOUT)
        if starttls:
            try:
                self.starttls(context)
            except Exception:
                self.drop()
                raise

    def open(self, host: str = "", port: int = 993, timeout: float | None = None) -> None:
        self.host, self.port = host, port
        self.sock = socket.create_connection((host, port), timeout)
        if self._implicit_tls:
            try:
                self.sock = self._context.wrap_socket(self.sock, server_hostname=host)
            except Exception:
                self.sock.close()
                raise
        self._file = self.sock.makefile("rb")

    def starttls(self, ssl_context: ssl.SSLContext | None = None) -> None:
        # A server that is already logged in (PREAUTH) can't start TLS either:
        # someone in between may have said so to keep the connection open to them.
        if self.state != "NONAUTH" or "STARTTLS" not in self.capabilities:
            raise SourceError("The server doesn't offer STARTTLS on this port, so nothing was sent.")
        typ, _ = self._simple_command("STARTTLS")
        # Anything that came along before the encryption could be a third party's.
        if typ != "OK" or self._buffer:
            raise SourceError("The server didn't start TLS, so nothing was sent.")
        self.untagged_responses = {}
        self.sock = self._context.wrap_socket(self.sock, server_hostname=self.host)
        self._file = self.sock.makefile("rb")
        self._tls_established = True
        self._get_capabilities()

    def allow(self, size: int) -> None:
        """How many bytes may come in until the next call."""
        self._left = size

    def _receive(self) -> bool:
        data = self.sock.recv(65536)
        self._left -= len(data)
        if self._left < 0:
            raise Overflow("The server sent an answer that is too large.")
        self._buffer += data
        return bool(data)

    def _take(self, size: int) -> bytes:
        data = bytes(memoryview(self._buffer)[:size])
        del self._buffer[:size]
        return data

    def read(self, size: int) -> bytes:
        if size > self._left + len(self._buffer):
            raise Overflow("The server sent an answer that is too large.")
        while len(self._buffer) < size and self._receive():
            pass
        return self._take(size)

    def readline(self) -> bytes:
        seen = 0
        while (at := self._buffer.find(b"\n", seen)) < 0:
            seen = len(self._buffer)
            if not self._receive():
                return b""
        return self._take(at + 1)

    def ask(self, *command: str | bytes) -> tuple[bool, list]:
        """One UID command: whether it worked, and its answers (or the reason why not)."""
        # Left over from earlier commands, for instance news about other mails.
        for name in ("FETCH", "SEARCH"):
            self.untagged_responses.pop(name, None)
        try:
            typ, data = self.uid(*command)
        except self.abort:
            raise
        except self.error as exc:  # BAD: the server doesn't know the command
            return False, [str(exc).encode()]
        return typ == "OK", data

    def drop(self) -> None:
        """Close without a word."""
        try:
            self.shutdown()
        except OSError:
            pass


def response_code(text: str) -> str:
    """The reason in brackets that a server puts before its text, such as AUTHENTICATIONFAILED."""
    match = re.search(r"\[([A-Za-z-]+)[ \]]", text)
    return match[1].upper() if match else ""


# ---- answers -------------------------------------------------------------

_TOKEN = re.compile(
    rb"""\s*(?: (?P<open>\() | (?P<close>\)) | "(?P<quoted>(?:[^"\\]|\\.)*)" | (?P<literal>\{[0-9]+\}$) |
         (?P<atom>(?:\[[^\]]*\]|[^\s()"])+) )""",
    re.VERBOSE | re.DOTALL,
)

Token = bytes | list | None


def answers(data: list) -> list[list[Token]]:
    """imaplib's answers as nested lists: strings as bytes, NIL as None. Unreadable ones are left out."""
    found, pieces = [], []
    for piece in data:
        pieces.append(piece)
        # A tuple is a line that ends in a literal; more of the same answer follows.
        if not isinstance(piece, tuple):
            try:
                found.append(_tokens(pieces))
            except ValueError:
                pass
            pieces = []
    return found


def _tokens(pieces: list) -> list[Token]:
    stack: list[list[Token]] = [[]]
    for piece in pieces:
        line, literal = piece if isinstance(piece, tuple) else (piece or b"", None)
        at, line = 0, line.rstrip()
        while at < len(line):
            match = _TOKEN.match(line, at)
            if not match:
                raise ValueError("unreadable answer")
            at = match.end()
            if match["open"]:
                stack.append([])
            elif match["close"]:
                if len(stack) < 2:
                    raise ValueError("unbalanced answer")
                done = stack.pop()
                stack[-1].append(done)
            elif match["quoted"] is not None:
                stack[-1].append(re.sub(rb"\\(.)", rb"\1", match["quoted"], flags=re.DOTALL))
            elif match["literal"]:
                stack[-1].append(literal)
            else:
                stack[-1].append(None if match["atom"].upper() == b"NIL" else match["atom"])
    if len(stack) != 1:
        raise ValueError("unbalanced answer")
    return stack[0]


def fetched(data: list) -> dict[int, dict[str, Token]]:
    """FETCH answers by UID, as {name: value}; the name of a body section has no offset."""
    found: dict[int, dict[str, Token]] = {}
    for answer in answers(data):
        if len(answer) < 2 or not isinstance(answer[1], list):
            continue
        items = answer[1]
        values = {
            re.sub(r"<[0-9]+>$", "", name.decode("ascii", "replace").upper()): value
            for name, value in zip(items[::2], items[1::2], strict=False)
            if isinstance(name, bytes)
        }
        uid = number(values.get("UID"))
        if uid:
            found.setdefault(uid, {}).update(values)
    return found


def number(token: Token) -> int:
    return int(token) if isinstance(token, bytes) and re.fullmatch(rb"[0-9]{1,18}", token) else 0


# ---- names ---------------------------------------------------------------


def quote(raw: bytes) -> bytes:
    if re.search(rb"[\r\n\0]", raw):
        raise SourceError("A folder name with a line break can't be read.")
    return b'"' + raw.replace(b"\\", b"\\\\").replace(b'"', b'\\"') + b'"'


def folder_text(raw: bytes) -> str:
    """A folder's name as people know it, from modified UTF-7 (RFC 3501); servers that send UTF-8 are read too."""

    def shifted(match: re.Match[str]) -> str:
        if not match[1]:
            return "&"
        try:
            coded = match[1].replace(",", "/")
            return base64.b64decode(coded + "=" * (-len(coded) % 4), validate=True).decode("utf-16-be")
        except (binascii.Error, ValueError):
            return match[0]

    return re.sub(r"&([A-Za-z0-9+,]*)-", shifted, raw.decode("utf-8", "replace"))
