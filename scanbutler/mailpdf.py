"""A mail's text as a PDF: who wrote what to whom and when, then the mail itself.

The HTML comes from anybody. It is cleaned and drawn by WeasyPrint in a
process of its own (mailrender.py) with limits on time and memory, without
the API keys in its environment and without network or files to read.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import tempfile
import unicodedata
from datetime import datetime
from pathlib import Path

from . import pdfops
from .ingress.model import Item, ItemError, MailBody, Unavailable

log = logging.getLogger(__name__)

# Seconds for the mail as it is, then for its bare text if that failed.
TIMEOUT = 60
MAX_ATTACHMENTS_LISTED = 100
# Characters of one header line; a circular can have thousands of recipients.
MAX_HEADER = 3000
# What the process gets of this one's environment: nothing with a key in it.
_ENVIRONMENT = ("PATH", "HOME", "TZ", "LANG", "LC_ALL", "FONTCONFIG_FILE", "FONTCONFIG_PATH", "XDG_CACHE_HOME", "LD_LIBRARY_PATH")


def mail_to_pdf(item: Item, body: MailBody) -> bytes:
    """The mail as a PDF with real text. An HTML mail that can't be drawn becomes its plain text; ItemError if not even that works."""
    with tempfile.TemporaryDirectory(prefix="scanbutler-mail-") as name:
        folder = Path(name)
        _write_job(folder, item, body)
        attempts = ("html", "text") if body.html.strip() else ("text",)
        for mode in attempts:
            error = _render(folder, mode)
            if error is None:
                return (folder / "mail.pdf").read_bytes()
            # The kind of error only: its text may quote the mail.
            log.warning("mail not drawn", extra={"mode": mode, "error": error})
    raise ItemError("the mail's text can't be turned into a PDF")


def _render(folder: Path, mode: str) -> str | None:
    """Run mailrender.py on the job in `folder`; what went wrong, or None."""
    out = folder / "mail.pdf"
    out.unlink(missing_ok=True)
    env = {name: os.environ[name] for name in _ENVIRONMENT if name in os.environ}
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent)
    # The same mail always gives the same bytes, so a copy of it is noticed:
    # font files otherwise hold the time they were made.
    env |= {"SOURCE_DATE_EPOCH": "0", "PYTHONHASHSEED": "0"}
    # -P: no modules from the current directory.
    cmd = [sys.executable, "-P", "-m", "scanbutler.mailrender", str(folder), mode]
    try:
        result = pdfops.run_group(cmd, TIMEOUT, env)
    except subprocess.TimeoutExpired:
        return f"not finished after {TIMEOUT} s"
    except RuntimeError as exc:  # the service is stopping: not the mail's fault
        raise Unavailable(str(exc)) from None
    if result.returncode != 0:
        words = result.stdout.split()
        return words[-1][:100] if words else f"exit code {result.returncode}"
    if not out.is_file() or not out.read_bytes()[:5] == b"%PDF-":
        return "no PDF written"
    return None


def _write_job(folder: Path, item: Item, body: MailBody) -> None:
    names = [_line(attachment.name) or "unnamed" for attachment in item.attachments[:MAX_ATTACHMENTS_LISTED]]
    if len(item.attachments) > len(names):
        names.append(f"and {len(item.attachments) - len(names)} more")
    headers = [
        ("From", [_line(item.sender)]),
        ("To", [_line(item.recipients)]),
        ("Date", [local_time(item.date)]),
        ("Subject", [_line(item.subject)]),
        ("Attachments" if len(names) != 1 else "Attachment", names),
    ]
    images = {}
    for number, (cid, (_, data)) in enumerate(body.images.items()):
        (folder / f"image{number}").write_bytes(data)
        images[_text(cid)] = f"image{number}"
    job = {
        "title": _line(item.subject),
        "headers": [(label, values) for label, values in headers if any(values)],
        "text": _text(body.text),
        "html": _text(body.html),
        "images": images,
    }
    (folder / "job.json").write_text(json.dumps(job), encoding="utf-8")


def local_time(moment: datetime) -> str:
    """In the container's time zone (TZ), with its name."""
    return moment.astimezone().strftime("%Y-%m-%d %H:%M %Z")


def _text(text: str) -> str:
    """Without control characters; what isn't Unicode becomes "?"."""
    text = text.replace("\r\n", "\n").replace("\r", "\n").encode("utf-8", "replace").decode("utf-8")
    return "".join(ch for ch in text if ch in "\n\t" or unicodedata.category(ch) != "Cc")


def _line(text: str) -> str:
    """One header line. Characters that turn the reading direction around could show a false sender."""
    text = " ".join(_text(text[: 2 * MAX_HEADER]).split())
    # U+200D stays: it joins the parts of an emoji.
    text = "".join(ch for ch in text if ch == "\u200d" or unicodedata.category(ch) != "Cf")
    return text if len(text) <= MAX_HEADER else text[:MAX_HEADER].rstrip() + " …"
