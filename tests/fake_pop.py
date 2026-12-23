"""A POP3 server on localhost that behaves like the usual ones and records what it is asked."""

from __future__ import annotations

import base64
import re

from .fake_mail import FakeServer, Hangup, Session

# QUIT is not among them: after it a server may change the mailbox.
READING = {"CAPA", "STLS", "USER", "PASS", "AUTH", "UIDL", "LIST", "TOP", "RETR", "RSET"}


class FakePop(FakeServer):
    """`mails`: {UIDL name: raw mail}. `answers`: what to say instead, by the start of the command."""

    def __init__(self, certificate, *, implicit_tls=True, user="me@example.com", password="right", mails=None):
        self.session_class = PopSession
        self.user, self.password = user, password
        self.mails = dict(mails or {})
        self.capabilities = ["TOP", "UIDL", "USER", "SASL PLAIN"]
        self.answers = {}
        super().__init__(certificate, implicit_tls=implicit_tls)

    def mutating(self):
        return [line for line in self.commands if line.split(" ")[0] not in READING]


class PopSession(Session):
    def run(self):
        self.user = ""
        self.mails = None
        self.say("+OK ready")
        while True:
            line = self.line()
            for start, answer in list(self.server.answers.items()):
                if line.startswith(start):
                    answer = answer(self) if callable(answer) else answer
                    if answer is not None:
                        self.say(answer)
                        break
            else:
                self.answer(line)

    def say(self, text):
        self.send(text.encode() + b"\r\n")

    def block(self, data):
        self.say("+OK")
        self.send(re.sub(rb"(?m)^\.", b"..", data) + (b"" if data.endswith(b"\r\n") or not data else b"\r\n") + b".\r\n")

    def answer(self, line):
        name, *words = line.split(" ")
        if name == "CAPA":
            self.block("".join(f"{line}\r\n" for line in self.server.capabilities + ([] if self.secure else ["STLS"])).encode())
        elif name == "STLS":
            self.say("+OK")
            self.start_tls()
        elif name == "USER":
            self.user = line[5:]
            self.say("+OK")
        elif name == "PASS":
            self.login(self.user, line[5:])
        elif name == "AUTH":
            self.login(*base64.b64decode(words[1]).decode().split("\0")[1:])
        elif name == "QUIT":
            self.say("+OK")
            raise Hangup
        elif name == "RSET":
            self.say("+OK")
        elif self.mails is None:
            self.say("-ERR log in first")
        elif name == "UIDL":
            self.block("".join(f"{n} {uid}\r\n" for n, (uid, _) in enumerate(self.mails, 1)).encode())
        elif name == "LIST":
            self.block("".join(f"{n} {len(raw)}\r\n" for n, (_, raw) in enumerate(self.mails, 1)).encode())
        elif name == "TOP":
            self.block(self.mails[int(words[0]) - 1][1].partition(b"\r\n\r\n")[0] + b"\r\n\r\n")
        elif name == "RETR":
            self.block(self.mails[int(words[0]) - 1][1])
        else:
            self.say("-ERR what?")

    def login(self, user, password):
        if (user, password) != (self.server.user, self.server.password):
            return self.say("-ERR [AUTH] Authentication failed.")
        # The numbers are those of the moment of the login.
        self.mails = list(self.server.mails.items())
        self.say("+OK")
