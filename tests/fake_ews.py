"""A small Exchange server for tests: EWS over HTTPS, with Basic or NTLM sign-in.

It answers the operations the EWS source uses and records every request. What
isn't a reading operation gets an error, and shows up in `operations`."""

from __future__ import annotations

import base64
import gzip
import hashlib
import ipaddress
import ssl
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from xml.sax.saxutils import escape, quoteattr

import lxml.etree
import spnego
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

S = "{http://schemas.xmlsoap.org/soap/envelope/}"
M = "{http://schemas.microsoft.com/exchange/services/2006/messages}"
T = "{http://schemas.microsoft.com/exchange/services/2006/types}"
READING = {"ConvertId", "GetFolder", "FindFolder", "FindItem", "GetItem", "GetAttachment"}


def _pem(key) -> bytes:
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())


class Ca:
    """An authority of its own, as companies have them."""

    def __init__(self, name: str) -> None:
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
        # Without key identifiers and with a CA mark that isn't critical: Python's strict mode would refuse it.
        cert = self._cert(self.name, self.key).add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=False)
        self.pem = cert.sign(self.key, hashes.SHA256()).public_bytes(serialization.Encoding.PEM).decode()

    def _cert(self, subject, key):
        now = datetime.now(UTC)
        return (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(self.name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=1))
        )

    def server_context(self, tmp_path, host: str = "localhost") -> ssl.SSLContext:
        key = ec.generate_private_key(ec.SECP256R1())
        names = [x509.DNSName(host)] + ([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))] if host == "localhost" else [])
        cert = self._cert(x509.Name([]), key).add_extension(x509.SubjectAlternativeName(names), critical=False)
        path = tmp_path / f"{hashlib.sha256(self.pem.encode()).hexdigest()[:8]}-{host}.pem"
        path.write_bytes(_pem(key) + cert.sign(self.key, hashes.SHA256()).public_bytes(serialization.Encoding.PEM))
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(path)
        return context


@dataclass
class Mail:
    id: str
    folder: str
    received: str = "2026-03-01T10:00:00Z"
    subject: str = "Invoice"
    search_key: bytes | None = b"key"
    html: str = ""
    text: str = "Hello"
    files: list[dict] = field(default_factory=list)  # name, type, data, cid
    tag: str = "Message"
    extra: str = ""  # more XML in the list of attachments
    sender: str = "<t:Name>Shop</t:Name><t:EmailAddress>shop@example.com</t:EmailAddress>"


# id: (parent, name, class)
FOLDERS = {
    "inbox": ("root", "Posteingang", "IPF.Note"),
    "inv": ("inbox", "Invoices", "IPF.Note"),
    "imap": ("root", "From IMAP", "IPF.Imap"),
    "junk": ("root", "Junk", "IPF.Note"),
    "junk-sub": ("junk", "Deeper", "IPF.Note"),
    "trash": ("root", "Trash", "IPF.Note"),
    "drafts": ("root", "Drafts here", "IPF.Note"),
    "outbox": ("root", "Out", "IPF.Note"),
    "cal": ("root", "Calendar", "IPF.Appointment"),
}
KNOWN = {"inbox": "inbox", "junkemail": "junk", "deleteditems": "trash", "drafts": "drafts", "outbox": "outbox", "msgfolderroot": "root"}


class FakeEws:
    def __init__(self, context: ssl.SSLContext, auth: str = "basic") -> None:
        self.auth, self.user, self.password = auth, "EXAMPLE\\reader", "right-password"
        self.folders, self.mails = dict(FOLDERS), []
        self.version = ("15", "2", "1544", "4")
        self.operations: list[str] = []
        self.requests: list[bytes] = []
        self.authorization: list[str] = []
        self.headers: list[dict] = []
        self.answers: dict[str, object] = {}  # operation -> (status, headers, body), an error code, or a callable
        self.closed_connections = False
        self.page = 1000
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            context = None
            signed_in = False

            def log_message(self, *args):
                pass

            def reply(self, status, body=b"", **headers):
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name.replace("_", "-"), value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                header = self.headers.get("Authorization", "")
                fake.authorization.append(header)
                fake.headers.append(dict(self.headers))
                if not self.signed_in and not self.sign_in(header):
                    return
                operation = lxml.etree.fromstring(body).find(f"{S}Body")[0].tag.removeprefix(M)
                fake.operations.append(operation)
                fake.requests.append(body)
                planned = fake.answers.get(operation)
                if callable(planned):
                    planned = planned()
                if isinstance(planned, tuple):
                    status, headers, content = planned
                    self.reply(status, content, **headers)
                elif isinstance(planned, str):
                    self.reply(200, fake.envelope(operation, fake.message(operation, "", planned)))
                else:
                    self.reply(200, fake.answer(operation, body), Content_Type="text/xml")

            def sign_in(self, header):
                closing = {"Connection": "close"} if fake.closed_connections else {}
                if fake.auth == "basic":
                    wanted = base64.b64encode(f"{fake.user}:{fake.password}".encode()).decode()
                    if header == f"Basic {wanted}":
                        return True
                    self.reply(401, b"secret detail", WWW_Authenticate='Basic realm="x"', **closing)
                    return False
                if not header.startswith("NTLM "):
                    self.reply(401, b"", WWW_Authenticate="NTLM")
                    return False
                if self.context is None or self.context.complete:
                    self.context = spnego.server(protocol="ntlm", options=spnego.NegotiateOptions.use_ntlm)
                try:
                    token = self.context.step(base64.b64decode(header[5:]))
                except spnego.exceptions.SpnegoError:
                    self.reply(401, b"", WWW_Authenticate="NTLM", **closing)
                    return False
                if self.context.complete:
                    Handler.signed_in_as = self.context.client_principal
                    self.signed_in = True
                    return True
                self.reply(401, b"", WWW_Authenticate="NTLM " + base64.b64encode(token).decode())
                return False

        class Server(ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, request, client_address):
                pass

            def finish_request(self, request, client_address):
                super().finish_request(context.wrap_socket(request, server_side=True), client_address)

        self.server = Server(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.url = f"https://localhost:{self.port}/EWS/Exchange.asmx"
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    # ---- answers ---------------------------------------------------------

    def envelope(self, operation: str, messages: str) -> bytes:
        major, minor, build, sub = self.version
        return (
            '<?xml version="1.0" encoding="utf-8"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Header>'
            f'<h:ServerVersionInfo MajorVersion="{major}" MinorVersion="{minor}" MajorBuildNumber="{build}" MinorBuildNumber="{sub}"'
            ' xmlns:h="http://schemas.microsoft.com/exchange/services/2006/types"/></s:Header>'
            '<s:Body xmlns:m="http://schemas.microsoft.com/exchange/services/2006/messages"'
            ' xmlns:t="http://schemas.microsoft.com/exchange/services/2006/types">'
            f"<m:{operation}Response><m:ResponseMessages>{messages}</m:ResponseMessages></m:{operation}Response></s:Body></s:Envelope>"
        ).encode()

    @staticmethod
    def message(operation: str, content: str, code: str = "NoError") -> str:
        kind = "Success" if code == "NoError" else "Error"
        text = "" if code == "NoError" else "<m:MessageText>quotes the subject Invoice</m:MessageText>"
        return (
            f'<m:{operation}ResponseMessage ResponseClass="{kind}">{text}<m:ResponseCode>{code}</m:ResponseCode>'
            f"{content}</m:{operation}ResponseMessage>"
        )

    def answer(self, operation: str, body: bytes) -> bytes:
        request = lxml.etree.fromstring(body).find(f"{S}Body")[0]
        if operation not in READING:
            return self.envelope(operation, self.message(operation, "", "ErrorAccessDenied"))
        return self.envelope(operation, getattr(self, f"on_{operation}")(request))

    def on_ConvertId(self, request) -> str:
        return self.message("ConvertId", "", "ErrorInvalidIdMalformed")

    def _folder(self, id_: str) -> str:
        parent, name, class_ = self.folders[id_]
        return (
            f'<t:Folder><t:FolderId Id="{id_}" ChangeKey="c"/><t:ParentFolderId Id="{parent}" ChangeKey="c"/>'
            f"<t:FolderClass>{class_}</t:FolderClass><t:DisplayName>{escape(name)}</t:DisplayName></t:Folder>"
        )

    def on_GetFolder(self, request) -> str:
        parts = []
        for element in request.find(f"{M}FolderIds"):
            id_ = KNOWN[element.get("Id")]
            if id_ in self.folders:
                parts.append(self.message("GetFolder", f"<m:Folders>{self._folder(id_)}</m:Folders>"))
            else:
                parts.append(self.message("GetFolder", "", "ErrorFolderNotFound"))
        return "".join(parts)

    def _page(self, operation: str, request, view: str, tag: str, found: list[str]) -> str:
        view_elem = request.find(f"{M}{view}")
        offset, size = int(view_elem.get("Offset")), min(self.page, int(view_elem.get("MaxEntriesReturned")))
        end = offset + size
        return self.message(
            operation,
            f'<m:RootFolder TotalItemsInView="{len(found)}" IndexedPagingOffset="{min(end, len(found))}"'
            f' IncludesLastItemInRange="{"true" if end >= len(found) else "false"}"><t:{tag}>{"".join(found[offset:end])}</t:{tag}></m:RootFolder>',
        )

    def on_FindFolder(self, request) -> str:
        return self._page("FindFolder", request, "IndexedPageFolderView", "Folders", [self._folder(id_) for id_ in self.folders])

    def on_FindItem(self, request) -> str:
        folder = request.find(f"{M}ParentFolderIds")[0].get("Id")
        since = request.find(f".//{T}IsGreaterThanOrEqualTo//{T}Constant").get("Value")
        order = request.find(f"{M}SortOrder/{T}FieldOrder")
        assert order.get("Order") == "Ascending"
        found = sorted((mail for mail in self.mails if mail.folder == folder and mail.received >= since), key=lambda mail: mail.received)
        items = []
        for mail in found:
            key = "" if mail.search_key is None else (
                '<t:ExtendedProperty><t:ExtendedFieldURI PropertyTag="0x300b" PropertyType="Binary"/>'
                f"<t:Value>{base64.b64encode(mail.search_key).decode()}</t:Value></t:ExtendedProperty>"
            )
            items.append(
                f'<t:{mail.tag}><t:ItemId Id="{mail.id}" ChangeKey="c"/><t:DateTimeReceived>{mail.received}</t:DateTimeReceived>{key}</t:{mail.tag}>'
            )
        return self._page("FindItem", request, "IndexedPageItemView", "Items", items)

    def on_GetItem(self, request) -> str:
        id_ = request.find(f"{M}ItemIds")[0].get("Id")
        mail = next((mail for mail in self.mails if mail.id == id_), None)
        if mail is None:
            return self.message("GetItem", "", "ErrorItemNotFound")
        fields = {element.get("FieldURI") for element in request.iter(f"{T}FieldURI")}
        parts = [f'<t:ItemId Id="{mail.id}" ChangeKey="c"/>', f"<t:Subject>{escape(mail.subject)}</t:Subject>"]
        if "item:Body" in fields:
            kind, body = ("HTML", mail.html) if mail.html else ("Text", mail.text)
            parts.append(f'<t:Body BodyType="{kind}">{escape(body)}</t:Body>')
        if "item:TextBody" in fields:
            parts.append(f'<t:TextBody BodyType="Text">{escape(mail.text)}</t:TextBody>')
        if "item:Attachments" in fields and (mail.files or mail.extra):
            files = "".join(
                f'<t:FileAttachment><t:AttachmentId Id="{mail.id}|{number}"/><t:Name>{escape(file["name"])}</t:Name>'
                f"<t:ContentType>{file['type']}</t:ContentType><t:ContentId>{escape(file.get('cid', ''))}</t:ContentId>"
                f"<t:Size>{file.get('size', len(file['data']))}</t:Size>"
                f"<t:IsInline>{'true' if file.get('cid') else 'false'}</t:IsInline></t:FileAttachment>"
                for number, file in enumerate(mail.files)
            )
            parts.append(f"<t:Attachments>{mail.extra}{files}</t:Attachments>")
        parts.append(f"<t:DateTimeSent>2026-03-01T09:59:00Z</t:DateTimeSent><t:DateTimeReceived>{mail.received}</t:DateTimeReceived>")
        parts.append("<t:ToRecipients><t:Mailbox><t:Name>Us</t:Name><t:EmailAddress>us@example.com</t:EmailAddress></t:Mailbox></t:ToRecipients>")
        parts.append(f"<t:From><t:Mailbox>{mail.sender}</t:Mailbox></t:From>")
        parts.append("<t:InternetMessageId>&lt;1@shop.example.com&gt;</t:InternetMessageId>")
        return self.message("GetItem", f"<m:Items><t:{mail.tag}>{''.join(parts)}</t:{mail.tag}></m:Items>")

    def on_GetAttachment(self, request) -> str:
        mail_id, number = request.find(f"{M}AttachmentIds")[0].get("Id").rsplit("|", 1)
        file = next(mail for mail in self.mails if mail.id == mail_id).files[int(number)]
        content = base64.b64encode(file["data"]).decode()
        return self.message(
            "GetAttachment",
            f"<m:Attachments><t:FileAttachment><t:AttachmentId Id={quoteattr(mail_id)}/><t:Name>{escape(file['name'])}</t:Name>"
            f"<t:Content>{content}</t:Content></t:FileAttachment></m:Attachments>",
        )


def packed(body: bytes) -> tuple[int, dict, bytes]:
    return 200, {"Content_Encoding": "gzip"}, gzip.compress(body)
