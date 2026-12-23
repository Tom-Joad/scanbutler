"""The Exchange source against a small EWS server on localhost."""

from __future__ import annotations

import contextlib
import logging
import socket
import subprocess
import sys
import threading
from datetime import UTC, datetime

import pytest

from scanbutler.ingress import ews
from scanbutler.ingress.model import (
    Account,
    AuthFailed,
    ItemError,
    SourceError,
    Unavailable,
    is_pdf,
)

pytest.importorskip("exchangelib")

from . import fake_ews
from .fake_ews import Ca, FakeEws, Mail

SINCE = datetime(2026, 1, 1, tzinfo=UTC)
PDF = b"%PDF-1.7 " + bytes(range(256)) * 500


@pytest.fixture(autouse=True)
def _direct(monkeypatch):
    for name in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "SSL_CERT_FILE"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(scope="module")
def ca():
    return Ca("One")


@pytest.fixture
def start(tmp_path, ca):
    """Starts servers and sources, and closes them."""
    opened = []

    def server(authority=ca, host="localhost", **kwargs):
        fake = FakeEws(authority.server_context(tmp_path, host), **kwargs)
        opened.append(fake)
        return fake

    yield server
    for fake in opened:
        fake.close()


@pytest.fixture
def source(ca):
    opened = []

    def make(fake, password=None, folders=(), **settings):
        account = Account(
            id="0" * 16,
            name="Mail",
            kind="exchange",
            settings={
                "server": fake.url,
                "mailbox": "invoices@example.com",
                "username": fake.user,
                "auth": fake.auth,
                "ca_certificate": ca.pem,
                **settings,
            },
            secrets={"password": fake.password if password is None else password},
            folders=list(folders),
        )
        opened.append(ews.EwsSource(account, lambda name, value: None))
        return opened[-1]

    yield make
    for one in opened:
        one.close()


# ---- settings ------------------------------------------------------------


@pytest.mark.parametrize(
    ("entered", "url"),
    [
        ("mail.example.com", "https://mail.example.com/EWS/Exchange.asmx"),
        (" mail.example.com:8443 ", "https://mail.example.com:8443/EWS/Exchange.asmx"),
        ("https://mail.example.com/", "https://mail.example.com/EWS/Exchange.asmx"),
        ("https://mail.example.com/other/Exchange.asmx", "https://mail.example.com/other/Exchange.asmx"),
    ],
)
def test_the_server_becomes_an_https_address(entered, url):
    assert ews.endpoint(entered) == url


@pytest.mark.parametrize(
    "entered",
    ["", "http://mail.example.com", "ftp://mail.example.com", "https://user@mail.example.com", "a b", "mail.example.com?x=1", "https://", "h:99999"],
)
def test_other_addresses_are_refused(entered):
    with pytest.raises(SourceError):
        ews.endpoint(entered)


def test_the_settings_need_no_exchangelib():
    code = "import sys; from scanbutler.ingress import ews; assert ews.FIELDS and 'exchangelib' not in sys.modules and 'requests' not in sys.modules"
    subprocess.run([sys.executable, "-c", code], check=True)


def test_what_decides_where_the_password_goes_is_an_address_field():
    assert {field.name for field in ews.FIELDS if field.address} == {"server", "mailbox", "username", "auth", "ca_certificate"}
    assert [field.name for field in ews.FIELDS if field.secret] == ["password"]


# ---- folders -------------------------------------------------------------


@pytest.mark.parametrize("page", [1000, 2])
def test_folders_without_spam_trash_drafts_and_calendars(start, source, page):
    fake = start()
    fake.page = page
    assert source(fake).folders() == ["From IMAP", "Posteingang", "Posteingang/Invoices"]


def test_a_missing_outbox_is_fine_but_an_unreadable_spam_folder_is_not(start, source):
    fake = start()
    del fake.folders["outbox"]
    assert "Posteingang" in source(fake).folders()
    ok = fake.message("GetFolder", f"<m:Folders>{fake._folder('inbox')}</m:Folders>")
    denied = fake.message("GetFolder", "", "ErrorAccessDenied")
    fake.answers["GetFolder"] = (200, {}, fake.envelope("GetFolder", ok + denied * 4))
    with pytest.raises(SourceError):
        source(fake).folders()


def test_folders_that_are_each_others_parent_end(start, source):
    fake = start()
    fake.folders["a"], fake.folders["b"] = ("b", "A", "IPF.Note"), ("a", "B", "IPF.Note")
    assert "Posteingang" in source(fake).folders()


# ---- listing -------------------------------------------------------------


def test_the_inbox_is_the_default_oldest_first_and_paged(start, source):
    fake = start()
    fake.page = 2
    fake.mails = [Mail(f"m{day}", "inbox", f"2026-03-{day:02}T10:00:00Z", search_key=b"%d" % day) for day in (5, 3, 4, 1, 2)]
    fake.mails += [Mail("old", "inbox", "2025-12-31T23:59:59Z"), Mail("other", "inv"), Mail("spam", "junk")]
    refs = list(source(fake).refs(SINCE))
    assert [ref.data for ref in refs] == ["m1", "m2", "m3", "m4", "m5"]
    assert {ref.folder for ref in refs} == {"Posteingang"}
    assert refs[0].date == datetime(2026, 3, 1, 10, tzinfo=UTC) and type(refs[0].date) is datetime
    assert fake.operations.count("FindItem") == 3


def test_picked_folders_are_merged_by_date_and_spam_stays_out(start, source):
    fake = start()
    fake.mails = [
        Mail("a", "inv", "2026-03-01T10:00:00Z", search_key=b"a"),
        Mail("b", "imap", "2026-03-02T10:00:00Z", search_key=b"b"),
        Mail("c", "inv", "2026-03-03T10:00:00Z", search_key=b"c"),
        Mail("s", "junk-sub", "2026-03-03T10:00:00Z", search_key=b"s"),
    ]
    refs = list(source(fake, folders=["Posteingang/Invoices", "From IMAP", "Junk/Deeper"]).refs(SINCE))
    assert [(ref.data, ref.folder) for ref in refs] == [("a", "Posteingang/Invoices"), ("b", "From IMAP"), ("c", "Posteingang/Invoices")]


def test_an_unknown_folder_is_an_error(start, source):
    with pytest.raises(SourceError, match="no folder Gone"):
        list(source(start(), folders=["Gone"]).refs(SINCE))


def test_the_key_survives_a_move_and_tells_two_deliveries_apart(start, source):
    fake = start()
    fake.mails = [Mail("before", "inbox"), Mail("copy", "inbox"), Mail("again", "inbox", "2026-03-02T10:00:00Z")]
    first = list(source(fake).refs(SINCE))
    assert [ref.data for ref in first] == ["before", "again"]  # a copy is the same mail
    fake.mails = [Mail("after", "inv")]
    [moved] = source(fake, folders=["Posteingang/Invoices"]).refs(SINCE)
    assert moved.key == first[0].key != first[1].key
    fake.mails = [Mail("x" * 700, "inbox", search_key=None)]
    [ref] = source(fake).refs(SINCE)
    assert ref.key.startswith("id:") and len(ref.key) < 500


def test_only_mails_are_listed_invitations_included(start, source):
    fake = start()
    fake.mails = [
        Mail(tag, "inbox", f"2026-03-0{day}T10:00:00Z", search_key=tag.encode(), tag=tag)
        for day, tag in enumerate(("Message", "MeetingRequest", "MeetingResponse", "MeetingCancellation", "Contact", "PostItem"), 1)
    ]
    one = source(fake)
    refs = list(one.refs(SINCE))
    assert [ref.data for ref in refs] == ["Message", "MeetingRequest", "MeetingResponse", "MeetingCancellation"]
    assert not any(ref.key.startswith("id:") for ref in refs)
    assert all(one.load(ref).subject == "Invoice" for ref in refs)


# ---- one mail ------------------------------------------------------------


ITEM_ATTACHMENT = '<t:ItemAttachment><t:AttachmentId Id="z"/><t:Name>forwarded.pdf</t:Name></t:ItemAttachment>'


def _mail_with_files(fake):
    fake.mails = [
        Mail(
            "m",
            "inbox",
            html='<p>Hi</p><img src="cid:logo%40x"><img src="cid:big">',
            files=[
                {"name": "a.pdf", "type": "application/pdf", "data": PDF},
                {"name": "a.pdf", "type": "application/pdf", "data": PDF},
                {"name": "logo.png", "type": "image/png", "data": b"PNG", "cid": "<logo@x>"},
                {"name": "unused.png", "type": "image/png", "data": b"PNG", "cid": "unused"},
                {"name": "big.png", "type": "image/png", "data": b"PNG", "cid": "big", "size": 10**9},
            ],
            extra=ITEM_ATTACHMENT,
        )
    ]


def test_a_mail_is_read_piece_by_piece(start, source):
    fake = start()
    _mail_with_files(fake)
    one = source(fake)
    [ref] = one.refs(SINCE)
    item = one.load(ref)
    assert (item.sender, item.recipients, item.subject) == ("Shop <shop@example.com>", "Us <us@example.com>", "Invoice")
    assert item.date == datetime(2026, 3, 1, 10, tzinfo=UTC) and len(item.message_id) == 64
    pdfs = [attachment for attachment in item.attachments if is_pdf(attachment)]
    assert [attachment.name for attachment in pdfs] == ["a.pdf", "a.pdf"]
    assert len({attachment.key for attachment in item.attachments}) == 5
    assert "GetAttachment" not in fake.operations and b"item:Body" not in fake.requests[-1]

    assert pdfs[0].read() == PDF
    body = item.body()
    assert (body.html.startswith("<p>Hi"), body.text) == (True, "Hello")
    assert body.images == {"logo@x": ("image/png", b"PNG")}
    assert set(fake.operations) == {"ConvertId", "GetFolder", "FindFolder", "FindItem", "GetItem", "GetAttachment"} == fake_ews.READING
    assert all(headers["X-AnchorMailbox"] == "invoices@example.com" for headers in fake.headers if "X-AnchorMailbox" in headers)
    assert not any(b"Impersonation" in request for request in fake.requests)


def test_plain_text_and_an_old_server(start, source):
    fake = start()
    fake.version = ("14", "3", "123", "4")  # Exchange 2010 has no TextBody
    fake.mails = [Mail("m", "inbox", html="<b>x</b>"), Mail("n", "inbox", "2026-03-02T10:00:00Z", text="Only text")]
    one = source(fake)
    html, text = [one.load(ref).body() for ref in one.refs(SINCE)]
    assert (html.html, html.text) == ("<b>x</b>", "")
    assert (text.html, text.text) == ("", "Only text")


def test_hostile_headers_stay_on_one_line(start, source):
    fake = start()
    fake.mails = [Mail("m", "inbox", subject="a\nb", sender="<t:Name>x\n y</t:Name>")]
    one = source(fake)
    [ref] = one.refs(SINCE)
    item = one.load(ref)
    assert (item.subject, item.sender) == ("a b", "x y")


def test_a_mail_that_is_gone_or_damaged_concerns_only_itself(start, source):
    fake = start()
    fake.mails = [Mail("m", "inbox")]
    one = source(fake)
    [ref] = one.refs(SINCE)
    fake.answers["GetItem"] = "ErrorInternalServerError"
    with pytest.raises(ItemError) as raised:
        one.load(ref)
    assert "Invoice" not in str(raised.value)
    fake.answers["GetItem"] = (200, {}, b"<?xml version='1.0'?><broken")
    with pytest.raises(ItemError):
        one.load(ref)
    fake.answers.clear()
    fake.mails.clear()
    with pytest.raises(ItemError, match="no longer there"):
        one.load(ref)


def test_a_file_over_the_limit_stops_while_loading(start, source, monkeypatch):
    from scanbutler.ingress import ews_client

    fake = start()
    data = b"%PDF" + bytes(3 * 2**20)
    fake.mails = [Mail("m", "inbox", files=[{"name": "a.pdf", "type": "application/pdf", "data": data, "size": size} for size in (10, len(data))])]
    one = source(fake)
    [ref] = one.refs(SINCE)
    lying, honest = one.load(ref).attachments
    monkeypatch.setattr(ews_client, "MAX_FILE_BYTES", 2**20)
    before = len(fake.operations)
    with pytest.raises(ItemError, match="larger than 1 MiB"):
        honest.read()
    assert len(fake.operations) == before
    with pytest.raises(ItemError, match="larger than 1 MiB"):
        lying.read()
    # The connection is free again after stopping halfway.
    monkeypatch.undo()
    assert lying.read() == data


def test_answers_that_unpack_to_too_much_are_cut_off(start, source, monkeypatch):
    from scanbutler.ingress import ews_http

    fake = start()
    _mail_with_files(fake)
    one = source(fake)
    [ref] = one.refs(SINCE)
    item = one.load(ref)
    # An attachment that never begins.
    fake.answers["GetAttachment"] = fake_ews.packed(b"<?xml version='1.0'?><x>" + b" " * (3 * 2**20) + b"</x>")
    with pytest.raises(ItemError, match="too large"):
        item.attachments[0].read()
    monkeypatch.setattr(ews_http, "MAX_ANSWER_BYTES", 2**20)
    fake.answers["GetItem"] = fake_ews.packed(b"<?xml version='1.0'?><x>" + b" " * (3 * 2**20) + b"</x>")
    with pytest.raises(ItemError, match="too large"):
        one.load(ref)
    fake.answers.clear()
    assert one.load(ref).subject == "Invoice"


def test_an_attachment_the_server_refuses(start, source):
    fake = start()
    _mail_with_files(fake)
    one = source(fake)
    [ref] = one.refs(SINCE)
    item = one.load(ref)
    fake.answers["GetAttachment"] = "ErrorCannotOpenFileAttachment"
    with pytest.raises(ItemError):
        item.attachments[0].read()
    fake.answers.clear()
    assert item.attachments[0].read() == PDF


def test_entities_in_an_answer_are_not_resolved(start, source, tmp_path):
    secret = tmp_path / "secret"
    secret.write_text("FILE CONTENT")
    fake = start()
    fake.mails = [Mail("m", "inbox", subject="MARK")]
    one = source(fake)
    [ref] = one.refs(SINCE)
    doctype = f'<!DOCTYPE x [<!ENTITY e SYSTEM "file://{secret}">]>'.encode()
    answer = fake.envelope("GetItem", _answer(fake)).replace(b"?><s:", b"?>" + doctype + b"<s:").replace(b"MARK", b"&e;")
    fake.answers["GetItem"] = (200, {}, answer)
    assert "FILE" not in one.load(ref).subject


def _answer(fake):
    class Ids:
        def find(self, _):
            return [{"Id": "m"}]

        def iter(self, _):
            return []

    return fake.on_GetItem(Ids())


# ---- signing in ----------------------------------------------------------


@pytest.mark.parametrize("closing", [False, True])
def test_a_wrong_password_is_tried_once(start, source, closing):
    fake = start()
    fake.closed_connections = closing
    with pytest.raises(AuthFailed) as raised:
        source(fake, password="wrong-password").folders()
    assert len(fake.authorization) == 1
    assert "wrong-password" not in str(raised.value) and "secret detail" not in str(raised.value)


def test_a_changed_password_takes_effect(start, source):
    fake = start()
    good = source(fake)
    assert good.folders()
    with pytest.raises(AuthFailed):
        source(fake, password="wrong-password").folders()
    fake.password = "new-password"
    assert source(fake).folders()


def test_nothing_stays_in_exchangelibs_cache_and_close_frees_the_session(start, source):
    from exchangelib.protocol import Protocol

    one = source(start())
    one.folders()
    protocol = one._client._protocol
    assert protocol.session_pool_size == 1 and not Protocol._protocol_cache
    one.close()
    assert protocol.session_pool_size == 0
    assert one.folders()  # connects again


def test_ntlm_signs_in(start, source, tmp_path, monkeypatch):
    users = tmp_path / "users"
    users.write_text("EXAMPLE:reader:right-password\n")
    monkeypatch.setenv("NTLM_USER_FILE", str(users))
    fake = start(auth="ntlm")
    _mail_with_files(fake)
    one = source(fake)
    [ref] = one.refs(SINCE)
    assert one.load(ref).attachments[0].read() == PDF
    # One handshake for the connection: asked without a login first, then negotiate and authenticate.
    sent = [header for header in fake.authorization if header]
    assert len(sent) == 2 and all(header.startswith("NTLM TlRMTVNTUA") for header in sent)


def test_ntlm_binds_the_login_to_the_certificate(start, source, tmp_path, monkeypatch):
    import base64

    import spnego

    users = tmp_path / "users"
    users.write_text("EXAMPLE:reader:right-password\n")
    monkeypatch.setenv("NTLM_USER_FILE", str(users))
    bindings = []
    client = spnego.client
    monkeypatch.setattr(spnego, "client", lambda *args, **kwargs: bindings.append(kwargs["channel_bindings"]) or client(*args, **kwargs))
    fake = start(auth="ntlm")
    source(fake).folders()
    # Exchange with Extended Protection refuses logins without it.
    assert bindings and bindings[0].application_data.startswith(b"tls-server-end-point:")
    assert base64.b64decode(fake.authorization[1][5:]).startswith(b"NTLMSSP\0\x01")


@pytest.mark.parametrize("closing", [False, True])
def test_ntlm_with_a_wrong_password(start, source, tmp_path, monkeypatch, closing):
    users = tmp_path / "users"
    users.write_text("EXAMPLE:reader:right-password\n")
    monkeypatch.setenv("NTLM_USER_FILE", str(users))
    fake = start(auth="ntlm")
    fake.closed_connections = closing
    with pytest.raises(AuthFailed):
        source(fake, password="wrong-password").folders()
    assert len(fake.authorization) == 3
    assert not fake.operations


def test_a_method_the_server_doesnt_offer_is_no_wrong_password(start, source):
    fake = start()
    with pytest.raises(SourceError, match="NTLM") as raised:
        source(fake, auth="ntlm").folders()
    assert not isinstance(raised.value, AuthFailed)
    assert fake.authorization == [""]


def test_a_password_basic_cant_send(start, source):
    with pytest.raises(SourceError, match="Use NTLM") as raised:
        source(start(), password="p€").folders()
    assert "€" not in str(raised.value)


# ---- TLS and where requests go -------------------------------------------


def test_two_accounts_with_different_cas_at_the_same_time(start, source, ca, monkeypatch, tmp_path):
    other = Ca("Two")
    first, second = start(), start(other)
    # What requests would use instead of the account's own.
    bundle = tmp_path / "bundle.pem"
    bundle.write_text(ca.pem + other.pem)
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(bundle))
    results: dict[str, list] = {"right": [], "crossed": []}
    barrier = threading.Barrier(4)

    def run(kind, fake, pem):
        barrier.wait()
        for _ in range(5):
            one = source(fake, ca_certificate=pem)
            try:
                results[kind].append(one.folders())
            except SourceError as exc:
                results[kind].append(str(exc))
            finally:
                one.close()

    jobs = [("right", first, ca.pem), ("right", second, other.pem), ("crossed", first, other.pem), ("crossed", second, ca.pem)]
    threads = [threading.Thread(target=run, args=job) for job in jobs]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(results["right"]) == len(results["crossed"]) == 10
    assert all(isinstance(result, list) for result in results["right"])
    assert all("certificate" in result for result in results["crossed"])


def test_through_a_proxy_the_tls_is_the_same(start, source, ca, monkeypatch):
    """HTTPS_PROXY is used as elsewhere in the app; it only sees the host name."""
    fake = start()
    seen: list[bytes] = []
    listener = socket.create_server(("127.0.0.1", 0))

    def pump(one, two):
        with contextlib.suppress(OSError):
            while data := one.recv(65536):
                two.sendall(data)

    def serve():
        for _ in range(2):
            client, _ = listener.accept()
            request = b""
            while not request.endswith(b"\r\n\r\n"):
                request += client.recv(1)
            seen.append(request)
            server = socket.create_connection(("127.0.0.1", fake.port))
            client.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
            for pair in ((client, server), (server, client)):
                threading.Thread(target=pump, args=pair, daemon=True).start()

    threading.Thread(target=serve, daemon=True).start()
    monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{listener.getsockname()[1]}")
    monkeypatch.setenv("NO_PROXY", "")
    monkeypatch.setenv("no_proxy", "")
    assert source(fake).folders()
    with pytest.raises(SourceError, match="certificate"):
        source(fake, ca_certificate=Ca("Two").pem).folders()
    listener.close()
    assert len(seen) == 2 and all(request.startswith(b"CONNECT localhost:") and b"uthorization" not in request for request in seen)


def test_without_an_own_ca_the_public_ones_count(start, source, ca, tmp_path, monkeypatch):
    fake = start()
    bundle = tmp_path / "bundle.pem"
    bundle.write_text(ca.pem)
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(bundle))
    with pytest.raises(SourceError, match="certificate"):
        source(fake, ca_certificate="").folders()
    assert not fake.authorization


def test_the_host_name_is_checked(start, source):
    fake = start(host="other.example.com")
    with pytest.raises(SourceError, match="certificate"):
        source(fake).folders()
    assert not fake.authorization


@pytest.mark.parametrize("pem", ["nonsense", "-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----", "-----BEGIN PRIVATE KEY-----", "ü"])
def test_an_own_ca_that_is_none(start, source, pem):
    fake = start()
    with pytest.raises(SourceError, match="own CA"):
        source(fake, ca_certificate=pem).folders()


@pytest.mark.parametrize("status", [301, 302, 307, 308])
def test_redirects_are_not_followed(start, source, status):
    fake, elsewhere = start(), start()
    for target in (elsewhere.url, "/ews/genericerrorpage.htm?aspxerrorpath=/ews/exchange.asmx"):
        fake.answers["ConvertId"] = (status, {"Location": target}, b"")
        with pytest.raises(SourceError, match="redirects") as raised:
            source(fake).folders()
        assert not isinstance(raised.value, Unavailable)
    assert not elsewhere.authorization


def test_a_session_only_reaches_the_entered_address():
    import requests

    from scanbutler.ingress.ews_http import connect, tls_context

    protocol = connect("https://mail.example.com/EWS/Exchange.asmx", "u", "p", "basic", tls_context(""))
    session = protocol.create_session()
    for url in ("https://other.example.com/", "http://mail.example.com/EWS/Exchange.asmx"):
        with pytest.raises(requests.exceptions.InvalidSchema):
            session.get_adapter(url)


# ---- trouble at the server -----------------------------------------------


def _busy(milliseconds=None):
    wait = f'<t:MessageXml xmlns:t="{fake_ews.T[1:-1]}"><t:Value Name="BackOffMilliseconds">{milliseconds}</t:Value></t:MessageXml>' if milliseconds else ""
    code = '<e:ResponseCode xmlns:e="http://schemas.microsoft.com/exchange/services/2006/errors">ErrorServerBusy</e:ResponseCode>'
    return (
        500,
        {"Content_Type": "text/xml"},
        (
            '<?xml version="1.0"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body><s:Fault>'
            f"<faultcode>x</faultcode><faultstring>busy</faultstring><detail>{code}{wait}</detail></s:Fault></s:Body></s:Envelope>"
        ).encode(),
    )


@pytest.mark.parametrize(
    ("answer", "seconds"),
    [
        (_busy(297749), 297.749),
        (_busy(), None),
        ((503, {"Retry_After": "120"}, b""), 120),
        ((503, {}, b""), None),
        ((502, {}, b""), None),
        ("ErrorMailboxStoreUnavailable", None),
        ("ErrorTimeoutExpired", None),
    ],
)
def test_a_busy_server_is_unavailable(start, source, answer, seconds):
    fake = start()
    fake.answers["FindFolder"] = answer
    with pytest.raises(Unavailable) as raised:
        source(fake).folders()
    assert raised.value.retry_after == seconds
    assert fake.operations.count("FindFolder") == 1


def test_busy_while_reading_a_mail_is_not_the_mails_fault(start, source):
    fake = start()
    fake.mails = [Mail("m", "inbox")]
    one = source(fake)
    [ref] = one.refs(SINCE)
    fake.answers["GetItem"] = _busy(5000)
    with pytest.raises(Unavailable):
        one.load(ref)


@pytest.mark.parametrize("code", ["ErrorNonExistentMailbox", "ErrorAccessDenied", "ErrorSomethingNew"])
def test_other_refusals_are_plain_errors(start, source, code):
    fake = start()
    fake.answers["FindFolder"] = code
    with pytest.raises(SourceError) as raised:
        source(fake).folders()
    assert type(raised.value) is SourceError and "Invoice" not in str(raised.value)


def test_a_server_that_is_no_exchange(start, source):
    fake = start()
    fake.answers["ConvertId"] = (200, {}, b"<html>Welcome</html>")
    with pytest.raises(SourceError) as raised:
        source(fake).folders()
    assert "Welcome" not in str(raised.value)
    fake.answers["ConvertId"] = (404, {}, b"")
    with pytest.raises(SourceError, match="404"):
        source(fake).folders()


def test_an_unreachable_or_silent_server(start, source, monkeypatch):
    from scanbutler.ingress import ews_http

    fake = start()
    one = source(fake)
    gate = threading.Event()
    fake.answers["ConvertId"] = lambda: gate.wait(10) and None
    monkeypatch.setattr(ews_http.AccountProtocol, "TIMEOUT", 0.3)
    with pytest.raises(Unavailable):
        one.folders()
    gate.set()
    with pytest.raises(Unavailable):
        source(fake, server="https://localhost:1").folders()


def test_logs_hold_no_login_and_no_mail(start, source, caplog):
    caplog.set_level(logging.DEBUG)
    fake = start()
    _mail_with_files(fake)
    one = source(fake)
    [ref] = one.refs(SINCE)
    item = one.load(ref)
    item.attachments[0].read()
    item.body()
    fake.answers["GetItem"] = (500, {}, b"boom")
    with pytest.raises(SourceError):
        one.load(ref)
    assert not {record.name.split(".")[0] for record in caplog.records} & {"exchangelib", "requests_ntlm", "spnego", "urllib3"}
    assert "right-password" not in caplog.text and "Invoice" not in caplog.text
