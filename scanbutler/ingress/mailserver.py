"""What IMAP and POP accounts share: their fields, checked settings and connection errors."""

from __future__ import annotations

import re
import socket
import ssl
from dataclasses import dataclass, field

from . import tls
from .model import Account, AuthFailed, Field, SourceError, Unavailable

_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
# Said by servers that refuse a login for another reason than the password, without a response code.
_BUSY = re.compile(r"too many|try again|temporar|lock|in use|busy|unavailable|limit exceeded|rate limit", re.IGNORECASE)


def fields(port: int, starttls: str, starttls_port: int, port_hint: str = "") -> tuple[Field, ...]:
    return (
        Field("host", "Server", "For example mail.example.com", address=True, identity=True),
        Field("port", "Port", port_hint or f"{port} for TLS, usually {starttls_port} for {starttls}", address=True, default=str(port)),
        Field(
            "encryption",
            "Encryption",
            "There is no unencrypted choice.",
            address=True,
            choices=(("tls", "TLS"), ("starttls", starttls)),
            default="tls",
        ),
        Field("username", "User name", "Often the whole mail address", address=True, identity=True),
        Field("password", "Password", "An app password where the provider has them", secret=True),
        Field(
            "ca_certificate",
            "CA certificate",
            "Only for a server whose certificate your own CA issued, or a self-signed one: its certificate in PEM format.",
            required=False,
            address=True,
            multiline=True,
        ),
    )


@dataclass(frozen=True)
class Server:
    host: str
    port: int
    starttls: bool
    username: str
    password: str = field(repr=False)
    ca_certificate: str = field(repr=False)

    @classmethod
    def of(cls, account: Account, port: int) -> Server:
        def value(name: str) -> str:
            return account.settings.get(name) or ""

        host = value("host").strip()
        if not host or re.search(r"[\s/@\\]", host) or _CONTROL.search(host):
            raise SourceError("The server has to be a name such as mail.example.com, without protocol or path.")
        number = value("port").strip() or str(port)
        if not re.fullmatch(r"[0-9]{1,5}", number) or not 0 < int(number) < 65536:
            raise SourceError("The port has to be a number from 1 to 65535.")
        encryption = value("encryption") or "tls"
        if encryption not in ("tls", "starttls"):
            raise SourceError("The encryption has to be tls or starttls.")
        username, password = value("username").strip(), account.secrets.get("password") or ""
        if not username or not password:
            raise SourceError("User name and password are needed.")
        # They go into a line of the protocol: a line break would start a command of its own.
        if _CONTROL.search(username) or _CONTROL.search(password):
            raise SourceError("User name and password can't contain line breaks or control characters.")
        return cls(host, int(number), encryption == "starttls", username, password, value("ca_certificate"))

    @property
    def place(self) -> str:
        return f"{self.host}:{self.port}"

    def context(self) -> ssl.SSLContext:
        return tls.context(self.ca_certificate)

    def connect_error(self, exc: Exception) -> SourceError:
        """What went wrong while connecting; never quotes what the server sent."""
        if isinstance(exc, ssl.SSLCertVerificationError):
            return SourceError(f"The certificate of {self.place} was not accepted: {exc.verify_message}")
        if isinstance(exc, ssl.SSLError):
            return Unavailable(f"No TLS connection with {self.place}. Do port and encryption belong together?")
        if isinstance(exc, socket.gaierror):
            return Unavailable(f"The server {self.host} was not found.")
        if isinstance(exc, TimeoutError):
            return Unavailable(f"{self.place} did not answer in time.")
        if isinstance(exc, OSError):
            return Unavailable(f"{self.place} can't be reached: {exc.strerror or 'connection lost'}")
        return Unavailable(f"{self.place} did not answer as a mail server, or it refused the connection.")

    def login_error(self, text: str, code: str, busy: frozenset[str]) -> SourceError:
        """`code` is the machine readable reason in the server's answer, `busy` those that aren't about the password."""
        said = " ".join(_CONTROL.sub(" ", text).split())[:200]
        if self.password in said:
            said = ""
        said = f" It said: {said}" if said else ""
        # A login that is wrongly taken for a busy server is tried again and
        # again until the mailbox is locked, so a clear code wins over the text.
        if code in busy or (code in ("", "ALERT") and _BUSY.search(text)):
            return Unavailable(f"{self.host} does not take a login at the moment.{said}")
        return AuthFailed(f"{self.host} refused the login. Check user name and password.{said}")
