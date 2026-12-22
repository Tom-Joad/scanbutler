"""Thin REST client for the Claude API (Anthropic): page text, JSON chat, batches.

Plain HTTP like the Mistral client, against /v1/messages and
/v1/messages/batches. Claude has no OCR endpoint: a chunk of the scan goes
in as a PDF document, and a JSON schema makes the answer one entry per page
with the same fields Mistral OCR returns (header, markdown, footer), so the
rest of the pipeline reads both alike.
"""

from __future__ import annotations

import base64
import io
import json
import logging
import time
from pathlib import Path
from typing import Any, Callable

import httpx
from . import pdfops, usage
from .provider import ApiClient, ApiError

log = logging.getLogger(__name__)

ANTHROPIC_VERSION = "2023-06-01"

# Measured on 24 scanned pages: chunks of 5 pages cost 2,500 prompt and 900
# output tokens per page, a page per request 3,050 and 930, at the same
# accuracy. Larger chunks save little more, and a refused chunk loses more
# pages to Tesseract. Far below Haiku's higher price above 100,000 prompt tokens.
MAX_CHUNK_PAGES = 5
# Output per page measured at about 1,200 tokens; dense tables take several
# times that. Thinking tokens count too.
MAX_TOKENS_PER_PAGE = 8000
MAX_TOKENS = 64000

OCR_PROMPT = """\
You transcribe scanned document pages exactly, for a searchable archive.
For every page of the PDF, in order, return:
- page: its number within this PDF, starting at 1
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

OCR_SCHEMA = {
    "type": "object",
    "properties": {
        "pages": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "page": {"type": "integer"},
                    "header": {"type": "string"},
                    "markdown": {"type": "string"},
                    "footer": {"type": "string"},
                    "has_images": {"type": "boolean"},
                },
                "required": ["page", "header", "markdown", "footer", "has_images"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["pages"],
    "additionalProperties": False,
}

LINES_PROMPT = """\
You correct the OCR of one photographed or scanned page, often handwritten. You get the page image and the
lines Tesseract read on it, numbered. Tesseract places lines correctly but misreads handwriting.
Return:
- lines: for EVERY numbered line, the text that line really shows on the image, word for word. Keep each
  line's own extent: never move words to another line or merge lines. Fix misread letters, words and numbers.
  An empty text if the line holds no text at all (a stain, a flourish, writing showing through from the back).
- missing: lines of text on the page that Tesseract missed completely, each with the number of the line it
  follows (0 if it comes before line 1), in reading order.
Transcribe exactly as written in the document's language; do not correct spelling, translate or add anything.
Mark unreadable words as [?].
"""

LINES_SCHEMA = {
    "type": "object",
    "properties": {
        "lines": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"line": {"type": "integer"}, "text": {"type": "string"}},
                "required": ["line", "text"],
                "additionalProperties": False,
            },
        },
        "missing": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"after": {"type": "integer"}, "text": {"type": "string"}},
                "required": ["after", "text"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["lines", "missing"],
    "additionalProperties": False,
}

# Spending limits and an empty prepaid balance come back as 400 with one of these.
_LIMIT_WORDS = ("credit balance", "usage limit", "spend limit", "billing")
_LIMIT_TYPES = {"authentication_error", "permission_error", "billing_error"}


class Unusable(ApiError):
    """Claude answered, but not with usable content (a refusal, a cut-off answer)."""


def _message_text(message: dict[str, Any]) -> str:
    return "".join(
        block.get("text", "") for block in message.get("content") or [] if isinstance(block, dict) and block.get("type") == "text"
    )


def _hour_cache(params: dict[str, Any]) -> dict[str, Any]:
    """The request with its instructions cached for an hour instead of five minutes.

    Rewritten here because the same params serve direct calls; `system` is the
    list of blocks `ClaudeClient._params` builds.
    """
    hour = {"type": "ephemeral", "ttl": "1h"}
    return dict(params, system=[dict(block, cache_control=hour) for block in params["system"]])


def message_json(message: dict[str, Any], what: str) -> dict[str, Any]:
    """The schema-constrained JSON of a message; Unusable for a refusal or a cut-off answer.

    stop_reason comes first: after a refusal or at max_tokens the text may
    not match the schema, and must never be parsed as if it did.
    """
    reason = message.get("stop_reason")
    if reason != "end_turn":
        category = (message.get("stop_details") or {}).get("category")
        raise Unusable(f"{what}: stop_reason {reason}" + (f" ({category})" if category else ""), "claude")
    try:
        answer = json.loads(_message_text(message))
    except json.JSONDecodeError as exc:
        raise Unusable(f"{what}: answer is not JSON", "claude") from exc
    if not isinstance(answer, dict):
        raise Unusable(f"{what}: answer is not a JSON object", "claude")
    return answer


class ClaudeClient(ApiClient):
    provider = "claude"
    max_chunk_pages = MAX_CHUNK_PAGES
    # Pages come back with their number; one left out is filled in (ocr._numbered).
    numbered_pages = True

    def __init__(
        self,
        api_key: str,
        api_base: str,
        ocr_model: str,
        llm_model: str,
        timeout: float = 300.0,
        max_attempts: int = 10,
        max_rps: float = 0.0,
        effort: str = "low",
        inference_geo: str = "global",
        rate_file: Path | None = None,
    ) -> None:
        super().__init__(
            api_base,
            {"x-api-key": api_key, "anthropic-version": ANTHROPIC_VERSION},
            timeout,
            max_attempts,
            max_rps,
            rate_file,
        )
        self.ocr_model = ocr_model
        self.llm_model = llm_model
        self.effort = effort
        self.inference_geo = inference_geo

    def is_limit_response(self, response: httpx.Response) -> bool:
        if response.status_code in (401, 402, 403):
            return True
        if response.status_code not in (400, 429):
            return False
        try:
            error = response.json().get("error") or {}
        except (ValueError, AttributeError):
            return False
        if not isinstance(error, dict):
            return False
        if error.get("type") in _LIMIT_TYPES:
            return True
        message = str(error.get("message", "")).lower()
        # A 429 is the per-minute rate limit and retried, unless it names the
        # spending limit; a 400 is the request's own fault unless it does.
        return any(word in message for word in _LIMIT_WORDS)

    def _params(self, model: str, system: str, content: list[dict], schema: dict, max_tokens: int) -> dict[str, Any]:
        params: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            # The instructions (and, for filling, the lists of names) come
            # first and stay the same between documents: cached, a repeat
            # costs a tenth. Below the model's minimum length nothing is
            # cached, and nothing is charged for trying.
            "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            "messages": [{"role": "user", "content": content}],
            # No temperature: the 5.5 models reject sampling parameters.
            "output_config": {"effort": self.effort, "format": {"type": "json_schema", "schema": schema}},
        }
        if self.inference_geo != "global":
            params["inference_geo"] = self.inference_geo
        return params

    @staticmethod
    def usage_of(result: dict[str, Any]) -> dict[str, int]:
        return usage.from_anthropic(result.get("usage"))

    def message(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._post("/messages", params)

    # --- Page text -------------------------------------------------------------

    def ocr_body(self, pdf_bytes: bytes) -> dict[str, Any]:
        """Messages request for one PDF chunk, shared by direct and batch calls."""
        pages = pdfops.page_count(io.BytesIO(pdf_bytes))
        content = [
            {
                "type": "document",
                "source": {"type": "base64", "media_type": "application/pdf", "data": base64.b64encode(pdf_bytes).decode("ascii")},
            },
            {"type": "text", "text": f"Transcribe all {pages} pages of this PDF."},
        ]
        return self._params(
            self.ocr_model, OCR_PROMPT, content, OCR_SCHEMA, min(MAX_TOKENS, MAX_TOKENS_PER_PAGE * pages)
        )

    @staticmethod
    def ocr_pages(result: dict[str, Any]) -> list[dict[str, Any]]:
        """The pages Claude read, each with its 1-based `page` number within the chunk.

        A refusal or an unusable answer yields no pages: the caller fills in
        Tesseract's text for every page that is missing.
        """
        try:
            answer = message_json(result, "page text")
        except Unusable as exc:
            log.warning("claude page text unusable", extra={"error": str(exc)})
            return []
        pages = []
        for item in answer.get("pages") or []:
            if not isinstance(item, dict) or not isinstance(item.get("page"), int):
                continue
            pages.append(
                {
                    "page": item["page"],
                    "header": str(item.get("header") or ""),
                    "markdown": str(item.get("markdown") or ""),
                    "footer": str(item.get("footer") or ""),
                    "images": ["image"] if item.get("has_images") else [],
                }
            )
        return pages

    def ocr_pdf(self, pdf_bytes: bytes) -> list[dict[str, Any]]:
        """Read one PDF chunk right away (full price)."""
        return self.ocr_pages(self.message(self.ocr_body(pdf_bytes)))

    # --- Line correction (HTTP API) ---------------------------------------------

    def correct_lines(self, jpeg: bytes, numbered: list[str]) -> dict[str, Any]:
        """Claude's reading of Tesseract's numbered lines on one page image (see hybrid.correct)."""
        content = [
            {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": base64.b64encode(jpeg).decode("ascii")}},
            {"type": "text", "text": "Tesseract's lines:\n" + ("\n".join(numbered) or "(none)")},
        ]
        params = self._params(self.ocr_model, LINES_PROMPT, content, LINES_SCHEMA, 16000)
        return message_json(self.message(params), "line correction")

    # --- Message Batches (half price, minutes instead of seconds) ---------------

    def submit_batch(
        self,
        endpoint: str,
        model: str,
        lines: list[tuple[str, dict[str, Any]]],
        on_uploaded: Callable[[str], None] | None = None,
    ) -> dict[str, str]:
        """Create a message batch. There is no upload: the requests are the body.

        The batch id stands in for Mistral's upload id too: it is what has to
        be deleted at Anthropic once the results are fetched. Not repeated
        after a transport error that may have reached the server, which could
        leave a second batch behind.
        """
        # A batch's requests run spread over minutes or hours: the 5-minute
        # cache would be gone between them.
        body = {"requests": [{"custom_id": cid, "params": _hour_cache(params)} for cid, params in lines]}
        batch = self._post("/messages/batches", body, repeatable=False, require="id")
        log.info("batch submitted", extra={"provider": self.provider, "job": batch["id"], "requests": len(lines)})
        return {"job": batch["id"], "input_file": batch["id"]}

    def wait_batch(self, job_id: str, poll_seconds: float, max_wait_seconds: float) -> dict[str, Any]:
        """Poll until the batch has ended; cancel it after max_wait_seconds."""
        deadline = time.monotonic() + max_wait_seconds
        last_logged = None
        cancelled = False
        while True:
            path = f"/messages/batches/{job_id}"
            # The id names the results to fetch.
            batch = self._object(self._request("GET", path).text, path, require="id")
            status = batch.get("processing_status")
            counts = batch.get("request_counts")
            counts = counts if isinstance(counts, dict) else {}
            if status == "ended":
                log.info(
                    "batch finished",
                    extra={"provider": self.provider, "job": job_id, "succeeded": counts.get("succeeded"), "failed": counts.get("errored")},
                )
                return batch
            if time.monotonic() > deadline and not cancelled and status != "canceling":
                log.warning("batch took too long, cancelling", extra={"provider": self.provider, "job": job_id})
                self._request("POST", f"/messages/batches/{job_id}/cancel")
                cancelled = True
            progress = (status, counts.get("processing"))
            if progress != last_logged:
                log.info(
                    "batch waiting",
                    extra={"provider": self.provider, "job": job_id, "status": status, "processing": counts.get("processing")},
                )
                last_logged = progress
            time.sleep(poll_seconds)

    def cancel_batch(self, job_id: str) -> None:
        """Stop a batch that is still running; requests already answered are still billed."""
        self._request("POST", f"/messages/batches/{job_id}/cancel")

    def batch_results(self, job: dict[str, Any], model: str | None = None, count: bool = True) -> dict[str, dict[str, Any]]:
        """custom_id -> message, for every request that succeeded.

        Read from the batch's results path under ANTHROPIC_API_BASE rather
        than `results_url`, so a proxy or test server set there is used.
        `count` is false for results fetched before, whose usage is counted.
        """
        results: dict[str, dict[str, Any]] = {}
        if not job.get("results_url"):
            return results
        path = f"/messages/batches/{job['id']}/results"
        content = self._request("GET", path).content.decode("utf-8", "replace")
        # Only at \n: splitlines() also splits at U+2028 and others, which JSON
        # leaves as they are inside a text.
        for line in content.split("\n"):
            if not line.strip():
                continue
            record = self._object(line, path)
            result = record.get("result")
            if (
                isinstance(record.get("custom_id"), str)
                and isinstance(result, dict)
                and result.get("type") == "succeeded"
                and isinstance(result.get("message"), dict)
            ):
                results[record["custom_id"]] = result["message"]
        # Counted under the name the request used (the OCR model unless
        # given): the answer may name the dated model instead.
        if count:
            self.count(list(results.values()), model or self.ocr_model, "batch")
        return results

    def delete_files(self, file_ids: list[str | None]) -> None:
        """Delete batches (requests and results) at Anthropic; best effort.

        Without this they stay there for 29 days.
        """
        for batch_id in dict.fromkeys(filter(None, file_ids)):
            self.delete_batch(batch_id)

    def delete_batch(self, batch_id: str) -> bool:
        """Delete one batch at Anthropic; True once it is gone (deleted now, or no longer there)."""
        try:
            self._request("DELETE", f"/messages/batches/{batch_id}")
        except ApiError as exc:
            if exc.status == 404:
                return True
            # Refused while the batch is still running or cancelling.
            log.warning("could not delete batch at Anthropic", extra={"job": batch_id, "error": str(exc)[:200]})
            return False
        return True

    # --- Chat ------------------------------------------------------------------

    def chat_params(self, system: str, user: str, schema: dict[str, Any]) -> dict[str, Any]:
        """The Messages request `chat_json` sends, for a batch."""
        return self._params(self.llm_model, system, [{"type": "text", "text": user}], schema, 16000)

    def chat_json(self, system: str, user: str, schema: dict[str, Any], name: str) -> dict[str, Any]:
        """One schema-constrained answer. One re-ask after a cut-off or malformed answer."""
        params = self.chat_params(system, user, schema)
        for attempt in (1, 2):
            try:
                return message_json(self.message(params), f"chat ({name})")
            except Unusable as exc:
                if attempt == 2 or "refusal" in str(exc):
                    raise
                log.warning("chat answer not usable, asking again", extra={"schema": name, "error": str(exc)})
        raise AssertionError("unreachable")
