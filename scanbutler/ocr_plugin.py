"""ocrmypdf plugin: Tesseract's text layer, corrected where Tesseract misread.

With Mistral, Mistral OCR's blocks are merged in (hybrid.merge); with Claude
or OpenAI, the model corrects Tesseract's numbered lines (hybrid.correct).

Loaded with `ocrmypdf --plugin scanbutler.ocr_plugin` (see pdfops.make_searchable)
and only then; the folder inputs keep plain Tesseract. ocrmypdf runs it in its
own process, so it is configured through the environment:

- SCANBUTLER_HYBRID_PROVIDER: mistral (default), claude or openai.
- SCANBUTLER_HYBRID_DIR: folder for the provider's answer per page image, named by
  the image's hash. A retry in another ocrmypdf mode sends a different (e.g.
  not deskewed) image and asks again; the same image is never paid twice.
- SCANBUTLER_RATE_FILE: request slots shared with the main process,
  so all of them together keep to the provider's `*_MAX_RPS`.
- SCANBUTLER_USAGE_FILE: the tokens and pages used, counted together with
  the main process (usage.py).
- MISTRAL_API_KEY, MISTRAL_API_BASE, MISTRAL_OCR_MODEL, MISTRAL_TIMEOUT,
  MISTRAL_MAX_RPS; or ANTHROPIC_API_KEY, ANTHROPIC_API_BASE,
  ANTHROPIC_OCR_MODEL, ANTHROPIC_EFFORT, ANTHROPIC_INFERENCE_GEO,
  ANTHROPIC_TIMEOUT, ANTHROPIC_MAX_RPS; or OPENAI_API_KEY, OPENAI_API_BASE,
  OPENAI_OCR_MODEL, OPENAI_REASONING_EFFORT, OPENAI_TIMEOUT, OPENAI_MAX_RPS.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import os
import tempfile
import threading
from pathlib import Path
from typing import TYPE_CHECKING

from ocrmypdf import hookimpl
from ocrmypdf.builtin_plugins.tesseract_ocr import TesseractOcrEngine
from ocrmypdf.hocrtransform.hocr_parser import HocrParser
from PIL import Image

from . import hybrid, images, usage
from .config import OPENAI_DEFAULT_BASE, OPENAI_DEFAULT_MODEL
from .fileio import write_json
from .provider import NAMES

if TYPE_CHECKING:
    from .claude import ClaudeClient
    from .mistral import MistralClient
    from .openai import OpenAIClient

log = logging.getLogger(__name__)

HYBRID_DIR = "SCANBUTLER_HYBRID_DIR"
HYBRID_PROVIDER = "SCANBUTLER_HYBRID_PROVIDER"
# Sent smaller to the line-correcting models: Claude scales larger images
# down anyway and refuses images over 5 MB; OpenAI scales to 2048 pixels.
LINE_MAX_SIDE = {"claude": 2400, "openai": 2048}
# The providers that correct Tesseract's numbered lines (the rest: Mistral's blocks).
LINE_PROVIDERS = ("claude", "openai")


HYBRID_RATE = "SCANBUTLER_RATE_FILE"
USAGE_FILE = "SCANBUTLER_USAGE_FILE"

_CLIENT = None
_CLIENT_LOCK = threading.Lock()


def client_from_env(environ) -> "MistralClient | ClaudeClient | OpenAIClient":
    """The plugin's client from the environment api.process hands to ocrmypdf.

    The values are the validated ones from Settings (trimmed, empty means
    default), taken as they are; see api.process.
    """
    rate = environ.get(HYBRID_RATE, "").strip()
    if environ.get(HYBRID_PROVIDER, "") == "claude":
        from .claude import ClaudeClient

        return ClaudeClient(
            environ.get("ANTHROPIC_API_KEY", ""),
            environ.get("ANTHROPIC_API_BASE", "https://api.anthropic.com/v1"),
            environ.get("ANTHROPIC_OCR_MODEL", "claude-haiku-5-5"),
            "",
            float(environ.get("ANTHROPIC_TIMEOUT", "300")),
            max_rps=float(environ.get("ANTHROPIC_MAX_RPS") or "1"),
            effort=environ.get("ANTHROPIC_EFFORT", "low"),
            inference_geo=environ.get("ANTHROPIC_INFERENCE_GEO", "global"),
            rate_file=Path(rate) if rate else None,
        )
    if environ.get(HYBRID_PROVIDER, "") == "openai":
        from .openai import OpenAIClient

        return OpenAIClient(
            environ.get("OPENAI_API_KEY", ""),
            environ.get("OPENAI_API_BASE", OPENAI_DEFAULT_BASE),
            environ.get("OPENAI_OCR_MODEL", OPENAI_DEFAULT_MODEL),
            "",
            float(environ.get("OPENAI_TIMEOUT", "300")),
            max_rps=float(environ.get("OPENAI_MAX_RPS") or "1"),
            reasoning_effort=environ.get("OPENAI_REASONING_EFFORT", ""),
            rate_file=Path(rate) if rate else None,
        )
    from .mistral import MistralClient

    return MistralClient(
        environ.get("MISTRAL_API_KEY", ""),
        environ.get("MISTRAL_API_BASE", "https://api.mistral.ai/v1"),
        environ.get("MISTRAL_OCR_MODEL", "mistral-ocr-latest"),
        "",
        float(environ.get("MISTRAL_TIMEOUT", "300")),
        max_rps=float(environ.get("MISTRAL_MAX_RPS") or "1"),
        rate_file=Path(rate) if rate else None,
    )


def _client():
    """This process's client: one connection, the provider's `*_MAX_RPS` kept."""
    global _CLIENT

    with _CLIENT_LOCK:
        if _CLIENT is None:
            counts = os.environ.get(USAGE_FILE, "").strip()
            if counts:
                usage.configure(Path(counts))
            _CLIENT = client_from_env(os.environ)
        return _CLIENT


def _ocr(body: dict) -> dict:
    """POST /ocr with this process's Mistral client."""
    client = _client()
    return client._post("/ocr", {"model": client.ocr_model, **body})


def image_body(image: Image.Image) -> dict:
    """An /ocr request for one page image, sent as JPEG (a fraction of the PNG)."""
    return {
        "document": {
            "type": "image_url",
            "image_url": "data:image/jpeg;base64," + base64.b64encode(images.to_jpeg(image)).decode("ascii"),
        },
        "include_blocks": True,
        "include_image_base64": False,
    }


def mistral_page(image_file: Path, folder: Path, ocr=None) -> tuple[dict, str]:
    """Mistral's reading of one page image and the image's hash; asked once per image."""
    digest = hashlib.sha256(image_file.read_bytes()).hexdigest()
    cached = folder / f"{digest}.json"
    if cached.exists():
        return json.loads(cached.read_text(encoding="utf-8")), digest
    with Image.open(image_file) as image:
        body = image_body(image)
    result = (ocr or _ocr)(body)
    pages = result.get("pages") or [{}]
    page = pages[0]
    write_json(cached, page, ensure_ascii=False)
    return page, digest


def line_page(image_file: Path, folder: Path, numbered: list[str], ask=None, provider: str = "claude") -> tuple[dict, str]:
    """Claude's (or OpenAI's) corrections of Tesseract's lines on one page image; asked once per image.

    The image decides the lines Tesseract finds, so its hash keys the cache,
    with the provider as prefix: another provider's reading of the same image
    is no answer here.
    Stored with a `markdown` text (the corrected lines) for the API's result.json.
    """
    data = image_file.read_bytes()
    digest = f"{provider}-" + hashlib.sha256(data).hexdigest()
    cached = folder / f"{digest}.json"
    if cached.exists():
        return json.loads(cached.read_text(encoding="utf-8")), digest
    with Image.open(io.BytesIO(data)) as image:
        jpeg = images.to_jpeg(image, LINE_MAX_SIDE[provider])
    answer = (ask or (lambda data, lines: _client().correct_lines(data, lines)))(jpeg, numbered)
    fixed, missing = corrections(answer, len(numbered))
    text = []
    for number in range(len(numbered) + 1):
        if number:
            original = numbered[number - 1].split(": ", 1)[-1]
            text.append(fixed.get(number, original))
        text.extend(missing.get(number, []))
    reading = {**answer, "markdown": "\n".join(line for line in text if line.strip())}
    write_json(cached, reading, ensure_ascii=False)
    return reading, digest


def corrections(answer: dict, lines: int) -> tuple[dict[int, str], dict[int, list[str]]]:
    """Claude's answer as {line: text} and {after line: [texts]}; malformed entries are skipped.

    A missed line "after" a number beyond the page's `lines` follows the last line.
    """
    fixed = {
        item["line"]: str(item.get("text") or "")
        for item in answer.get("lines") or []
        if isinstance(item, dict) and isinstance(item.get("line"), int)
    }
    missing: dict[int, list[str]] = {}
    for item in answer.get("missing") or []:
        if isinstance(item, dict) and isinstance(item.get("after"), int) and str(item.get("text") or "").strip():
            missing.setdefault(min(max(0, item["after"]), lines), []).append(str(item["text"]))
    return fixed, missing


class HybridOcrEngine(TesseractOcrEngine):
    """Tesseract, corrected line by line with Mistral OCR, Claude or OpenAI."""

    def __str__(self) -> str:
        provider = NAMES[os.environ.get(HYBRID_PROVIDER) or "mistral"]
        return f"Tesseract OCR {TesseractOcrEngine.version()} + {provider}"

    @staticmethod
    def supports_generate_ocr() -> bool:
        return True

    def generate_ocr(self, input_file: Path, options, page_number: int = 0):
        with tempfile.TemporaryDirectory() as tmp:
            hocr, text = Path(tmp) / "page.hocr", Path(tmp) / "page.txt"
            TesseractOcrEngine.generate_hocr(input_file, hocr, text, options)
            page = HocrParser(hocr).parse()
        folder = Path(os.environ[HYBRID_DIR])
        record_path = folder / f"page-{page_number + 1:04d}.json"
        provider = os.environ.get(HYBRID_PROVIDER) or "mistral"
        try:
            if provider in LINE_PROVIDERS:
                numbered = hybrid.numbered_lines(page)
                reading, digest = line_page(Path(input_file), folder, numbered, provider=provider)
                merged, stats = hybrid.correct(page, *corrections(reading, len(numbered)))
            else:
                reading, digest = mistral_page(Path(input_file), folder)
                with Image.open(input_file) as image:
                    width, height = image.size
                blocks = hybrid.blocks_from_page(reading, width, height)
                merged, stats = hybrid.merge(page, blocks)
        except Exception as exc:  # noqa: BLE001 - reported per page, see below
            # Raising here would fail ocrmypdf, and its next mode would send
            # the page again (a differently prepared image, so no cache hit):
            # paid again, to fail again. This covers the request and a
            # malformed answer alike. The page keeps Tesseract's reading; the
            # record tells the caller that the provider failed.
            write_json(record_path, {"page": page_number + 1, "error": f"{type(exc).__name__}: {exc}"[:500]})
            log.warning(f"page {provider} ocr failed", extra={"page": page_number + 1, "error": str(exc)[:300]})
            return page, hybrid.text_of(page)
        record = {
            "page": page_number + 1,
            "image": digest,
            "blocks": stats.blocks,
            "lines_kept": stats.lines_kept,
            "lines_replaced": stats.lines_replaced,
            "lines_added": stats.lines_added,
            "noise_dropped": stats.noise_dropped,
        }
        write_json(record_path, record)
        log.info(
            "page merged",
            extra={
                "page": page_number + 1,
                "provider": provider,
                "lines_from_mistral": stats.lines_replaced,
                "lines_kept": stats.lines_kept,
            },
        )
        return merged, hybrid.text_of(merged)


@hookimpl(tryfirst=True)
def get_ocr_engine(options):
    if options is not None and getattr(options, "ocr_engine", "auto") not in ("auto", "tesseract"):
        return None
    return HybridOcrEngine()
