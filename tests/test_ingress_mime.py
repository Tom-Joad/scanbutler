from __future__ import annotations

import base64
import random
import ssl
import time
from datetime import UTC, datetime

import pytest

from scanbutler.ingress import mime, model, tls
from scanbutler.ingress.model import ItemError, Ref, SourceError

from .fake_mail import PDF, b64, crlf, mail, make_ca

REF = Ref("k", "INBOX")


def item(raw, received=None):
    return mime.parse_item(raw, REF, received)


@pytest.mark.parametrize("filler", [" ", "\t", "a", ";", '"', "\\", "; a", ' "', "=", '="', "*", "'", "=?", "%"])
def test_a_hostile_header_costs_no_time(filler):
    value = (filler * 65536)[:65536]
    started = time.monotonic()
    for shape in (f"text/plain;{value}x", f'text/plain; name="{value}', f"text/plain; name={value}x=y"):
        item(crlf(f"From: a@example.com\nSubject: {value}\nContent-Disposition: {shape}\nContent-Type: {shape}\n\n") + b"x")
    assert time.monotonic() - started < 2


@pytest.mark.parametrize(
    ("value", "params"),
    [
        ('a;x=1; y = "2  3" z=4', [("x", "1"), ("y", "2  3"), ("z", "4")]),
        ("a  x=1", [("x", "1")]),
        ("a; junk x=1;;y=2", [("x", "1"), ("y", "2")]),
    ],
)
def test_parameters(value, params):
    assert mime.parse_value(value) == ("a", params)


def names(raw):
    return [a.name for a in item(raw).attachments]


def one_file(headers, data=PDF):
    return crlf(f"From: a@example.com\nContent-Type: multipart/mixed; boundary=b\n\n--b\n{headers}\n\n") + data + b"\r\n--b--\r\n"


@pytest.mark.parametrize(
    ("header", "name"),
    [
        ('Content-Disposition: attachment; filename="a b.pdf"', "a b.pdf"),
        ("Content-Disposition: attachment; filename=Rechnung Nr 5.pdf", "Rechnung Nr 5.pdf"),
        ('Content-Disposition: attachment; filename="a;b=\\"c\\".pdf"', 'a;b="c".pdf'),
        ('Content-Disposition: attachment filename="x.pdf"', "x.pdf"),
        ('Content-Disposition: attachment; filename="open.pdf', "open.pdf"),
        ('Content-Type: application/pdf; name="=?UTF-8?B?R2Vow6RsdC5wZGY=?="', "Gehält.pdf"),
        ('Content-Type: application/pdf; name="=?iso-8859-1?Q?Geh=E4lt_=\n =?iso-8859-1?Q?M=E4rz.pdf?="', None),
        ('Content-Type: application/pdf; name="=?iso-8859-1?Q?Geh=E4lt_?=\n =?iso-8859-1?Q?M=E4rz.pdf?="', "Gehält März.pdf"),
        ("Content-Disposition: attachment; filename*=UTF-8''Geh%C3%A4lt.pdf; filename=x.pdf", "Gehält.pdf"),
        ("Content-Disposition: attachment; filename*0*=iso-8859-1'de'Geh%E4;\n filename*1*=lt%20;\n filename*2=\"M.pdf\"", "Gehält M.pdf"),
        ('Content-Disposition: attachment; filename*0="=?utf-8?Q?Geh=C3"; filename*1="=A4lt.pdf?="', "Gehält.pdf"),
        ("Content-Disposition: attachment; filename*=plain.pdf", "plain.pdf"),
        ("Content-Disposition: attachment; filename*=x-nonsense''a%FC.pdf", "aü.pdf"),
        ('Content-Disposition: attachment; filename="Gehält.pdf"', "Gehält.pdf"),
        ('Content-Disposition: attachment; filename="a\0b.pdf"', "ab.pdf"),
    ],
)
def test_file_names(header, name):
    found = names(one_file(header))
    assert len(found) == 1
    if name:
        assert found == [name]


def test_character_split_between_encoded_words():
    first, second = base64.b64encode("Gehä".encode()[:-1]).decode(), base64.b64encode("ä".encode()[1:] + b"lt").decode()
    assert mime.decode_words(f"=?utf-8?B?{first}?= =?utf-8?B?{second}?= rest") == "Gehält rest"


def test_addresses_with_commas_and_quotes():
    assert mime.addresses("=?utf-8?Q?M=C3=BCller,_Max?= <a@example.com>, b@example.com") == "Müller, Max <a@example.com>, b@example.com"
    assert mime.addresses('"=?utf-8?Q?M=C3=BCller?=" <a@example.com>') == "Müller <a@example.com>"
    assert mime.addresses('"Doe, Jane" <j@example.com>') == "Doe, Jane <j@example.com>"
    assert mime.addresses("nonsense <<>>, (") != None  # noqa: E711  only must not fail


def test_attachment_and_message_id():
    raw = mail()
    got = item(raw)
    assert [(a.key, a.name, a.content_type) for a in got.attachments] == [("2", "Rechnung.pdf", "application/pdf")]
    assert got.attachments[0].read() == PDF
    assert abs(got.attachments[0].size - len(PDF)) < 100
    assert (got.sender, got.recipients, got.subject) == ("Shop <shop@example.com>", "me@example.com", "Invoice")
    assert got.date == datetime(2026, 1, 2, 9, tzinfo=UTC)
    assert got.message_id == model.mail_id("<Invoice@example.com>", got.sender, "Invoice", "2026-01-02T09:00:00+00:00")
    assert got.body().text.strip() == "Hello"
    assert item(raw, datetime(2026, 5, 5, tzinfo=UTC)).date.month == 5


def test_received_line_wins_over_the_date_header():
    raw = crlf(
        "Received: by x.example.com; Fri, 02 Jan 2026 10:00:00 +0000\n"
        "Received: by y; Fri, 02 Jan 2015 10:00:00 +0000\nDate: Fri, 02 Jan 2015 10:00:00\n\nx"
    )
    assert item(raw).date.year == 2026
    assert item(raw.replace(b"2026", b"9x26")).date.year == 2015


@pytest.mark.parametrize("date", ["", "garbage", "Fri, 99 Foo 2026 77:00:00 +9999", "Fri, 02 Jan 1500 10:00:00 +1400", "\0\0"])
def test_broken_date_counts_as_now(date):
    assert (datetime.now(UTC) - item(f"Date: {date}\r\n\r\nx".encode()).date).total_seconds() < 60


ALTERNATIVE = """Subject: x
Content-Type: multipart/mixed; boundary=out

--out
Content-Type: multipart/related; boundary="in ner"

--in ner
Content-Type: multipart/alternative; boundary=alt

--alt
Content-Type: text/plain; charset=nonsense

plain ä
--alt
Content-Type: text/html; charset=utf-8
Content-Transfer-Encoding: quoted-printable

<p>r=C3=ADch <img src=3D"cid:logo@x"></p>
--alt--

--in ner
Content-Type: image/png; name=logo.png
Content-ID: <logo@x>
Content-Transfer-Encoding: base64

iVBORw==
--in ner
Content-Type: image/png
Content-ID: <unused@x>

nope
--in ner--

--out
Content-Type: application/octet-stream
Content-Disposition: attachment; filename=a.pdf

%PDF-x
--out--
"""


def test_html_with_alternative_and_pictures():
    got = item(crlf(ALTERNATIVE))
    body = got.body()
    assert body.text == "plain ä"
    assert "rích" in body.html
    assert body.images == {"logo@x": ("image/png", b"\x89PNG")}
    assert [(a.key, a.name) for a in got.attachments] == [("1.2", "logo.png"), ("1.3", ""), ("2", "a.pdf")]
    assert got.attachments[2].read() == b"%PDF-x"


def test_text_around_an_attachment_is_kept():
    raw = crlf(
        "Content-Type: multipart/mixed; boundary=b\n\n--b\nContent-Type: text/html\n\n<p>one</p>\n--b\n\n"
        "two <\n--b\nContent-Type: text/html\n\n<p>three</p>\n--b--"
    )
    assert item(raw).body().html == "<p>one</p>\n<pre>two &lt;</pre>\n<p>three</p>"


def test_signed_mail():
    inner = mail().partition(b"MIME-Version: 1.0\r\n")[2]
    raw = crlf(
        'Subject: s\nContent-Type: multipart/signed; micalg=sha-256; protocol="application/pkcs7-signature"; boundary="sig"\n\nSigned\n--sig\n'
    )
    raw += inner + crlf("\n--sig\nContent-Type: application/pkcs7-signature; name=smime.p7s\nContent-Transfer-Encoding: base64\n\nAAAA\n--sig--\n")
    got = item(raw)
    assert [(a.key, a.name) for a in got.attachments] == [("1.2", "Rechnung.pdf"), ("2", "smime.p7s")]
    assert got.attachments[0].read() == PDF
    assert got.body().text.strip() == "Hello"


def test_attached_mail_stays_closed():
    raw = (
        crlf('Content-Type: multipart/mixed; boundary=o\n\n--o\n\nouter\n--o\nContent-Type: message/rfc822; name="old.eml"\n\n')
        + mail()
        + b"\r\n--o--"
    )
    got = item(raw)
    assert got.attachments == () and got.body().text == "outer"


def test_mail_that_is_only_a_pdf():
    got = item(crlf("Content-Type: application/pdf\nContent-Transfer-Encoding: base64\n\n") + b64(PDF))
    assert [(a.key, a.read()) for a in got.attachments] == [("1", PDF)]


@pytest.mark.parametrize("change", ["missing", "wrong", "cut off"])
def test_broken_boundaries(change):
    raw = mail()
    if change == "missing":
        raw = raw.replace(b'; boundary="b1"', b"")
    elif change == "wrong":
        raw = raw.replace(b'boundary="b1"', b'boundary="zz"')
    else:
        raw = raw.removesuffix(b"--b1--\r\n")
    got = item(raw)
    assert got.attachments[0].read() == PDF
    assert got.body().text.strip() == "Hello"


def test_boundary_that_starts_like_another():
    raw = crlf(
        "Content-Type: multipart/mixed; boundary=a\n\n--a\nContent-Type: multipart/mixed; boundary=ab\n\n"
        "--ab\n\ninner\n--ab\nContent-Type: application/pdf\n\nP\n--ab--\n--a\nContent-Type: application/pdf\n\nQ\n--a--"
    )
    assert [a.read() for a in item(raw).attachments] == [b"P", b"Q"]


@pytest.mark.parametrize(
    ("encoding", "data"),
    [
        ("base64", b64(PDF)),
        ("BASE64 ;", b64(PDF).replace(b"\r\n", b" !\r\n")),
        ("base64", b64(PDF[:100]) + b64(PDF[100:])),  # padding in the middle
        ("base64", b64(PDF).rstrip(b"=\r\n")),
        ("base64", PDF),  # not encoded at all
        ("binary", PDF),
        ("", PDF),
        (
            "x-uuencode",
            b"begin 644 a.pdf\r\n" + b"".join(__import__("binascii").b2a_uu(PDF[i : i + 45]) for i in range(0, len(PDF), 45)) + b"`\r\nend\r\n",
        ),
        ("quoted-printable", __import__("binascii").b2a_qp(PDF, istext=False)),
    ],
)
def test_transfer_encodings(encoding, data):
    assert item(one_file(f"Content-Type: application/pdf\nContent-Transfer-Encoding: {encoding}", data)).attachments[0].read() == PDF


@pytest.mark.parametrize("size", (1, 2, 3, 5))
def test_base64_in_pieces(size):
    data = b64(PDF[:90]) + b64(PDF[90:131])
    assert mime.decode((data[i : i + size] for i in range(0, len(data), size)), "base64") == PDF[:131]


def test_too_large_file(monkeypatch):
    monkeypatch.setattr(model, "MAX_FILE_BYTES", 2**20)
    for encoding, data in (("base64", b64(bytes(2**20 + 1))), ("binary", bytes(2**20 + 1)), ("base64", b"!" * 3 * 2**20)):
        read = 0

        def chunks(data=data):
            nonlocal read
            for at in range(0, len(data), 2**16):
                read += 2**16
                yield data[at : at + 2**16]

        with pytest.raises(ItemError, match="larger than 1 MB"):
            mime.decode(chunks(), encoding)
        assert read < 3 * 2**20


def test_dangerous_and_unknown_charsets():
    for charset in ("punycode", "unicode_escape", "hex", "zlib", "rot13", "\0", "x" * 500, "utf-16"):
        assert isinstance(mime.to_text(b"a\\x41\xe4", charset), str)
    assert mime.to_text(b"\\x41", "unicode_escape") == "\\x41"


def test_bombs_are_refused_quickly():
    start = time.monotonic()
    deep = b"".join(b"Content-Type: multipart/mixed; boundary=b%d\r\n\r\n--b%d\r\n" % (n, n) for n in range(5000))
    many = b"Content-Type: multipart/mixed; boundary=b\r\n\r\n" + b"--b\r\n\r\nx\r\n" * 100000
    unnamed = b"Content-Type: multipart/mixed\r\n\r\n" + b"\n--x" * 200000
    for raw in (deep, many, unnamed):
        with pytest.raises(ItemError):
            item(raw)
    for raw in (
        b"To: " + b"a@example.com, " * 100000 + b"\r\n\r\n",
        b"To: " + b"(" * 100000 + b"\r\n\r\n",
        b"To: " + b'"' * 100001 + b"\r\n\r\n",
        b"Subject: " + b"=?utf-8?q?a?= " * 100000 + b"\r\n\r\n",
        b"Subject: " + b"=?" * 100000 + b"\r\n\r\n",
        b"From: " + b"=?utf-8?q?a?= b" * 100000 + b"\r\n\r\n",
        b"Content-Type: a/b" + b'; a="' * 100000 + b"\r\n\r\n",
        b"Content-Type: a/b;" + b" " * 100000 + b"\r\n\r\n",
        b"Date: " + b"1 " * 100000 + b"\r\n\r\n",
        b"\r\n" + b"--b" * 100000,
    ):
        item(raw)
    assert time.monotonic() - start < 10


def test_random_damage_never_escapes():
    rng = random.Random(4)
    samples = [mail(), crlf(ALTERNATIVE)]
    for _ in range(1500):
        raw = bytearray(rng.choice(samples))
        for _ in range(rng.randint(1, 30)):
            at = rng.randrange(len(raw))
            how = rng.random()
            if how < 0.4:
                raw[at] = rng.randrange(256)
            elif how < 0.7:
                del raw[at : at + rng.randint(1, 40)]
            else:
                raw[at:at] = rng.choice([b"\r\n", b"\0", b'"', b"=?", b"--b1", b";", b"\xff", b"'"])
        try:
            got = item(bytes(raw))
            got.body()
            for attachment in got.attachments:
                attachment.read()
        except ItemError:
            pass


def test_tls_context(tmp_path):
    ca, _ = make_ca(tmp_path)
    for ctx in (tls.context(), tls.context(ca)):
        assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname
        assert ctx.minimum_version == ssl.TLSVersion.TLSv1_2
    for bad in ("hello", "-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----", "ä"):
        with pytest.raises(SourceError, match="PEM"):
            tls.context(bad)
