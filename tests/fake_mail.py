"""What the fake mail servers share: a self-made CA, a TLS socket server and sample mails."""

from __future__ import annotations

import base64
import datetime as dt
import ipaddress
import socket
import ssl
import threading

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

PDF = b"%PDF-1.4\n" + bytes(range(256)) * 20 + b"\n%%EOF\n"


def make_ca(directory, *, host="localhost"):
    """A CA and a certificate for `host`; returns (CA as PEM text, path of certificate and key)."""
    now = dt.datetime.now(dt.UTC)

    def certificate(name, issuer, key, signer, extension):
        builder = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(issuer)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(days=1))
            .not_valid_after(now + dt.timedelta(days=30))
        )
        return builder.add_extension(*extension).sign(signer, hashes.SHA256())

    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test CA")])
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)])
    ca_key, key = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
    # Without key identifiers, as home-made CAs often are.
    ca = certificate(ca_name, ca_name, ca_key, ca_key, (x509.BasicConstraints(True, None), True))
    names = [x509.DNSName(host)] + ([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))] if host == "localhost" else [])
    leaf = certificate(name, ca_name, key, ca_key, (x509.SubjectAlternativeName(names), False))
    path = directory / f"{host}.pem"
    path.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        + leaf.public_bytes(serialization.Encoding.PEM)
    )
    return ca.public_bytes(serialization.Encoding.PEM).decode(), path


class Hangup(Exception):
    pass


class FakeServer:
    """One thread per connection; `commands` holds every line a client sent, `plain` those before TLS."""

    def __init__(self, certificate, *, implicit_tls=True):
        self.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.tls.load_cert_chain(certificate)
        self.implicit_tls = implicit_tls
        self.commands, self.plain, self.errors = [], [], []
        self.connections = 0
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                sock, _ = self.listener.accept()
            except OSError:
                return
            self.connections += 1
            threading.Thread(target=self._serve, args=(sock,), daemon=True).start()

    def _serve(self, sock):
        try:
            sock.settimeout(20)
            # Otherwise each answer sent in several parts waits 40 ms.
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            if self.implicit_tls:
                sock = self.tls.wrap_socket(sock, server_side=True)
            self.session_class(self, sock, self.implicit_tls).run()
        except (Hangup, OSError):
            pass
        except Exception as exc:  # shown by the test's fixture
            self.errors.append(repr(exc))
        finally:
            sock.close()

    def close(self):
        self.listener.close()


class Session:
    def __init__(self, server, sock, secure):
        self.server, self.sock, self.secure = server, sock, secure
        self.file = sock.makefile("rb")

    def send(self, data):
        self.sock.sendall(data)

    def line(self):
        line = self.file.readline()
        if not line:
            raise Hangup
        assert line.endswith(b"\r\n")
        text = line[:-2].decode("utf-8")
        self.server.commands.append(text)
        if not self.secure:
            self.server.plain.append(text)
        return text

    def start_tls(self):
        self.sock = self.server.tls.wrap_socket(self.sock, server_side=True)
        self.file, self.secure = self.sock.makefile("rb"), True


def b64(data):
    return base64.encodebytes(data).replace(b"\n", b"\r\n")


def crlf(text):
    return text.replace("\r\n", "\n").replace("\n", "\r\n").encode()


def mail(*, subject="Invoice", date="Fri, 02 Jan 2026 10:00:00 +0100", files=(("Rechnung.pdf", PDF),), text="Hello", extra=""):
    """A plain text mail with attachments."""
    raw = crlf(
        f"Received: from a.example.com by b.example.com; {date}\nFrom: Shop <shop@example.com>\nTo: me@example.com\n"
        f"Subject: {subject}\nDate: {date}\nMessage-ID: <{subject.replace(' ', '')}@example.com>\nMIME-Version: 1.0\n{extra}"
        'Content-Type: multipart/mixed; boundary="b1"\n\nPreamble\n--b1\nContent-Type: text/plain; charset=utf-8\n\n'
        f"{text}\n"
    )
    for name, data in files:
        raw += crlf(
            f'--b1\nContent-Type: application/pdf; name="{name}"\nContent-Transfer-Encoding: base64\n'
            f'Content-Disposition: attachment; filename="{name}"\n\n'
        ) + b64(data)
    return raw + b"--b1--\r\n"
