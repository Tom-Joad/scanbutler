from __future__ import annotations

import base64
import re
from datetime import UTC, datetime, timedelta, timezone

import pytest

from scanbutler.ingress import imap, imap_wire, model
from scanbutler.ingress.imap import ImapSource
from scanbutler.ingress.model import Account, AuthFailed, ItemError, SourceError, Unavailable

from .fake_imap import FakeImap, Folder
from .fake_mail import PDF, Hangup, crlf, mail, make_ca

SINCE = datetime(2026, 1, 1, tzinfo=UTC)
DAY = datetime(2026, 1, 2, 10, tzinfo=UTC)


@pytest.fixture(scope="session")
def certificate(tmp_path_factory):
    return make_ca(tmp_path_factory.mktemp("ca"))


@pytest.fixture
def start(certificate):
    servers, sources = [], []

    def begin(mails=(), *, settings=None, picked=(), secret="right", **server):
        fake = FakeImap(certificate[1], **server)
        servers.append(fake)
        fake.folders.get(b"INBOX", Folder()).mails.update({uid: (raw, date) for uid, raw, date in mails})
        account = Account("0" * 16, "Test", "imap", folders=list(picked))
        account.settings = {"host": "localhost", "port": str(fake.port), "encryption": "tls" if fake.implicit_tls else "starttls"}
        account.settings |= {"username": "me@example.com", "ca_certificate": certificate[0]} | (settings or {})
        account.secrets = {"password": secret}
        source = ImapSource(account, lambda *_: None)
        sources.append(source)
        return fake, source

    yield begin
    for source in sources:
        source.close()
    for fake in servers:
        fake.close()
        assert fake.mutating() == []
        assert fake.errors == []


def test_reads_a_mail_without_loading_its_attachment(start):
    raw = mail(files=(("a.pdf", PDF), ("big.pdf", bytes(3_000_000))))
    fake, source = start([(5, raw, DAY)])
    (ref,) = source.refs(SINCE)
    assert (ref.key, ref.folder, ref.date) == ("77/5/INBOX", "INBOX", DAY)
    item = source.load(ref)
    assert (item.sender, item.subject, item.date) == ("Shop <shop@example.com>", "Invoice", DAY)
    assert [(a.key, a.name) for a in item.attachments] == [("2", "a.pdf"), ("3", "big.pdf")]
    assert item.attachments[0].read() == PDF
    assert item.body().text.strip() == "Hello"
    assert fake.sent < 100_000


def test_same_result_as_from_the_whole_mail(start):
    nested = crlf("Subject: n\nContent-Type: multipart/mixed; boundary=o\n\n--o\nContent-Type: message/rfc822\n\n") + mail()
    nested += crlf(
        '\n--o\nContent-Type: multipart/mixed; boundary=i\n\n--i\n\ntext\n--i\nContent-Type: application/pdf; name="q.pdf"\n\nQ\n--i--\n--o--'
    )
    single = crlf('Content-Type: application/pdf; name="s.pdf"\nContent-Transfer-Encoding: base64\n\n') + base64.b64encode(PDF) + b"\r\n"
    for raw in (mail(), nested, single):
        fake, source = start([(1, raw, DAY)])
        whole_fake, whole = start([(1, raw, DAY)])
        whole_fake.answers = {"UID FETCH 1 (UID INTERNALDATE RFC822.SIZE BODYSTRUCTURE": "TAG BAD can't"}
        items = [s.load(next(s.refs(SINCE))) for s in (source, whole)]
        seen = [[(a.key, a.name, a.content_type, a.read()) for a in item.attachments] for item in items]
        assert seen[0] == seen[1] and len(seen[0]) == 1
        assert items[0].body() == items[1].body()
        assert items[0].message_id == items[1].message_id
        assert any("BODY.PEEK[]" in line for line in whole_fake.commands) and not any("BODY.PEEK[]" in line for line in fake.commands)


@pytest.mark.parametrize(
    "structure",
    [
        '(("text" "plain" NIL NIL NIL "7bit" 0 0) "mixed" NIL NIL NIL)',
        '("text" "plain" NIL NIL NIL "7bit" 5 1)',
        "NIL",
        "(((",
        "5",
        "(NIL NIL)",
        '("a" "b" "c" (("d")) () "e" "f")',
        "(" * 200 + ")" * 200,
    ],
)
def test_useless_structure_falls_back_to_the_whole_mail(start, structure):
    fake, source = start([(1, mail(), DAY)])
    header = mail().partition(b"\r\n\r\n")[0].decode() + "\r\n\r\n"
    answer = f"* 1 FETCH (UID 1 BODYSTRUCTURE {structure} BODY[HEADER] {{{len(header)}}}\r\n{header})\r\nTAG OK done"
    fake.answers = {"UID FETCH 1 (UID INTERNALDATE RFC822.SIZE BODYSTRUCTURE": answer}
    assert source.load(next(source.refs(SINCE))).attachments[0].read() == PDF


def test_exact_time_and_order(start):
    zone = timezone(timedelta(hours=-11))
    mails = [
        (9, mail(), SINCE + timedelta(seconds=1)),
        (3, mail(), (SINCE + timedelta(hours=1)).astimezone(zone)),
        (4, mail(), SINCE - timedelta(seconds=1)),
    ]
    fake, source = start(mails + [(5, mail(), SINCE)])
    assert [ref.data.uid for ref in source.refs(SINCE)] == [5, 9, 3]
    assert any("SINCE 31-Dec-2025" in line for line in fake.commands)


def test_many_mails_are_listed_in_batches(start, monkeypatch):
    monkeypatch.setattr(imap, "BATCH", 10)
    fake, source = start([(uid, b"Subject: x\r\n\r\n", DAY) for uid in range(1, 100, 2)] + [(uid, b"\r\n", DAY) for uid in range(200, 225)])
    assert len(list(source.refs(SINCE))) == 75
    fetches = [line for line in fake.commands if "UID FETCH" in line]
    assert len(fetches) == 8 and "200:209" in fetches[5]


def test_search_answer_longer_than_imaplib_allows(start):
    fake, source = start([(1, mail(), DAY)])
    fake.answers = {"UID SEARCH": "* SEARCH " + "9" * 2_000_000 + " 1\r\nTAG OK done"}
    assert len(list(source.refs(SINCE))) == 1


FOLDERS = {
    b"INBOX": Folder(),
    b"Rechnungen &AMQ-rzte": Folder(),
    b"Tom &- Co": Folder(),
    b'Quote "x" \\': Folder(),
    b"Parent": Folder("\\Noselect"),
    b"Parent/Child": Folder(),
    b"[Gmail]/All Mail": Folder("\\All"),
    b"[Gmail]/Odd": Folder("\\Junk"),
    b"[Gmail]/Odd/Sub": Folder(),
    b"[Gmail]/Oddity": Folder(),
    b"Papierkorb": Folder("\\Noselect"),
    b"Papierkorb/2025": Folder(),
    b"Gel&APY-schte Elemente": Folder(),
    b"Unerw&APw-nscht": Folder(),
    b"Archive/SPAM": Folder(),
    b"Spamfilter rules": Folder(),
}


@pytest.mark.parametrize("capabilities", ["IMAP4rev1", "IMAP4rev1 AUTH=PLAIN SPECIAL-USE LIST-EXTENDED"])
def test_folders(start, capabilities):
    fake, source = start(folders=dict(FOLDERS))
    fake.capabilities = capabilities
    assert source.folders() == [
        "INBOX",
        "[Gmail]/All Mail",
        "[Gmail]/Oddity",
        "Parent/Child",
        'Quote "x" \\',
        "Rechnungen Ärzte",
        "Spamfilter rules",
        "Tom & Co",
    ]


def test_what_the_server_can_do_after_the_login_counts(start):
    fake, source = start(folders=dict(FOLDERS))
    fake.capabilities, fake.after_login = "IMAP4rev1 AUTH=PLAIN", "SPECIAL-USE LIST-EXTENDED"
    source.folders()
    assert any("RETURN (SPECIAL-USE)" in line for line in fake.commands)


def test_picked_folders(start):
    folders = {name: Folder(mails={7: (mail(subject=repr(name)), DAY)}) for name in FOLDERS}
    folders[b"Papierkorb/2025"].flags = ""
    fake, source = start(folders=folders, picked=['Quote "x" \\', "Rechnungen Ärzte", "inbox"])
    refs = list(source.refs(SINCE))
    assert sorted(ref.folder for ref in refs) == ["INBOX", 'Quote "x" \\', "Rechnungen Ärzte"]
    assert len({ref.key for ref in refs}) == 3
    for ref in refs:
        assert source.load(ref).attachments[0].read() == PDF
    source._account.folders = ["Papierkorb/2025", "INBOX", "Missing"]
    found = []
    with pytest.raises(SourceError, match="Papierkorb/2025"):
        for ref in source.refs(SINCE):
            found.append(ref.folder)
    assert found == ["INBOX"]
    assert not any("EXAMINE" in line and "Papierkorb" in line for line in fake.commands)


def test_folder_names():
    assert imap_wire.folder_text(b"&U,BTFw-/&ZeVnLIqe-") == "台北/日本語"
    assert imap_wire.folder_text(b"&broken") == "&broken"
    assert imap_wire.folder_text("Ärzte".encode()) == "Ärzte"
    assert len(imap._key(imap._Folder("x", b"x" * 5000), "1", 2)) <= 500
    with pytest.raises(SourceError):
        imap_wire.quote(b"a\r\nX DELETE INBOX")


def test_password_with_quotes_and_umlauts(start):
    for password, capabilities in (('a"b\\c d{5}', "IMAP4rev1"), ("pässwört €", "IMAP4rev1"), ("x" * 300 + '"', "IMAP4rev1 AUTH=PLAIN")):
        fake, source = start(password=password, secret=password)
        fake.capabilities = capabilities
        assert source.folders() == ["INBOX"]


@pytest.mark.parametrize(
    ("field", "value"),
    [*[(f, "a\r\nX1 DELETE INBOX") for f in ("username", "password", "host", "port")], ("username", "a\0b"), ("username", "a\nb")],
)
def test_line_breaks_in_settings_are_refused(start, field, value):
    fake, source = start(settings={field: value} if field != "password" else {}, secret=value if field == "password" else "right")
    with pytest.raises(SourceError):
        source.folders()
    assert fake.commands == []


def test_wrong_password_is_tried_once(start):
    for capabilities in ("IMAP4rev1", "IMAP4rev1 AUTH=PLAIN"):
        fake, source = start(secret="wrong-secret")
        fake.capabilities = capabilities
        with pytest.raises(AuthFailed) as caught:
            source.folders()
        assert "Invalid credentials" in str(caught.value) and "wrong-secret" not in str(caught.value)
        assert sum("LOGIN" in line or "AUTHENTICATE" in line for line in fake.commands) == 1


@pytest.mark.parametrize(
    ("answer", "kind"),
    [
        ("NO [UNAVAILABLE] Temporary authentication failure", Unavailable),
        ("NO [INUSE] x", Unavailable),
        ("NO [LIMIT] x", Unavailable),
        ("NO [ALERT] Too many simultaneous connections. (Failure)", Unavailable),
        ("NO Server busy, try again later", Unavailable),
        ("NO [AUTHENTICATIONFAILED] too many failures, account locked", AuthFailed),
        ("NO [ALERT] Application-specific password required", AuthFailed),
        ("NO LOGIN failed.", AuthFailed),
        ("NO your password right is wrong", AuthFailed),
        ("BAD nonsense", AuthFailed),
    ],
)
def test_reasons_of_a_refused_login(start, answer, kind):
    fake, source = start()
    fake.answers = {"AUTHENTICATE": f"TAG {answer}", "LOGIN": f"TAG {answer}"}
    with pytest.raises(SourceError) as caught:
        source.folders()
    assert type(caught.value) is kind
    assert "right" not in str(caught.value)
    # Some servers lock a mailbox after a few wrong passwords. Only an unknown command may be followed by the other one.
    attempts = [line for line in fake.commands if "AUTHENTICATE" in line or "LOGIN" in line]
    assert len(attempts) == (2 if answer.startswith("BAD") else 1)


def test_goodbye_during_login_is_no_wrong_password(start):
    def bye(session):
        session.send(b"* BYE overloaded\r\n")
        raise Hangup

    fake, source = start()
    fake.answers = {"AUTHENTICATE": bye}
    with pytest.raises(Unavailable):
        source.folders()
    assert fake.connections == 1


def test_starttls(start):
    fake, source = start([(1, mail(), DAY)], implicit_tls=False)
    assert len(list(source.refs(SINCE))) == 1
    assert {line.split(" ")[1] for line in fake.plain} == {"CAPABILITY", "STARTTLS"}


@pytest.mark.parametrize("attack", ["not offered", "refused", "preauth", "injected"])
def test_starttls_fails_closed(start, attack):
    fake, source = start(implicit_tls=False)
    if attack == "not offered":
        fake.answers = {"CAPABILITY": "* CAPABILITY IMAP4rev1\r\nTAG OK done"}
    elif attack == "refused":
        fake.answers = {"STARTTLS": "TAG NO sorry"}
    elif attack == "preauth":
        fake.greeting = "* PREAUTH welcome"
    else:
        fake.answers = {"STARTTLS": "TAG OK go\r\n* CAPABILITY IMAP4rev1 EVIL"}
    with pytest.raises(SourceError):
        source.folders()
    assert not any(word in line for line in fake.commands for word in ("LOGIN", "AUTHENTICATE", "LIST"))


def test_certificates_are_checked(start, tmp_path):
    fake, source = start(settings={"ca_certificate": ""})
    with pytest.raises(SourceError, match="certificate"):
        source.folders()
    ca, other = make_ca(tmp_path, host="mail.example.com")
    fake, source = start(settings={"ca_certificate": ca})
    fake.tls.load_cert_chain(other)
    with pytest.raises(SourceError, match="certificate"):  # right CA, wrong name
        source.folders()
    assert fake.commands == []


def test_unreachable(start):
    fake, source = start()
    fake.listener.close()
    source._account.settings["port"] = "1"
    with pytest.raises(Unavailable, match="can't be reached"):
        source.folders()


def drop(times):
    left = [times]

    def answer(session):
        if left[0]:
            left[0] -= 1
            raise Hangup

    return answer


def test_lost_connection_is_replaced_once(start):
    fake, source = start([(1, mail(), DAY)])
    ref = next(source.refs(SINCE))
    item = source.load(ref)
    fake.answers = {"UID FETCH 1 (UID BODY.PEEK": drop(1)}
    assert item.attachments[0].read() == PDF
    assert fake.connections == 2
    fake.answers = {"UID FETCH 1 (UID BODY.PEEK": drop(5)}
    with pytest.raises(Unavailable):
        item.attachments[0].read()
    assert fake.connections == 3


def test_renumbered_and_deleted_mails(start):
    fake, source = start([(1, mail(), DAY), (2, mail(), DAY)])
    first, second = source.refs(SINCE)
    item = source.load(first)
    del fake.folders[b"INBOX"].mails[1]
    with pytest.raises(ItemError):
        item.attachments[0].read()
    with pytest.raises(ItemError):
        source.load(first)
    assert source.load(second).subject == "Invoice"
    source.close()
    fake.folders[b"INBOX"].validity = 78
    with pytest.raises(ItemError, match="renumbered"):
        source.load(second)
    assert next(source.refs(SINCE)).key == "78/2/INBOX"


def test_large_attachment_stops_early(start, monkeypatch):
    monkeypatch.setattr(model, "MAX_FILE_BYTES", 2**20)
    monkeypatch.setattr(imap, "CHUNK", 2**18)
    fake, source = start([(1, mail(files=(("a.pdf", bytes(10_000_000)), ("b.pdf", PDF * 100))), DAY)])
    item = source.load(next(source.refs(SINCE)))
    with pytest.raises(ItemError, match="larger than"):
        item.attachments[0].read()
    assert fake.sent < 3 * 2**20
    assert item.attachments[1].read() == PDF * 100  # in several pieces
    assert fake.connections == 1


def test_server_that_ignores_ranges(start):
    raw = mail()
    data = re.search(rb"attachment; filename=.*?\r\n\r\n(.*)\r\n--b1--", raw, re.DOTALL)[1]
    fake, source = start([(1, raw, DAY)])
    item = source.load(next(source.refs(SINCE)))
    fake.answers = {"UID FETCH 1 (UID BODY.PEEK[2]": f"* 1 FETCH (UID 1 BODY[2] {{{len(data)}}}\r\n{data.decode()})\r\nTAG OK done"}
    assert item.attachments[0].read() == PDF


def test_announced_giant_is_refused(start):
    fake, source = start([(1, mail(), DAY)])
    ref = next(source.refs(SINCE))
    fake.answers = {"UID FETCH 1": "* 1 FETCH (UID 1 BODY[HEADER] {99999999999}\r\nabc"}
    with pytest.raises(ItemError, match="too large"):
        source.load(ref)
    fake.answers = {"UID SEARCH": "* SEARCH {99999999999}\r\nabc"}
    with pytest.raises(SourceError, match="too large"):
        list(source.refs(SINCE))


def test_busy_server_while_reading(start):
    fake, source = start([(1, mail(), DAY)])
    fake.answers = {"UID SEARCH": "TAG NO [UNAVAILABLE] later"}
    with pytest.raises(Unavailable):
        list(source.refs(SINCE))
    fake.answers = {"EXAMINE": "TAG NO [INUSE] later"}
    source.close()
    with pytest.raises(Unavailable):
        list(source.refs(SINCE))


def test_password_is_not_shown():
    account = Account("0" * 16, "x", "imap", settings={"host": "localhost", "username": "u"}, secrets={"password": "geheim"})
    from scanbutler.ingress.mailserver import Server

    assert "geheim" not in repr(Server.of(account, 993)) + repr(account)
