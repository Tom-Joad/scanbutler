from __future__ import annotations

from datetime import UTC, datetime

import pytest

from scanbutler.ingress import model
from scanbutler.ingress.model import Account, AuthFailed, ItemError, SourceError, Unavailable
from scanbutler.ingress.pop import PopSource

from .fake_mail import PDF, Hangup, crlf, mail, make_ca
from .fake_pop import FakePop

SINCE = datetime(2026, 1, 1, tzinfo=UTC)
OLD = "Fri, 02 Jan 2015 10:00:00 +0000"


@pytest.fixture(scope="session")
def certificate(tmp_path_factory):
    return make_ca(tmp_path_factory.mktemp("ca"))


@pytest.fixture
def start(certificate):
    servers, sources = [], []

    def begin(mails=None, *, settings=None, secret="right", **server):
        fake = FakePop(certificate[1], mails=mails, **server)
        servers.append(fake)
        account = Account("0" * 16, "Test", "pop", folders=["Ignored"])
        account.settings = {"host": "localhost", "port": str(fake.port), "encryption": "tls" if fake.implicit_tls else "starttls"}
        account.settings |= {"username": "me@example.com", "ca_certificate": certificate[0]} | (settings or {})
        account.secrets = {"password": secret}
        source = PopSource(account, lambda *_: None)
        sources.append(source)
        return fake, source

    yield begin
    for source in sources:
        source.close()
    for fake in servers:
        fake.close()
        assert fake.mutating() == []
        assert fake.errors == []


def retrieved(fake):
    return [line for line in fake.commands if line.startswith("RETR")]


def test_reads_mails(start):
    fake, source = start({"id-1": mail(), "id-2": mail(subject="Two")})
    assert source.folders() == ["Inbox"]
    refs = list(source.refs(SINCE))
    assert [(ref.key, ref.folder, ref.date) for ref in refs] == [("id-1", "Inbox", None), ("id-2", "Inbox", None)]
    item = source.load(refs[1])
    assert (item.subject, item.attachments[0].name, item.attachments[0].read()) == ("Two", "Rechnung.pdf", PDF)
    assert item.date == datetime(2026, 1, 2, 9, tzinfo=UTC)
    assert item.body().text.strip() == "Hello"
    assert retrieved(fake) == ["RETR 2"] and fake.connections == 1


def test_reading_is_taken_back(start):
    """Dovecot marks a mail as read with RETR, and forgets it with RSET."""
    fake, source = start({"a": mail(), "b": mail()})
    for answers in ({}, {"RSET": "-ERR what?"}):
        fake.answers = answers
        for ref in source.refs(SINCE):
            assert source.load(ref).attachments[0].read() == PDF
    after = [following.split(" ")[0] for line, following in zip(fake.commands, fake.commands[1:], strict=False) if line.startswith("RETR")]
    assert after == ["RSET"] * 4


def test_old_mails_and_plain_texts_are_not_loaded(start):
    fake, source = start({"old": mail(date=OLD), "text": crlf("Date: Fri, 02 Jan 2026 10:00:00 +0000\nSubject: t\n\n.dot\n..two\nend")})
    old, text = map(source.load, source.refs(SINCE))
    assert old.date.year == 2015 and text.attachments == () and retrieved(fake) == []
    assert text.body().text == ".dot\r\n..two\r\nend\r\n"
    assert retrieved(fake) == ["RETR 2"]
    assert [a.read() for a in old.attachments] == [PDF] and len(old.attachments) == 1
    assert retrieved(fake) == ["RETR 2", "RETR 1"]


@pytest.mark.parametrize("known", [True, False])
def test_server_without_top(start, known):
    fake, source = start({"a": mail(), "b": mail()})
    fake.answers = {"TOP": "-ERR what?"}
    if known:
        fake.capabilities = ["UIDL"]
    else:
        fake.answers["CAPA"] = "-ERR what?"
    for ref in source.refs(SINCE):
        assert source.load(ref).attachments[0].read() == PDF
    assert sum(line.startswith("TOP") for line in fake.commands) == (0 if known else 1)


def test_very_long_lines(start):
    raw = mail(text="x" * 200_000 + "\n." + "y" * 70_000)
    fake, source = start({"a": raw})
    text = source.load(next(source.refs(SINCE))).body().text
    assert len(text) == 270_003 and "\n.y" in text


def test_server_without_uidl(start):
    fake, source = start({"a": mail()})
    fake.answers = {"UIDL": "-ERR what?"}
    with pytest.raises(SourceError, match="UIDL"):
        source.folders()


def test_numbers_are_renewed_with_the_connection(start):
    fake, source = start({"a": mail(subject="A"), "b": mail(subject="B")})
    a, b = source.refs(SINCE)
    del fake.mails["a"]
    left = [1]

    def drop(session):
        if left[0]:
            left[0] = 0
            raise Hangup

    fake.answers = {"TOP": drop}
    assert source.load(b).subject == "B"
    assert fake.connections == 2
    with pytest.raises(ItemError):
        source.load(a)


def test_too_large_mail(start, monkeypatch):
    monkeypatch.setattr(model, "MAX_FILE_BYTES", 2**20)
    fake, source = start({"big": mail(files=(("a.pdf", bytes(4_000_000)),)), "ok": mail()})
    big, ok = source.refs(SINCE)
    with pytest.raises(ItemError, match="larger"):
        source.load(big)
    assert retrieved(fake) == []
    source._sizes = {}  # a server that doesn't tell
    with pytest.raises(ItemError, match="larger"):
        source.load(big)
    assert source.load(ok).attachments[0].read() == PDF


def test_password_with_umlauts(start):
    for offers in (["UIDL", "TOP"], ["UIDL", "TOP", "SASL LOGIN PLAIN"]):
        fake, source = start(password="pässwört €", secret="pässwört €")
        fake.capabilities = offers
        assert source.folders() == ["Inbox"]


@pytest.mark.parametrize(
    ("answer", "kind"),
    [
        (None, AuthFailed),
        ("-ERR [AUTH] wrong", AuthFailed),
        ("-ERR Login failed", AuthFailed),
        ("-ERR [IN-USE] mailbox locked", Unavailable),
        ("-ERR [SYS/TEMP] x", Unavailable),
        ("-ERR [LOGIN-DELAY] x", Unavailable),
        ("-ERR Unable to lock maildrop", Unavailable),
    ],
)
def test_refused_login(start, answer, kind):
    fake, source = start(secret="wrong-secret")
    if answer:
        fake.answers = {"PASS": answer}
    with pytest.raises(SourceError) as caught:
        source.folders()
    assert type(caught.value) is kind and "wrong-secret" not in str(caught.value)
    assert sum(line.startswith("PASS") for line in fake.commands) == 1


def test_line_breaks_are_refused(start):
    fake, source = start(secret="a\r\nDELE 1")
    with pytest.raises(SourceError):
        source.folders()
    assert fake.commands == []


def test_starttls(start):
    fake, source = start({"a": mail()}, implicit_tls=False)
    assert len(list(source.refs(SINCE))) == 1
    assert fake.plain == ["CAPA", "STLS"]
    for answers in ({"CAPA": "+OK\r\nUIDL\r\n."}, {"STLS": "-ERR no"}, {"CAPA": "-ERR no"}):
        fake, source = start(implicit_tls=False)
        fake.answers = answers
        with pytest.raises(SourceError):
            source.folders()
        assert not any(line.startswith(("USER", "PASS", "AUTH")) for line in fake.commands)


def test_certificate_is_checked(start):
    fake, source = start(settings={"ca_certificate": ""})
    with pytest.raises(SourceError, match="certificate"):
        source.folders()
    assert fake.commands == []


def test_uidl_names(start):
    long = "x" * 5000
    fake, source = start({long: mail(), "a b": mail()})
    keys = [ref.key for ref in source.refs(SINCE)]
    assert len(keys[0]) < 500 and keys[1] == "a b"
