"""Stand-in for an OpenAI-compatible server: /v1/chat/completions and /v1/models/{model}.

Used in the unit tests as an httpx.MockTransport handler, with switches for
the ways compatible servers differ (no json_schema, no json_object, answers
in code fences) and the ways requests fail (refusals, cut-off answers,
limits, rate limits).

Page text: chat models get page images, which carry no page number; the
fake answers page-text requests with `texts` in the order they arrive (the
tests run with OCR_CONCURRENCY=1), then "page text".
"""

from __future__ import annotations

import json
import re

import httpx

TEXT = "Handgeschriebene Notiz Zimtschnecken"
USAGE = {"prompt_tokens": 100, "completion_tokens": 20, "prompt_tokens_details": {"cached_tokens": 30}}


def _completion(content: str | None, finish_reason: str = "stop", refusal: str | None = None) -> dict:
    return {
        "id": "chatcmpl-fake",
        "object": "chat.completion",
        "model": "gpt-fake-2026-12-01",
        "choices": [
            {"index": 0, "finish_reason": finish_reason, "message": {"role": "assistant", "content": content, "refusal": refusal}}
        ],
        "usage": USAGE,
    }


def _error(status: int, message: str, code: str | None = None, kind: str = "invalid_request_error") -> httpx.Response:
    return httpx.Response(status, json={"error": {"message": message, "type": kind, "param": None, "code": code}})


class FakeOpenAI:
    def __init__(self, texts: list[str] | None = None):
        self.texts = texts or []
        self.calls: list[str] = []
        self.bodies: list[dict] = []
        self.headers: list[httpx.Headers] = []
        self.pages_read = 0
        # Compatible servers that refuse an answer format with a 400.
        self.refuse_formats: set[str] = set()
        # Answers wrapped in a Markdown code fence, as small models write them.
        self.fenced = False
        self.refuse = False
        self.cut_off = False
        self.malformed = 0  # this many answers are not JSON
        self.rate_limited = 0  # this many requests get a plain 429 first
        self.status = 200  # anything else is returned for every request
        self.error_code: str | None = None  # with `status`: the error's code
        # GET /models/{model} for "unknown-model": "model_not_found" as OpenAI answers, "ollama" as
        # Ollama does, "plain" a 404 without an error object (a server lacking the path).
        self.models_404 = "model_not_found"

    # --- answers ---------------------------------------------------------------

    def answer(self, body: dict) -> dict:
        system, user = body["messages"][0]["content"], body["messages"][1]["content"]
        if self.malformed:
            self.malformed -= 1
            return _completion("I think the answer is: maybe")
        if isinstance(user, list):  # an image: page text or line correction
            if self.refuse:
                return _completion(None, refusal="I can't help with that.")
            if self.cut_off:
                return _completion('{"header": "", "markdown": "cut', "length")
            text = user[-1]["text"]
            if text.startswith("Tesseract's lines"):
                lines = [line.split(": ", 1) for line in text.splitlines()[1:] if ": " in line]
                answer = {"lines": [{"line": int(n), "text": t} for n, t in lines], "missing": [{"after": 0, "text": TEXT}]}
            else:
                markdown = self.texts[self.pages_read] if self.pages_read < len(self.texts) else "page text"
                self.pages_read += 1
                answer = {"header": "", "markdown": markdown, "footer": "", "has_images": False}
            return self._reply(answer)
        # Splitting and naming answer as the Mistral fake does.
        from .conftest import FakeBackend

        name = "page_boundaries" if user.lstrip().startswith("[") else "metadata"
        return self._reply(FakeBackend(self.texts).chat_json(system, user, {}, name))

    def _reply(self, answer: dict) -> dict:
        text = json.dumps(answer, ensure_ascii=False)
        if self.fenced:
            text = f"Here is the JSON:\n```json\n{text}\n```"
        return _completion(text)

    # --- HTTP ------------------------------------------------------------------

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = re.sub(r"^/v1", "", request.url.path)
        route = f"{request.method} {path}"
        self.calls.append(route)
        self.headers.append(request.headers)
        if self.status != 200:
            return _error(self.status, "fake failure", self.error_code)
        model = re.fullmatch(r"GET /models/([\w.:-]+)", route)
        if model:
            if model.group(1) == "unknown-model":
                if self.models_404 == "plain":
                    return httpx.Response(404, text="404 page not found")
                if self.models_404 == "ollama":
                    return _error(404, f"model '{model.group(1)}' not found", None, "not_found_error")
                return _error(404, "The model does not exist", "model_not_found")
            return httpx.Response(200, json={"id": model.group(1), "object": "model", "owned_by": "fake"})
        if route == "POST /chat/completions":
            if self.rate_limited:
                self.rate_limited -= 1
                return _error(429, "Rate limit reached for requests", "rate_limit_exceeded", "requests")
            body = json.loads(request.read())
            self.bodies.append(body)
            form = (body.get("response_format") or {}).get("type", "text")
            if form in self.refuse_formats:
                return _error(400, f"'response_format.type' : value is not supported: {form}")
            return httpx.Response(200, json=self.answer(body))
        return _error(404, f"unknown route {route}")


def client(fake: FakeOpenAI, key: str = "key", **kwargs):
    """An OpenAIClient that talks to `fake`."""
    from scanbutler.openai import OpenAIClient

    c = OpenAIClient(key, "https://api.test/v1", "ocr-model", "llm-model", max_attempts=2, **kwargs)
    c._http = httpx.Client(base_url="https://api.test/v1", transport=httpx.MockTransport(fake), headers=c._http.headers)
    return c
