"""Thin REST client for the two Mistral endpoints this tool needs.

Plain HTTP instead of the official SDK: the SDK's import paths and method
names have changed between major versions, while the REST contract for
/v1/ocr and /v1/chat/completions has stayed stable.
"""

from __future__ import annotations

import base64
import json
import logging
import time
from pathlib import Path
from typing import Any, Callable

import httpx

from . import usage
from .provider import ApiClient, ApiError

log = logging.getLogger(__name__)

# How Mistral answers a reached spending limit is not documented. Reports
# range from a bare 401 to 402/403; 429 is used for the ordinary
# per-second rate limit, which is retried, but may carry a quota message too.
_LIMIT_STATUS = {401, 402, 403}


# Words that mark a 429 as an exhausted quota rather than the per-second
# rate limit. Any other 429 is treated as the rate limit: it is retried with
# the server's Retry-After, and a file is never failed for it.
_QUOTA_WORDS = ("quota", "spend", "billing", "credit", "balance", "insufficient", "monthly")


def is_limit_response(response: httpx.Response) -> bool:
    if response.status_code in _LIMIT_STATUS:
        return True
    if response.status_code != 429:
        return False
    try:
        body = response.json()
    except ValueError:
        return False
    if not isinstance(body, dict):  # a list, a string, null: nothing to read a quota from
        return False
    if body.get("type") == "rate_limited":
        return False
    message = str(body.get("message", "")).lower()
    return "rate limit" not in message and any(word in message for word in _QUOTA_WORDS)


class MistralClient(ApiClient):
    provider = "mistral"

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
        super().__init__(api_base, {"Authorization": f"Bearer {api_key}"}, timeout, max_attempts, max_rps, rate_file)
        self.ocr_model = ocr_model
        self.llm_model = llm_model
        self.reasoning_effort = reasoning_effort

    def is_limit_response(self, response: httpx.Response) -> bool:
        return is_limit_response(response)

    @staticmethod
    def usage_of(result: dict[str, Any]) -> dict[str, int]:
        """Pages for OCR (billed per page), tokens for chat."""
        if isinstance(result.get("pages"), list):
            info = result.get("usage_info")
            pages = info.get("pages_processed") if isinstance(info, dict) else None
            return {"pages": pages if isinstance(pages, int) else len(result["pages"])}
        return usage.from_openai(result.get("usage"))

    # --- OCR ------------------------------------------------------------------

    def ocr_body(self, pdf_bytes: bytes) -> dict[str, Any]:
        """Request body for /v1/ocr, shared by direct and batch calls."""
        return {
            "document": {
                "type": "document_url",
                "document_url": "data:application/pdf;base64," + base64.b64encode(pdf_bytes).decode("ascii"),
            },
            # Running headers and footers carry the strongest split hints
            # (letterhead, "page 2 of 3"), so keep them as separate fields.
            "extract_header": True,
            "extract_footer": True,
            "include_image_base64": False,
        }

    @staticmethod
    def ocr_pages(result: dict[str, Any]) -> list[dict[str, Any]]:
        pages = result.get("pages")
        if not isinstance(pages, list) or not all(isinstance(page, dict) for page in pages):
            raise ApiError("/ocr: response has no pages list", "mistral")
        return sorted(pages, key=lambda p: p.get("index", 0))

    def ocr_pdf(self, pdf_bytes: bytes) -> list[dict[str, Any]]:
        """OCR one PDF right away (full price) and return its pages in order."""
        return self.ocr_pages(self._post("/ocr", {"model": self.ocr_model, **self.ocr_body(pdf_bytes)}))

    # --- Batch API (half price, minutes instead of seconds) --------------------

    def submit_batch(
        self,
        endpoint: str,
        model: str,
        lines: list[tuple[str, dict[str, Any]]],
        on_uploaded: Callable[[str], None] | None = None,
    ) -> dict[str, str]:
        """Upload requests as JSONL and start a batch job. Returns the ids to persist.

        `on_uploaded` gets the upload's id before the job is created, so the
        caller can record it: if the process dies in between, the next start
        deletes the upload. Neither request is repeated after a transport
        error that may have reached Mistral (a read timeout), as that could
        leave a second upload or job behind.
        """
        payload = "".join(json.dumps({"custom_id": cid, "body": body}) + "\n" for cid, body in lines).encode("utf-8")
        uploaded = self._object(
            self._request(
                "POST",
                "/files",
                repeatable=False,
                files={"file": ("requests.jsonl", payload, "application/jsonl")},
                data={"purpose": "batch"},
            ).text,
            "/files",
            require="id",
        )
        if on_uploaded:
            on_uploaded(uploaded["id"])
        try:
            job = self._post(
                "/batch/jobs",
                {"input_files": [uploaded["id"]], "model": model, "endpoint": endpoint, "metadata": {"tool": "scanbutler"}},
                repeatable=False,
                require="id",
            )
        except Exception:
            self.delete_files([uploaded["id"]])
            raise
        log.info("batch submitted", extra={"job": job["id"], "requests": len(lines), "upload_mb": round(len(payload) / 2**20, 1)})
        return {"job": job["id"], "input_file": uploaded["id"]}

    def wait_batch(self, job_id: str, poll_seconds: float, max_wait_seconds: float) -> dict[str, Any]:
        """Poll until the job leaves QUEUED/RUNNING; cancel it after max_wait_seconds."""
        deadline = time.monotonic() + max_wait_seconds
        last_logged = None
        while True:
            path = f"/batch/jobs/{job_id}"
            job = self._object(self._request("GET", path).text, path)
            status = job.get("status")
            if status not in ("QUEUED", "RUNNING", "CANCELLATION_REQUESTED"):
                log.info(
                    "batch finished",
                    extra={"job": job_id, "status": status, "succeeded": job.get("succeeded_requests"), "failed": job.get("failed_requests")},
                )
                return job
            if time.monotonic() > deadline and status != "CANCELLATION_REQUESTED":
                log.warning("batch took too long, cancelling", extra={"job": job_id})
                self._request("POST", f"/batch/jobs/{job_id}/cancel")
            progress = (status, job.get("completed_requests"))
            if progress != last_logged:
                log.info("batch waiting", extra={"job": job_id, "status": status, "completed": job.get("completed_requests"), "total": job.get("total_requests")})
                last_logged = progress
            time.sleep(poll_seconds)

    def batch_results(self, job: dict[str, Any]) -> dict[str, dict[str, Any]]:
        """custom_id -> response body, for every request that succeeded."""
        results: dict[str, dict[str, Any]] = {}
        if not job.get("output_file"):
            return results
        path = f"/files/{job['output_file']}/content"
        content = self._request("GET", path).content.decode("utf-8", "replace")
        # Only at \n: splitlines() also splits at U+2028 and others, which JSON
        # leaves as they are inside a text.
        for line in content.split("\n"):
            if not line.strip():
                continue
            record = self._object(line, path)
            response = record.get("response")
            if (
                isinstance(record.get("custom_id"), str)
                and isinstance(response, dict)
                and response.get("status_code") == 200
                and isinstance(response.get("body"), dict)
            ):
                results[record["custom_id"]] = response["body"]
        # One model per batch job: the one it was created with (only OCR runs as a batch).
        self.count(list(results.values()), job.get("model") or self.ocr_model, "batch")
        return results

    def delete_files(self, file_ids: list[str | None]) -> None:
        """Remove uploads and results from Mistral's storage; best effort."""
        for file_id in filter(None, file_ids):
            try:
                self._request("DELETE", f"/files/{file_id}")
            except ApiError as exc:
                log.warning("could not delete file at Mistral", extra={"file": file_id, "error": str(exc)[:200]})

    def chat_json(self, system: str, user: str, schema: dict[str, Any], name: str) -> dict[str, Any]:
        """Run a chat completion constrained to a JSON schema and parse the result."""
        body = {
            "model": self.llm_model,
            "temperature": 0,
            # Reasoning models such as Mistral Large 4 reject greedy sampling
            # (temperature 0) unless top_p is exactly 1.
            "top_p": 1,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": name, "schema": schema, "strict": True},
            },
        }
        # Only reasoning models accept the parameter; Large 3 rejects it.
        if self.reasoning_effort:
            body["reasoning_effort"] = self.reasoning_effort
        # A schema-constrained answer can still be truncated or malformed;
        # one re-ask is cheaper than failing a 500-page stack.
        for attempt in (1, 2):
            result = self._post("/chat/completions", body)
            try:
                content = result["choices"][0]["message"]["content"]
                if isinstance(content, list):
                    content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
                return json.loads(content)
            except (KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
                if attempt == 2:
                    raise self._error(ApiError, f"chat: unparseable JSON answer ({name})") from exc
                log.warning("chat answer not parseable, asking again", extra={"schema": name})
        raise AssertionError("unreachable")
