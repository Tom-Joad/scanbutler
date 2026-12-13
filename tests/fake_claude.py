"""Stand-in for the Claude API: /v1/messages and /v1/messages/batches.

Used two ways:
- in the unit tests as an httpx.MockTransport handler (`FakeClaude`), with
  switches for refusals, cut-off answers and errored batch requests;
- in the smoke test (tests/smoke.sh) as a server on 127.0.0.1:8998, run with
  `python3 tests/fake_claude.py`. Line corrections there add one handwritten
  line Tesseract "missed". Each request adds a line to /tmp/fake-claude-calls.
  While /tmp/fake-claude-refuse exists every request gets a 401, also the
  key check at start; the model "unknown-model" doesn't exist.

Page text: a PDF page with a /TestIndex number (tests/conftest.make_pdf) is
read as `texts[index]`; any other page as "page text".
"""

from __future__ import annotations

import base64
import io
import json
import re

import httpx
import pikepdf

TEXT = "Handgeschriebene Notiz Zimtschnecken"
USAGE = {"input_tokens": 100, "output_tokens": 20}


def _message(answer: dict | None, stop_reason: str = "end_turn") -> dict:
    content = [{"type": "text", "text": json.dumps(answer, ensure_ascii=False)}] if answer is not None else []
    # Answers name the dated model; usage is counted under the name the request used.
    message = {"id": "msg_fake", "type": "message", "role": "assistant", "model": "claude-fake-20261201", "content": content,
               "stop_reason": stop_reason, "usage": USAGE}
    if stop_reason == "refusal":
        message["stop_details"] = {"type": "refusal", "category": "cyber", "explanation": "fake"}
    return message


class FakeClaude:
    def __init__(self, texts: list[str] | None = None):
        self.texts = texts or []
        self.calls: list[str] = []
        self.batches: dict[str, dict] = {}
        self.deleted: list[str] = []
        # Page-text answers: True refuses every chunk; a set refuses the chunks
        # whose first page index it holds.
        self.refuse: bool | set[int] = False
        self.cut_off = False
        # Pages left out of an otherwise good answer (by page index).
        self.skip_pages: set[int] = set()
        # custom_ids that come back errored from a batch.
        self.errored: set[str] = set()
        self.polls_until_ended = 1
        self.status = 200  # anything else is returned for every request
        # The answer to every text-only chat request, such as filling in (unit tests only).
        self.chat_answer: dict | None = None

    # --- answers ---------------------------------------------------------------

    def answer(self, params: dict) -> dict:
        content = params["messages"][0]["content"]
        kinds = [block["type"] for block in content]
        if "document" in kinds:
            return self._pages(content[kinds.index("document")]["source"]["data"])
        if "image" in kinds:
            lines = [line.split(": ", 1) for line in content[-1]["text"].splitlines()[1:] if ": " in line]
            answer = {"lines": [{"line": int(n), "text": t} for n, t in lines], "missing": [{"after": 0, "text": TEXT}]}
            return _message(answer)
        if self.chat_answer is not None:
            return _message(self.chat_answer)
        # Splitting and naming answer as the Mistral fake does (unit tests only).
        from .conftest import FakeBackend

        schema = params["output_config"]["format"]["schema"]
        name = "page_boundaries" if "pages" in schema["properties"] else "metadata"
        return _message(FakeBackend(self.texts).chat_json("", content[0]["text"], schema, name))

    def _pages(self, data: str) -> dict:
        with pikepdf.open(io.BytesIO(base64.b64decode(data))) as pdf:
            indices = [int(page.obj["/TestIndex"]) if "/TestIndex" in page.obj else None for page in pdf.pages]
        first = indices[0] if indices else None
        if self.refuse is True or (isinstance(self.refuse, set) and first in self.refuse):
            return _message(None, "refusal")
        if self.cut_off:
            return _message(None, "max_tokens")
        pages = [
            {"page": number, "header": "", "markdown": self.texts[index] if index is not None else "page text",
             "footer": "", "has_images": False}
            for number, index in enumerate(indices, start=1)
            if index not in self.skip_pages
        ]
        return _message({"pages": pages})

    # --- HTTP ------------------------------------------------------------------

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = re.sub(r"^/v1", "", request.url.path)
        route = f"{request.method} {path}"
        self.calls.append(route)
        if self.status != 200:
            return httpx.Response(self.status, json={"type": "error", "error": {"type": "api_error", "message": "fake"}})
        model = re.fullmatch(r"GET /models/([\w.-]+)", route)
        if model:
            if model.group(1) == "unknown-model":
                return httpx.Response(404, json={"type": "error", "error": {"type": "not_found_error", "message": "model"}})
            return httpx.Response(200, json={"type": "model", "id": model.group(1), "lifecycle": "active"})
        if route == "POST /messages":
            return httpx.Response(200, json=self.answer(json.loads(request.read())))
        if route == "POST /messages/batches":
            body = json.loads(request.read())
            batch_id = f"msgbatch_{len(self.batches)}"
            self.batches[batch_id] = {"requests": body["requests"], "polls": 0}
            return httpx.Response(200, json={"id": batch_id, "processing_status": "in_progress"})
        match = re.fullmatch(r"(GET|DELETE|POST) /messages/batches/(\w+)(/results|/cancel)?", route)
        if match and match.group(2) in self.batches:
            method, batch_id, tail = match.groups()
            batch = self.batches[batch_id]
            if method == "DELETE":
                self.deleted.append(batch_id)
                return httpx.Response(200, json={"id": batch_id, "type": "message_batch_deleted"})
            if tail == "/cancel":
                return httpx.Response(200, json={"id": batch_id, "processing_status": "canceling"})
            if tail == "/results":
                lines = []
                for request_ in batch["requests"]:
                    cid = request_["custom_id"]
                    if cid in self.errored:
                        result = {"type": "errored", "error": {"type": "error", "error": {"type": "api_error"}}}
                    else:
                        result = {"type": "succeeded", "message": self.answer(request_["params"])}
                    lines.append(json.dumps({"custom_id": cid, "result": result}))
                return httpx.Response(200, content="\n".join(lines).encode())
            batch["polls"] += 1
            ended = batch["polls"] >= self.polls_until_ended
            return httpx.Response(200, json={
                "id": batch_id,
                "processing_status": "ended" if ended else "in_progress",
                "request_counts": {"processing": 0 if ended else len(batch["requests"]), "succeeded": len(batch["requests"])},
                "results_url": f"https://api.test/v1/messages/batches/{batch_id}/results" if ended else None,
            })
        return httpx.Response(404, json={"type": "error", "error": {"type": "not_found_error", "message": route}})


def client(fake: FakeClaude, **kwargs):
    """A ClaudeClient that talks to `fake`."""
    from scanbutler.claude import ClaudeClient

    c = ClaudeClient("key", "https://api.test/v1", "ocr-model", "llm-model", max_attempts=2, **kwargs)
    c._http = httpx.Client(base_url="https://api.test/v1", transport=httpx.MockTransport(fake))
    return c


if __name__ == "__main__":
    import os
    from http.server import BaseHTTPRequestHandler, HTTPServer

    fake = FakeClaude()

    class Handler(BaseHTTPRequestHandler):
        def _serve(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            with open("/tmp/fake-claude-calls", "a") as calls:
                calls.write(self.path + "\n")
            fake.status = 401 if os.path.exists("/tmp/fake-claude-refuse") else 200
            request = httpx.Request(self.command, "http://fake" + self.path, content=body)
            response = fake(request)
            data = response.content
            self.send_response(response.status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_DELETE = _serve

        def log_message(self, *args):
            pass

    HTTPServer(("127.0.0.1", 8998), Handler).serve_forever()
