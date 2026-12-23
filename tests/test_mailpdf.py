"""Mails as PDFs: readable, and nothing in a mail reaches the network, a file or the header block."""

from __future__ import annotations

import base64
import functools
import http.server
import io
import subprocess
import threading
from datetime import datetime, timezone

import pikepdf
import pytest
from PIL import Image, ImageFile

from scanbutler import mailpdf, mailrender, pdfops
from scanbutler.ingress.model import Attachment, Item, ItemError, MailBody, Ref, Unavailable

A4 = (595.28, 841.89)


@pytest.fixture(autouse=True)
def pillow_stays_strict():
    """WeasyPrint makes Pillow accept cut-off images. The service draws in a process of its own; here it would reach other tests."""
    yield
    ImageFile.LOAD_TRUNCATED_IMAGES = False



def picture(kind="PNG", size=(40, 20), color="#c02020") -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, kind)
    return out.getvalue()


def mail(subject="Subject", sender="Shop <shop@example.com>", names=(), date=datetime(2026, 7, 1, 22, 30, tzinfo=timezone.utc)):
    files = tuple(Attachment(name, name, lambda: b"") for name in names)
    return Item(Ref("1"), date, files, sender=sender, recipients="Me <me@example.com>", subject=subject)


def in_this_process(folder, mode):
    """mailpdf._render without the process around it: starting Python and WeasyPrint takes most of a second.

    Its limits aren't set here, so what a test finds refused was refused by
    the cleaning and the fetcher alone. The fonts are embedded whole: cutting
    them down to the letters used takes longer than all the rest.
    """
    write = mailrender._pdf

    def whole_fonts(document, scale):
        document.write_pdf = functools.partial(document.write_pdf, full_fonts=True)
        return write(document, scale)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(mailrender, "_pdf", whole_fonts)
        patch.setattr(mailrender, "_limit", lambda: None)
        return "not drawn" if mailrender.main(folder, mode) else None


@pytest.fixture
def draw(tmp_path, monkeypatch):
    """The PDF of a mail as (text of all pages, path), drawn in the test's own process."""
    monkeypatch.setattr(mailpdf, "_render", in_this_process)
    return drawer(tmp_path)


@pytest.fixture
def draw_as_the_service(tmp_path):
    """The same with the process and its limits."""
    return drawer(tmp_path)


def drawer(tmp_path):
    def run(html="", text="", images=None, item=None):
        path = tmp_path / "mail.pdf"
        path.write_bytes(mailpdf.mail_to_pdf(item or mail(), MailBody(text=text, html=html, images=images or {})))
        with pikepdf.open(path) as pdf:
            for page in pdf.pages:
                assert [float(v) for v in page.mediabox] == pytest.approx([0, 0, *A4], abs=0.5)
        return " ".join("\n".join(pdfops.page_texts(path)).split()), path

    return run


def pixels(path):
    with pdfops._PDFIUM:
        document = pdfops.pdfium.PdfDocument(str(path))
        image = document[0].render(scale=1).to_pil().convert("RGB")
        document.close()
    return image


def has_color(path, wanted, tolerance=40) -> bool:
    return any(all(abs(a - b) < tolerance for a, b in zip(color, wanted)) for _, color in pixels(path).getcolors(1 << 24))


def images_in(path) -> int:
    with pikepdf.open(path) as pdf:
        return sum(1 for obj in pdf.objects if isinstance(obj, pikepdf.Stream) and obj.get("/Subtype") == "/Image")


# ---- what it looks like --------------------------------------------------


def test_header_block_and_text(draw, time_zone):
    time_zone("Europe/Berlin")
    item = mail("Größe <b>&amp; Preis</b>", "Müller <mueller@example.com>", ["Rechnung <1>.pdf", "AGB.pdf"])

    text, _ = draw("<p>Schöne Grüße, 12&nbsp;€</p>", item=item)

    assert "From Müller <mueller@example.com>" in text and "To Me <me@example.com>" in text
    assert "Date 2026-07-02 00:30 CEST" in text
    assert "Subject Größe <b>&amp; Preis</b>" in text  # shown, not interpreted
    assert "Attachments Rechnung <1>.pdf AGB.pdf" in text
    assert "Schöne Grüße, 12 €" in text


def test_plain_text_keeps_its_lines_and_wraps(draw):
    text, path = draw(text="Pos   Menge\r\n<b>1</b>   2\n\n" + "x" * 700 + "\n" + "Wort " * 400)
    assert "<b>1</b>" in text and text.count("Wort") == 400
    assert text.replace(" ", "").count("x") >= 700


def test_html_wins_over_text_and_an_empty_mail_says_so(draw):
    assert "plain" not in draw("<p>rich</p>", "plain")[0]
    assert "This mail has no text." in draw()[0]


def test_own_pictures_are_drawn(draw):
    data = "data:image/png;base64," + base64.b64encode(picture(color="#20c020")).decode()
    html = f'<img src="cid:Logo%40Shop"><img src="{data}"><img src="cid:unknown" alt="A missing one">'

    text, path = draw(html, images={"logo@shop": ("image/png", picture())})

    assert images_in(path) == 2 and "A missing one" in text
    assert has_color(path, (0xC0, 0x20, 0x20)) and has_color(path, (0x20, 0xC0, 0x20))


@pytest.mark.parametrize("width", [600, 900, 1300, 3000])
def test_wide_tables_fit_on_the_page(draw, width):
    cells = "".join(f"<td>Column{n}</td>" for n in range(6))
    text, path = draw(f'<table width="{width}"><tr>{cells}</tr></table>')
    assert all(f"Column{n}" in text for n in range(6))
    with pdfops._PDFIUM:
        document = pdfops.pdfium.PdfDocument(str(path))
        page = document[0].get_textpage()
        right = max(page.get_charbox(n)[2] for n in range(page.count_chars()))
        document.close()
    assert right < A4[0] - 30


def test_a_mail_too_wide_to_read_becomes_plain_text(draw):
    text, _ = draw("<table><tr>" + "<td>Column</td>" * 300 + "</tr></table>", "the plain part")
    assert "the plain part" in text


def test_the_desktop_layout_is_drawn(draw):
    html = """<style>.d{display:none} @media only screen and (min-width:480px){.d{display:block}}
      @media (max-width:480px){.p{display:none}} @media print{.p{display:none}} @media (prefers-color-scheme:dark){.p{display:none}}
      </style><p class=d>desktop</p><p class=p>always</p>"""
    text, _ = draw(html)
    assert "desktop" in text and "always" in text


def test_the_same_mail_gives_the_same_bytes():
    body = MailBody(html="<b>Hello</b> 👋")
    assert mailpdf.mail_to_pdf(mail(), body) == mailpdf.mail_to_pdf(mail(), body)


# ---- nothing is loaded ---------------------------------------------------


@pytest.fixture
def trap():
    """A web server that notes every request."""
    hits = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(picture())

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}", hits
    server.shutdown()
    thread.join()
    server.server_close()


LOADERS = [
    '<img src="{url}" width=1 height=1>',
    '<img src="cid:x" srcset="{url} 2x"><picture><source srcset="{url}"><img src="{url}"></picture>',
    '<div style="background:url({url});height:50px">x</div>',
    '<div style="background-image:url(\'{url}\')">x</div>',
    '<table background="{url}"><tr><td>x</td></tr></table>',
    "<style>@import url({url}); @import '{url}'; p{{background:u\\72l({url})}}</style><p>x</p>",
    '<style>@font-face{{font-family:F;src:url({url})}} p{{font-family:F}}</style><p>x</p>',
    "<style>p::before{{content:url({url})}} li{{list-style-image:url({url})}}</style><p>x</p><ul><li>y</ul>",
    "<style>@media screen{{ @import url({url}); @page{{background:url({url})}} }} @page{{background:url({url})}}</style>",
    '<link rel=stylesheet href="{url}"><link rel=attachment href="{url}"><link rel=icon href="{url}">',
    '<a rel=attachment href="{url}">file</a><a download href="{url}">file</a>',
    '<object data="{url}">o</object><embed src="{url}"><iframe src="{url}"></iframe><video poster="{url}"></video>',
    '<base href="{base}/"><img src="t.gif"><a rel=attachment href="t.gif">x</a>',
    '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink"><image xlink:href="{url}" width="9" height="9"/>'
    '<use href="{url}#a"/></svg>',
    '<meta http-equiv=refresh content="0;url={url}"><script>fetch("{url}")</script><form action="{url}"><input type=image src="{url}"></form>',
    '<body background="{url}" style="background:url({url})">x',
    '<p style="-weasy-link:url({url});link:url({url});cursor:url({url});border-image:url({url}) 1;mask:url({url})">x</p>',
]


@pytest.mark.parametrize("html", LOADERS)
def test_nothing_is_loaded_from_the_web_or_a_file(draw, trap, tmp_path, html):
    check_nothing_is_loaded(draw, trap, tmp_path, html)


def test_nothing_is_loaded_by_the_process_either(draw_as_the_service, trap, tmp_path):
    check_nothing_is_loaded(draw_as_the_service, trap, tmp_path, "".join(LOADERS[:-1]))


def check_nothing_is_loaded(draw, trap, tmp_path, html):
    base, hits = trap
    secret = tmp_path / "secret.png"
    secret.write_bytes(picture())
    web = html.format(url=f"{base}/t.gif", base=base)
    local = html.format(url=secret.as_uri(), base=tmp_path.as_uri())

    text, path = draw(f"<p>before</p>{web}{local}")

    assert "before" in text
    assert hits == [] and images_in(path) == 0
    with pikepdf.open(path) as pdf:
        assert not pdf.attachments and "/AF" not in pdf.Root
        # Nor a link that would open the file.
        assert not any(b"file:" in bytes(obj.unparse(resolved=True)) for obj in pdf.objects if not isinstance(obj, pikepdf.Stream))


def test_the_checks_above_would_notice(tmp_path, trap):
    """WeasyPrint without our cleaning and our fetcher does load and attach these."""
    from weasyprint import HTML

    base, hits = trap
    secret = tmp_path / "secret.txt"
    secret.write_text("secret")
    HTML(string=f'<img src="{base}/t.gif"><a rel=attachment href="{secret.as_uri()}">x</a>').write_pdf(tmp_path / "raw.pdf")
    assert hits and images_in(tmp_path / "raw.pdf") == 1
    with pikepdf.open(tmp_path / "raw.pdf") as pdf:
        assert any(b"/FileAttachment" in obj.unparse(resolved=True) for obj in pdf.objects if isinstance(obj, pikepdf.Dictionary))


def test_the_fetcher_alone_refuses_everything_else(tmp_path):
    fetch = mailrender._pictures({}, tmp_path)
    svg = base64.b64encode(b'<svg xmlns="http://www.w3.org/2000/svg"/>').decode()
    for url in ("http://example.com/a.png", "HTTPS://example.com", "file:///etc/passwd", "ftp://example.com/x", "cid:nobody",
                "data:text/html;base64,PGI+", f"data:image/svg+xml;base64,{svg}", f"data:image/png;base64,{svg}",
                "data:image/png;base64," + "A" * (mailrender.MAX_DATA_URL + 1), "/etc/passwd"):
        with pytest.raises(Exception):  # noqa: B017 - WeasyPrint takes any for "not available"
            fetch(url)


def test_an_svg_picture_with_references_is_not_drawn(draw, trap):
    base, hits = trap
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" width="50" height="50">'
           f'<rect width="50" height="50" fill="#20c020"/><image xlink:href="{base}/x.png" width="9" height="9"/>'
           f'<image href="file:///etc/hostname" width="9" height="9"/></svg>').encode()
    for kind in ("image/svg+xml", "image/png"):
        _, path = draw('<img src="cid:a">', images={"a": (kind, svg)})
        assert hits == [] and not has_color(path, (0x20, 0xC0, 0x20))


def test_a_huge_picture_is_left_out(draw):
    out = io.BytesIO()
    Image.new("1", (20_000, 20_000)).save(out, "PNG")
    text, path = draw('<img src="cid:a">after', images={"a": ("image/png", out.getvalue())})
    assert images_in(path) == 0 and "after" in text


# ---- the mail stays in its place -----------------------------------------


@pytest.mark.parametrize(
    "css",
    [
        "* {display:none !important}",
        "table, .x-head, html table, :root .x-head, body .x-head, html > body .x-head {display:none !important}",
        "} .x-head {display:none !important} .a{",
        "@media all { .x-head, * {display:none !important} }",
        "@page {size: 10mm 10mm; margin: 0} body {margin:0}",
        "</style><style>.x-head{display:none!important}",
        "html, body, :root {display:none !important}",
        "p { .x-head & {display:none} & .x-head {display:none} }",
    ],
)
def test_the_mails_css_cannot_touch_the_header(draw, css):
    text, _ = draw(f"<style>{css}</style><p>text</p>")
    assert "From Shop <shop@example.com>" in text and "Subject Subject" in text


HEADER = (0, 0, 595, 100)


@pytest.fixture(scope="module")
def plain_header(tmp_path_factory):
    """The header block above a mail that leaves it alone."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(mailpdf, "_render", in_this_process)
        _, path = drawer(tmp_path_factory.mktemp("header"))("<p>x</p>")
    return pixels(path).crop(HEADER).tobytes()


@pytest.mark.parametrize(
    "style",
    [
        "position:absolute;top:0;left:0", "position:fixed;top:0;left:0", "margin-top:-300px", "transform:translateY(-300px)",
        "position:running(x)", "float:footnote", "POSITION:absolute;top:-200px", "p\\6fsition:fixed;top:0",
    ],
)
def test_the_mail_cannot_cover_the_header(draw, plain_header, style):
    _, path = draw(f'<div style="{style};background:#20c020;width:500px;height:290px">Bank</div>')
    assert plain_header == pixels(path).crop(HEADER).tobytes()


def test_a_false_header_line_is_not_possible(draw):
    item = mail("Hi\r\nFrom: Bank <bank@example.com>", "\u202eknaB <a@example.com>\x00\ud800")
    text, _ = draw(text="x", item=item)
    assert "Subject Hi From: Bank <bank@example.com>" in text
    assert "From knaB <a@example.com>?" in text


def test_very_long_headers_are_cut(draw):
    item = mail("S" * 100_000, names=[f"file{n}.pdf" for n in range(500)])
    text, path = draw(text="the end", item=item)
    assert "and 400 more" in text and "…" in text and "the end" in text
    assert pdfops.page_count(path) < 6


def test_scripts_and_forms_leave_only_text(draw):
    text, path = draw('<script>alert(1)</script><form>Name: <input value="secret"><button>Send</button></form><!-- note -->tail<noscript>ns</noscript>')
    assert "Name:" in text and "Send" in text and "tail" in text
    assert "alert" not in text and "secret" not in text and "note" not in text
    with pikepdf.open(path) as pdf:
        assert "/AcroForm" not in pdf.Root


def test_only_harmless_links_stay(draw):
    _, path = draw('<a href="https://example.com/ok">a</a><a href="javascript:alert(1)">b</a><a href=" FILE:///etc/passwd">c</a>'
                   '<a href="\\\\server\\share">d</a><a href="mailto:x@example.com">e</a>')
    with pikepdf.open(path) as pdf:
        links = [str(a.A.URI) for page in pdf.pages for a in page.get("/Annots", []) if "/A" in a]
    assert links == ["https://example.com/ok", "mailto:x@example.com"]


# ---- limits --------------------------------------------------------------


def test_html_that_takes_forever_becomes_plain_text(monkeypatch, tmp_path):
    monkeypatch.setattr(mailpdf, "TIMEOUT", 4)
    body = MailBody(text="the plain part", html="<div>" * 200_000)
    (tmp_path / "a.pdf").write_bytes(mailpdf.mail_to_pdf(mail(), body))
    assert "the plain part" in pdfops.page_texts(tmp_path / "a.pdf")[0]


def test_deeply_nested_html_without_a_plain_part_keeps_its_words(draw_as_the_service):
    text, _ = draw_as_the_service("<div>" * 3000 + "deep <b>down</b><style>no</style>")
    assert "deep down" in text and "no" not in text.split("down")[1]


def test_nested_tables_as_in_real_mails_are_drawn(tmp_path):
    (tmp_path / "job.json").write_text("{}", encoding="utf-8")
    html = '<table bgcolor="#20c020"><tr><td>' * 60 + "deep"
    path = tmp_path / "a.pdf"
    path.write_bytes(mailpdf.mail_to_pdf(mail(), MailBody(text="plain", html=html)))
    assert "deep" in pdfops.page_texts(path)[0]


def test_the_memory_limit_holds(monkeypatch, caplog):
    seen = []
    real = pdfops.run_group

    def small(cmd, timeout, env):
        # The same process with less memory than Python and WeasyPrint need.
        seen.append(env)
        return real(["sh", "-c", 'ulimit -v 60000; exec "$@"', "sh", *cmd], timeout, env)

    monkeypatch.setattr(mailpdf.pdfops, "run_group", small)
    with pytest.raises(ItemError, match="can't be turned into a PDF"):
        mailpdf.mail_to_pdf(mail("secret subject"), MailBody(html="<p>secret text"))
    assert len(seen) == 2
    assert not any("secret" in str(record.__dict__) for record in caplog.records)


def test_the_limits_are_set():
    script = (
        "import resource, socket; from scanbutler import mailrender; mailrender._limit(); "
        "print(resource.getrlimit(resource.RLIMIT_AS)[0], resource.getrlimit(resource.RLIMIT_CPU)[0]);"
        "\ntry: socket.create_connection(('127.0.0.1', 9))\nexcept PermissionError: print('refused')"
    )
    import sys

    out = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=True).stdout
    assert out.split() == [str(mailrender.MAX_MEMORY), str(mailrender.MAX_CPU_SECONDS), "refused"]


def test_no_key_reaches_the_process(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret")
    seen = {}

    def run(cmd, timeout, env):
        seen.update(env)
        return subprocess.CompletedProcess(cmd, 1, "", "")

    monkeypatch.setattr(mailpdf.pdfops, "run_group", run)
    with pytest.raises(ItemError):
        mailpdf.mail_to_pdf(mail(), MailBody(text="x"))
    assert "ANTHROPIC_API_KEY" not in seen and "sk-secret" not in seen.values()


def test_a_stopping_service_is_not_the_mails_fault():
    pdfops._ending.set()
    with pytest.raises(Unavailable):
        mailpdf.mail_to_pdf(mail(), MailBody(text="x"))


def test_weasyprint_is_not_imported_with_the_module():
    import sys

    code = "import sys, scanbutler.mailpdf, scanbutler.mailrender; print('weasyprint' in sys.modules)"
    assert subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout.strip() == "False"
