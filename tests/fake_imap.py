"""An IMAP server on localhost that behaves like the usual ones and records what it is asked."""

from __future__ import annotations

import base64
import datetime as dt
import email
import re
from dataclasses import dataclass, field

from .fake_mail import FakeServer, Hangup, Session

MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
# Everything a reader needs. All else is a failure of the client.
READING = {"CAPABILITY", "LOGIN", "AUTHENTICATE", "STARTTLS", "LIST", "EXAMINE", "UID SEARCH", "UID FETCH", "LOGOUT"}


@dataclass
class Folder:
    flags: str = "\\HasNoChildren"
    mails: dict[int, tuple[bytes, dt.datetime]] = field(default_factory=dict)
    validity: int = 77


class FakeImap(FakeServer):
    """`answers`: what to say instead, by the start of the command (without its tag); a function gets the session."""

    def __init__(self, certificate, *, implicit_tls=True, user="me@example.com", password="right", folders=None):
        self.session_class = ImapSession
        self.user, self.password = user, password
        self.folders = folders if folders is not None else {b"INBOX": Folder()}
        self.capabilities = "IMAP4rev1 AUTH=PLAIN SPECIAL-USE LIST-EXTENDED"
        self.after_login = ""  # what the server tells only then, as Dovecot does
        self.greeting = "* OK ready"
        self.answers = {}
        self.sent = 0
        super().__init__(certificate, implicit_tls=implicit_tls)

    def mutating(self):
        """Commands beyond reading. Tag and arguments are cut off."""
        bad = []
        for line in self.commands:
            words = line.split(" ")
            if len(words) < 2:
                continue  # the answer to a continuation
            name = " ".join(words[1:3]) if words[1] == "UID" else words[1]
            if name not in READING or (name == "UID FETCH" and re.search(r"BODY\[|RFC822(?!\.SIZE)", line)):
                bad.append(line)
        return bad


class ImapSession(Session):
    def run(self):
        self.folder = None
        self.logged_in = False
        self.send(self.server.greeting.encode() + b"\r\n")
        while True:
            line = self.line()
            tag, _, command = line.partition(" ")
            for start, answer in list(self.server.answers.items()):
                if command.startswith(start):
                    answer = answer(self) if callable(answer) else answer
                    if answer is not None:
                        self.send(answer.replace("TAG", tag).encode("latin-1") + b"\r\n")
                        break
            else:
                self.answer(tag, command)

    def send(self, data):
        self.server.sent += len(data)
        super().send(data)

    def done(self, tag, text="OK done"):
        self.send(f"{tag} {text}\r\n".encode())

    def answer(self, tag, command):
        name, _, rest = command.partition(" ")
        if name == "CAPABILITY":
            extra = "" if self.secure else " STARTTLS"
            if self.logged_in:
                extra += f" {self.server.after_login}".rstrip()
            self.send(f"* CAPABILITY {self.server.capabilities}{extra}\r\n".encode())
        elif name == "STARTTLS":
            self.done(tag)
            return self.start_tls()
        elif name == "LOGOUT":
            self.send(b"* BYE\r\n")
            self.done(tag)
            raise Hangup
        elif name == "AUTHENTICATE":
            self.send(b"+ \r\n")
            _, user, password = base64.b64decode(self.line()).decode().split("\0")
            return self.login(tag, user, password)
        elif name == "LOGIN":
            words = re.findall(r'"((?:[^"\\]|\\.)*)"', rest)
            return self.login(tag, *(re.sub(r"\\(.)", r"\1", word) for word in words))
        elif not self.logged_in:
            return self.done(tag, "BAD log in first")
        elif name == "LIST":
            for raw, folder in self.server.folders.items():
                if b'"' in raw:
                    self.send(b'* LIST (%s) "/" {%d}\r\n%s\r\n' % (folder.flags.encode(), len(raw), raw))
                else:
                    self.send(b'* LIST (%s) "/" "%s"\r\n' % (folder.flags.encode(), raw))
        elif name == "EXAMINE":
            wanted = re.sub(rb"\\(.)", rb"\1", rest.encode()[1:-1])
            self.folder = self.server.folders.get(wanted)
            if not self.folder:
                return self.done(tag, "NO [NONEXISTENT] no such folder")
            self.send(f"* {len(self.folder.mails)} EXISTS\r\n* OK [UIDVALIDITY {self.folder.validity}] ok\r\n".encode())
            return self.done(tag, "OK [READ-ONLY] done")
        elif command.startswith("UID SEARCH SINCE "):
            day, month, year = command.split(" ")[-1].split("-")
            since = dt.date(int(year), MONTHS.index(month) + 1, int(day))
            found = [str(uid) for uid, (_, date) in self.folder.mails.items() if date.date() >= since]
            self.send(("* SEARCH " + " ".join(found) + "\r\n").encode())
        elif command.startswith("UID FETCH "):
            self.fetch(*re.fullmatch(r"UID FETCH (\S+) \((.*)\)", command).groups())
        else:
            return self.done(tag, "BAD what?")
        self.done(tag)

    def login(self, tag, user, password):
        self.logged_in = (user, password) == (self.server.user, self.server.password)
        self.done(tag, "OK in" if self.logged_in else "NO [AUTHENTICATIONFAILED] Invalid credentials")

    def fetch(self, uids, items):
        wanted = set()
        for piece in uids.split(","):
            first, _, last = piece.partition(":")
            wanted |= set(range(int(first), int(last or first) + 1))
        # News about another mail may come at any time.
        self.send(b"* 1 FETCH (FLAGS (\\Seen $odd]))\r\n")
        for number, (uid, (raw, date)) in enumerate(self.server_mails(), 1):
            if uid not in wanted:
                continue
            out = b"UID %d" % uid
            if "INTERNALDATE" in items:
                out += f' INTERNALDATE "{date.day:2}-{MONTHS[date.month - 1]}-{date:%Y %H:%M:%S %z}"'.encode()
            if "RFC822.SIZE" in items:
                out += b" RFC822.SIZE %d" % len(raw)
            if "BODYSTRUCTURE" in items:
                out += b" BODYSTRUCTURE " + structure(email.message_from_bytes(raw))
            if "BODY.PEEK[HEADER]" in items:
                out += literal(b"BODY[HEADER]", raw.partition(b"\r\n\r\n")[0] + b"\r\n\r\n")
            elif match := re.search(r"BODY\.PEEK\[([\d.]*)\]<(\d+)\.(\d+)>", items):
                section, start, size = match[1], int(match[2]), int(match[3])
                data = part(raw, section)
                if data is None:
                    out += f" BODY[{section}]<{start}> NIL".encode()
                else:
                    out += literal(f"BODY[{section}]<{start}>".encode(), data[start : start + size])
            self.send(b"* %d FETCH (%s)\r\n" % (number, out))

    def server_mails(self):
        return list(self.folder.mails.items())


def literal(name, data):
    return b" %s {%d}\r\n%s" % (name, len(data), data)


def part(raw, section):
    """A part as it was sent, found with the email package and not with the code under test."""
    if not section:
        return raw
    message = email.message_from_bytes(raw)
    if not message.is_multipart():
        return raw.partition(b"\r\n\r\n")[2] if section == "1" else None
    for number in section.split("."):
        try:
            message = message.get_payload(int(number) - 1)
        except (IndexError, TypeError):
            return None
    return message.get_payload().replace("\r\n", "\n").replace("\n", "\r\n").encode("ascii", "surrogateescape")


def string(value):
    if value is None:
        return b"NIL"
    data = str(value).encode("utf-8", "surrogateescape").replace(b"\r\n", b"")
    if re.search(rb'["\\]', data):
        return b"{%d}\r\n%s" % (len(data), data)
    return b'"' + data + b'"'


def params(message, header):
    found = [] if message.get(header) is None else re.findall(r';\s*([\w*]+)=("[^"]*"|[^;\s]+)', message[header])
    return b"(" + b" ".join(string(name) + b" " + string(value.strip('"')) for name, value in found) + b")" if found else b"NIL"


def structure(message):
    kind, _, subtype = message.get_content_type().partition("/")
    disposition = message.get_content_disposition()
    ending = b"NIL " + (b"(" + string(disposition) + b" " + params(message, "content-disposition") + b")" if disposition else b"NIL") + b" NIL NIL"
    if kind == "multipart":
        parts = b"".join(map(structure, message.get_payload()))
        return b"(" + parts + b" " + string(subtype) + b" " + params(message, "content-type") + b" NIL NIL NIL)"
    content = message.get_payload(0).as_bytes() if kind == "message" else message.get_payload().encode("ascii", "surrogateescape")
    out = b" ".join(
        [string(kind), string(subtype), params(message, "content-type"), string(message["content-id"]), b"NIL"]
        + [string(message["content-transfer-encoding"] or "7BIT"), b"%d" % len(content)]
    )
    if kind == "message":
        out += b" (NIL NIL NIL NIL NIL NIL NIL NIL NIL NIL) " + structure(message.get_payload(0)) + b" 5"
    elif kind == "text":
        out += b" 3"
    return b"(" + out + b" " + ending + b")"
