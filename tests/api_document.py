"""Smoke test of POST /api/v1/documents from inside the container: send a page
to the scanner input and, if it is taken, print the text of what comes out.

Usage: api_document.py TOKEN EXPECTED_STATUS
"""

import io
import sys
import time
from pathlib import Path

import httpx
import pypdfium2
from PIL import Image, ImageDraw, ImageFont

token, expected = sys.argv[1], int(sys.argv[2])

image = Image.new("L", (1240, 1754), 255)
ImageDraw.Draw(image).text((150, 300), "Rezept Zimtschnecken", font=ImageFont.load_default(size=70), fill=0)
buffer = io.BytesIO()
image.save(buffer, "PNG", dpi=(150, 150))

answer = httpx.post(
    "http://127.0.0.1:8080/api/v1/documents",
    params={"target": "scanner", "filename": "../../Letter.png"},
    headers={"Authorization": f"Bearer {token}"},
    content=buffer.getvalue(),
    timeout=60,
)
assert answer.status_code == expected, (answer.status_code, answer.text)
if expected != 202:
    sys.exit(0)

result = Path("/data/scanner/output/Letter.pdf")
for _ in range(120):
    if result.is_file():
        break
    time.sleep(1)
print(pypdfium2.PdfDocument(result)[0].get_textpage().get_text_range())
