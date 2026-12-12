"""Thin REST client for OpenAI and every server that speaks its Chat Completions protocol.

Plain HTTP like the other clients, against POST {base}/chat/completions with
a Bearer key: OpenAI itself, and with another OPENAI_API_BASE LM Studio,
OpenRouter, Gemini's OpenAI compatibility, Ollama's /v1, vLLM, LiteLLM and
the like. A local server may need no key; the header is then left out.

Chat models take images, not PDFs, so each page of the scan is rendered and
sent as a JPEG, one page per request: many local vision models read only one
image at a time. The answer is JSON with the fields Mistral OCR returns
(header, markdown, footer), so the rest of the pipeline reads it alike.

Always direct requests: no batch API (supports_batch).

Compatible servers differ in the answer formats they accept. Requests start
with a JSON schema (`json_schema`); a server that refuses it gets
`json_object` with the schema in the prompt, and one that refuses that too
plain text with the schema in the prompt. The step down is remembered per
schema for the client's lifetime.
"""

from __future__ import annotations

import base64
import json
import logging
import re
from pathlib import Path
from typing import Any

import httpx

from . import pdfops, usage
from .claude import LINES_PROMPT, LINES_SCHEMA
from .provider import ApiClient, ApiError

log = logging.getLogger(__name__)

# Pages are rendered at this resolution and sent at most this large: OpenAI
# scales images down to 2048 pixels on the long side anyway.
PAGE_DPI = 200
MAX_SIDE = 2048

OCR_PROMPT = """\
You transcribe one scanned document page exactly, for a searchable archive. Return:
- header: text in the top margin that runs above the body, such as a running header, a repeated letterhead line
  or a page number; empty if there is none
- markdown: all other text of the page as Markdown: headings, paragraphs, lists, tables as Markdown tables
- footer: text in the bottom margin below the body, such as "page 2 of 3", footnotes of the letterhead,
  bank or company details; empty if there is none
- has_images: true if the page shows photos, drawings, X-ray images, charts or logos
Transcribe word for word in the document's language. Keep every number, date, amount and identifier exactly
as printed. Do not summarize, translate, correct or add anything. Mark unreadable text as [?].
An empty page gets empty strings. Handwriting is transcribed like print.
"""

PAGE_SCHEMA = {
    "type": "object",
    "properties": {
        "header": {"type": "string"},
        "markdown": {"type": "string"},
        "footer": {"type": "string"},
        "has_images": {"type": "boolean"},
    },
    "required": ["header", "markdown", "footer", "has_images"],
    "additionalProperties": False,
}

# Answer formats, most exact first; see the module docstring.
FORMATS = ("json_schema", "json_object", "text")
# A 400 or 422 naming one of these refused the answer format, not the request.
_FORMAT_WORDS = ("response_format", "json_schema", "json_object", "structured", "schema", "strict")

# A 429 is a spent quota when its code says so (OpenAI). One with another code
# (`rate_limit_exceeded`, Gemini's `RESOURCE_EXHAUSTED`) is the rate limit; only
# one without a code is read by its message. Plain rate-limit messages can
# name billing too ("add a payment method at .../billing"), so the code comes first.
_QUOTA_CODE = "insufficient_quota"
_QUOTA_WORDS = ("insufficient quota", "exceeded your current quota", "credit", "balance")
# Gemini's compatibility answers a wrong key with a 400 naming it.
_KEY_WORDS = ("api key not valid", "api_key_invalid", "invalid api key")

_FENCE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL)
# Reasoning models served locally may think aloud before the answer.
_THINK = re.compile(r"<think>.*?</think>", re.DOTALL)


class Unusable(ApiError):
    """The server answered, but not with usable content (a refusal, a cut-off or malformed answer)."""


def error_of(response: httpx.Response) -> dict[str, Any]:
    """The `error` object of an error answer; empty when there is none.

    OpenAI sends {"error": {...}}, Gemini's compatibility layer the same in a list.
    """
    try:
        body = response.json()
    except ValueError:
        return {}
    if isinstance(body, list) and body:
        body = body[0]
    error = body.get("error") if isinstance(body, dict) else None
    return error if isinstance(error, dict) else {}


def is_key_rejected(response: httpx.Response) -> bool:
    """A 400 that says the key is wrong (Gemini's compatibility layer)."""
    error = error_of(response)
    words = " ".join(str(error.get(key, "")) for key in ("code", "status", "message")).lower()
    return response.status_code == 400 and any(word in words for word in _KEY_WORDS)


def is_limit_response(response: httpx.Response) -> bool:
    """401/403: a rejected key; 402 (OpenRouter): no credit left; a 429 for a spent quota.

    Any other 429 is the rate limit, retried with the server's Retry-After;
    a 400 is the request's own fault unless it names the key (Gemini).
    """
    if response.status_code in (401, 402, 403):
        return True
    if response.status_code == 400:
        return is_key_rejected(response)
    if response.status_code != 429:
        return False
    error = error_of(response)
    message = str(error.get("message", "")).lower()
    codes = [str(error[key]) for key in ("code", "type") if isinstance(error.get(key), str) and error[key]]
    if codes:
        return _QUOTA_CODE in codes
    return "rate limit" not in message and any(word in message for word in _QUOTA_WORDS)


def _answer_text(result: dict[str, Any], what: str) -> str:
    """The text of the first choice; Unusable for a refusal or a cut-off answer."""
    try:
        choice = result["choices"][0]
        message = choice["message"]
        refusal = message.get("refusal")
    except (KeyError, IndexError, TypeError, AttributeError) as exc:
        raise Unusable(f"{what}: answer has no message", "openai") from exc
    if refusal:
        raise Unusable(f"{what}: refusal", "openai")
    # After max tokens the JSON is cut off; never parsed as if it were whole.
    if choice.get("finish_reason") == "length":
        raise Unusable(f"{what}: finish_reason length", "openai")
    content = message.get("content")
    if isinstance(content, list):
        content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
    return content if isinstance(content, str) else ""


def parse_json(text: str, schema: dict[str, Any], what: str) -> dict[str, Any]:
    """The JSON object in an answer, also inside a code fence or after a preamble.

    Without a schema-constrained answer the model may wrap or introduce the
    object; its required fields must be there.
    """
    text = _THINK.sub("", text).strip()
    if fenced := _FENCE.match(text):
        text = fenced.group(1)
    answer = None
    try:
        answer = json.loads(text)
    except json.JSONDecodeError:
        # The first object that parses, wherever it starts.
        decoder = json.JSONDecoder()
        for match in re.finditer(r"\{", text):
            try:
                answer = decoder.raw_decode(text, match.start())[0]
                break
            except json.JSONDecodeError:
                continue
    if not isinstance(answer, dict):
        raise Unusable(f"{what}: answer is not a JSON object", "openai")
    missing = [key for key in schema.get("required", []) if key not in answer]
    if missing:
        raise Unusable(f"{what}: answer lacks {', '.join(missing)}", "openai")
    return answer


def _image(jpeg: bytes) -> dict[str, Any]:
    return {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii")}}


def _refuses_format(exc: ApiError) -> bool:
    return type(exc) is ApiError and exc.status in (400, 422) and any(word in str(exc).lower() for word in _FORMAT_WORDS)


class OpenAIClient(ApiClient):
    provider = "openai"
    # One page per request (see the module docstring); OCR_CONCURRENCY runs pages in parallel.
    max_chunk_pages = 1
    supports_batch = False

    def __init__(
        self,
        api_key: str,
        api_base: str,
        ocr_model: str,
        llm_model: str,
        timeout: float = 300.0,
        max_attempts: int = 10,
        max_rps: float = 0.0,
        reasoning_effort: str = "",
        rate_file: Path | None = None,
    ) -> None:
        # A local server without a key gets no Authorization header at all.
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        super().__init__(api_base, headers, timeout, max_attempts, max_rps, rate_file)
        self.ocr_model = ocr_model
        self.llm_model = llm_model
        self.reasoning_effort = reasoning_effort
        # Index into FORMATS per schema name; only ever goes down the list. Per
        # name: a server may refuse one schema (a union type, say) and take others.
        self._formats: dict[str, int] = {}

    def is_limit_response(self, response: httpx.Response) -> bool:
        return is_limit_response(response)

    @staticmethod
    def usage_of(result: dict[str, Any]) -> dict[str, int]:
        return usage.from_openai(result.get("usage"))

    def _body(self, model: str, system: str, content: Any, schema: dict, name: str, form: str) -> dict[str, Any]:
        if form != "json_schema":
            system += "\n\nAnswer with one JSON object only, no other text, matching this JSON schema:\n" + json.dumps(schema)
        body: dict[str, Any] = {
            "model": model,
            # No temperature: OpenAI's reasoning models reject it.
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": content}],
        }
        if form == "json_schema":
            body["response_format"] = {"type": "json_schema", "json_schema": {"name": name, "schema": schema, "strict": True}}
        elif form == "json_object":
            body["response_format"] = {"type": "json_object"}
        if self.reasoning_effort:
            body["reasoning_effort"] = self.reasoning_effort
        return body

    def complete_json(self, model: str, system: str, content: Any, schema: dict, name: str) -> dict[str, Any]:
        """One JSON answer, in the most exact format the server accepts."""
        while True:
            index = self._formats.get(name, 0)
            form = FORMATS[index]
            try:
                result = self._post("/chat/completions", self._body(model, system, content, schema, name, form))
            except ApiError as exc:
                if index + 1 >= len(FORMATS) or not _refuses_format(exc):
                    raise
                # max(): a thread that saw an older step never moves it back up.
                self._formats[name] = max(self._formats.get(name, 0), index + 1)
                log.warning(
                    "answer format refused, using a simpler one",
                    extra={"provider": self.provider, "schema": name, "refused": form, "next": FORMATS[index + 1]},
                )
                continue
            return parse_json(_answer_text(result, name), schema, name)

    # --- Page text -------------------------------------------------------------

    def ocr_page(self, jpeg: bytes) -> dict[str, Any]:
        """One page image read; a page the model gave no usable text for is marked unread."""
        content = [
            _image(jpeg),
            {"type": "text", "text": "Transcribe this page."},
        ]
        try:
            answer = self.complete_json(self.ocr_model, OCR_PROMPT, content, PAGE_SCHEMA, "page_text")
        except Unusable as exc:
            # Tesseract's text takes its place (pipeline.read_text).
            log.warning("openai page text unusable", extra={"error": str(exc)})
            return {"markdown": "", "unread": True}
        return {
            "header": str(answer.get("header") or ""),
            "markdown": str(answer.get("markdown") or ""),
            "footer": str(answer.get("footer") or ""),
            "images": ["image"] if answer.get("has_images") is True else [],
        }

    def ocr_pdf(self, pdf_bytes: bytes) -> list[dict[str, Any]]:
        """Read every page of one PDF chunk, page by page (full price; there is no batch)."""
        return [self.ocr_page(jpeg) for jpeg in pdfops.page_jpegs(pdf_bytes, PAGE_DPI, MAX_SIDE)]

    # --- Line correction (HTTP API) ---------------------------------------------

    def correct_lines(self, jpeg: bytes, numbered: list[str]) -> dict[str, Any]:
        """The model's reading of Tesseract's numbered lines on one page image (see hybrid.correct)."""
        content = [
            _image(jpeg),
            {"type": "text", "text": "Tesseract's lines:\n" + ("\n".join(numbered) or "(none)")},
        ]
        return self.complete_json(self.ocr_model, LINES_PROMPT, content, LINES_SCHEMA, "line_correction")

    # --- Chat ------------------------------------------------------------------

    def chat_json(self, system: str, user: str, schema: dict[str, Any], name: str) -> dict[str, Any]:
        """One JSON answer. One re-ask after a cut-off or malformed answer, none after a refusal."""
        for attempt in (1, 2):
            try:
                return self.complete_json(self.llm_model, system, user, schema, name)
            except Unusable as exc:
                if attempt == 2 or "refusal" in str(exc):
                    raise
                log.warning("chat answer not usable, asking again", extra={"schema": name, "error": str(exc)})
        raise AssertionError("unreachable")
