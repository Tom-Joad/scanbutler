"""Smoke test of the image: draw a mail as a PDF with the system's libraries and
fonts, and load the library for Exchange servers. Prints "mail ok"."""

import io
from datetime import datetime, timezone

import pikepdf
import pypdfium2
from weasyprint.text import ffi

from scanbutler import mailpdf
from scanbutler.ingress import ews_client  # noqa: F401 - loading it is the test
from scanbutler.ingress.model import Item, MailBody, Ref

item = Item(Ref("1"), datetime(2026, 7, 1, tzinfo=timezone.utc), (), sender="Shop <shop@example.com>", recipients="me@example.com", subject="Größe")
body = MailBody(text="plain", html="<p>Schöne <b>Grüße</b> \u2713 \U0001f44b</p>")
data = mailpdf.mail_to_pdf(item, body)

text = pypdfium2.PdfDocument(data)[0].get_textpage().get_text_range()
assert "Schöne Grüße" in text and "Subject" in text, text  # "plain" would mean that the HTML could not be drawn
with pikepdf.open(io.BytesIO(data)) as pdf:
    fonts = " ".join(sorted({str(obj.BaseFont) for obj in pdf.objects if isinstance(obj, pikepdf.Dictionary) and "/BaseFont" in obj}))
for name in ("Liberation-Sans", "DejaVu", "Emoji"):
    assert name.replace("-", "") in fonts.replace("-", ""), fonts
assert ffi.harfbuzz_subset, "without HarfBuzz's subset library each mail takes a second longer"
print("mail ok")
