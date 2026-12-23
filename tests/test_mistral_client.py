"""The real client against a simulated Mistral API (httpx.MockTransport)."""

from __future__ import annotations

import json

import httpx

from scanbutler.mistral import MistralClient


class FakeApi:
    def __init__(self, rate_limited_first: int = 0):
        self.rate_limited_left = rate_limited_first
        self.calls: list[str] = []
        self.uploaded: list[dict] = []
        self.polls = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        route = f"{request.method} {request.url.path}"
        self.calls.append(route)
        if self.rate_limited_left:
            self.rate_limited_left -= 1
            return httpx.Response(429, headers={"retry-after": "0"}, json={"message": "Rate limit exceeded"})
        if route == "POST /v1/files":
            body = request.read()
            # The JSONL part of the multipart body: one request per line.
            start = body.index(b'{"custom_id"')
            end = body.rindex(b"}\n") + 1
            self.uploaded = [json.loads(line) for line in body[start:end].split(b"\n")]
            return httpx.Response(200, json={"id": "file-in"})
        if route == "POST /v1/batch/jobs":
            assert json.loads(request.read())["endpoint"] == "/v1/ocr"
            return httpx.Response(200, json={"id": "job-1", "status": "QUEUED"})
        if route == "GET /v1/batch/jobs/job-1":
            self.polls += 1
            done = self.polls > 1
            return httpx.Response(
                200,
                json={"id": "job-1", "model": "ocr-model", "status": "SUCCESS" if done else "RUNNING", "output_file": "file-out" if done else None},
            )
        if route == "GET /v1/files/file-out/content":
            lines = [
                {"custom_id": "a", "response": {"status_code": 200, "body": {"pages": [{"index": 0, "markdown": "A"}], "usage_info": {"pages_processed": 1}}}},
                {"custom_id": "b", "response": {"status_code": 500, "body": {"message": "failed"}}},
            ]
            return httpx.Response(200, content="\n".join(json.dumps(line) for line in lines).encode())
        if request.method == "DELETE":
            return httpx.Response(200, json={"deleted": True})
        return httpx.Response(404, json={"message": route})


def client(api: FakeApi) -> MistralClient:
    c = MistralClient("key", "https://api.test/v1", "ocr-model", "llm-model", max_attempts=3)
    c._http = httpx.Client(base_url="https://api.test/v1", transport=httpx.MockTransport(api))
    return c


def test_batch_round_trip_keeps_only_successful_results(counted):
    api = FakeApi()
    c = client(api)

    ids = c.submit_batch("/v1/ocr", "ocr-model", [("a", c.ocr_body(b"%PDF-a")), ("b", c.ocr_body(b"%PDF-b"))])
    job = c.wait_batch(ids["job"], poll_seconds=0, max_wait_seconds=60)
    results = c.batch_results(job)
    c.delete_files([ids["input_file"], job["output_file"], None])

    assert [line["custom_id"] for line in api.uploaded] == ["a", "b"]
    assert api.uploaded[0]["body"]["document"]["document_url"].startswith("data:application/pdf;base64,")
    assert list(results) == ["a"] and c.ocr_pages(results["a"])[0]["markdown"] == "A"
    # Only the successful request is billed; OCR in pages, at batch price.
    assert counted() == {"mistral": {"ocr-model": {"batch": {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "pages": 1}}}}
    assert api.calls[-2:] == ["DELETE /v1/files/file-in", "DELETE /v1/files/file-out"]


def test_rate_limit_is_retried(monkeypatch):
    waits = []  # without the seconds of waiting
    monkeypatch.setattr("scanbutler.provider.ApiClient._back_off", lambda self, attempt, retry_after, *_: waits.append((attempt, retry_after)))
    api = FakeApi(rate_limited_first=2)
    c = client(api)

    assert c.submit_batch("/v1/ocr", "ocr-model", [("a", c.ocr_body(b"%PDF"))])["job"] == "job-1"
    assert api.calls.count("POST /v1/files") == 3
    assert waits == [(1, "0"), (2, "0")]


def test_chat_json_works_with_a_reasoning_model():
    sent: list[dict] = []

    def api(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.read())
        sent.append(body)
        # Mistral Large 4 refuses greedy sampling without top_p 1 and answers
        # in chunks: its reasoning first, then the JSON as text.
        if body["temperature"] == 0 and body.get("top_p") != 1:
            return httpx.Response(400, json={"message": "top_p must be 1 when using greedy sampling."})
        content = [
            {"type": "thinking", "thinking": [{"type": "text", "text": "The letterhead changes."}]},
            {"type": "text", "text": '{"title": "Blutbild"}'},
        ]
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    c = MistralClient("key", "https://api.test/v1", "ocr-model", "llm-model", max_attempts=1)
    c._http = httpx.Client(base_url="https://api.test/v1", transport=httpx.MockTransport(api))

    assert c.chat_json("system", "user", {"type": "object"}, "document_metadata") == {"title": "Blutbild"}
    assert len(sent) == 1


def test_reasoning_effort_is_sent_only_when_set():
    sent: list[dict] = []

    def api(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.read()))
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})

    for effort in ("", "low"):
        c = MistralClient("key", "https://api.test/v1", "ocr-model", "llm-model", reasoning_effort=effort)
        c._http = httpx.Client(base_url="https://api.test/v1", transport=httpx.MockTransport(api))
        c.chat_json("system", "user", {"type": "object"}, "document_metadata")

    assert "reasoning_effort" not in sent[0]
    assert sent[1]["reasoning_effort"] == "low"


def test_rate_file_spaces_requests_across_clients(tmp_path):
    """Two clients (as in two processes) share one MISTRAL_MAX_RPS through the file."""
    import time as clock

    from scanbutler.mistral import MistralClient

    rate = tmp_path / "api" / "mistral.rate"
    clients = [MistralClient("k", "http://x", "ocr", "llm", max_rps=10, rate_file=rate) for _ in range(2)]
    started = clock.monotonic()
    for _ in range(3):
        for client in clients:
            client._wait_for_cooldown()
    # Six requests at 10 per second: at least five intervals of 0.1 s.
    assert clock.monotonic() - started >= 0.45
    assert float(rate.read_text()) > 0
    for client in clients:
        client.close()


def test_stale_rate_file_does_not_stall(tmp_path):
    import time as clock

    from scanbutler.mistral import MistralClient

    rate = tmp_path / "mistral.rate"
    rate.write_text(str(clock.time() + 3600))  # e.g. after a clock jump
    client = MistralClient("k", "http://x", "ocr", "llm", max_rps=10, rate_file=rate)
    started = clock.monotonic()
    client._wait_for_cooldown()
    assert clock.monotonic() - started < 0.5
    client.close()


def test_ocr_pages_and_chat_tokens_are_counted(counted):
    def api(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/ocr":
            pages = [{"index": 1, "markdown": "B"}, {"index": 0, "markdown": "A"}]
            return httpx.Response(200, json={"model": "mistral-ocr-2512", "pages": pages, "usage_info": {"pages_processed": 2, "doc_size_bytes": 9}})
        usage = {"prompt_tokens": 1000, "completion_tokens": 50, "total_tokens": 1050, "prompt_tokens_details": {"cached_tokens": 400}}
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}], "usage": usage})

    c = MistralClient("key", "https://api.test/v1", "mistral-ocr-latest", "mistral-large-latest", max_attempts=1)
    c._http = httpx.Client(base_url="https://api.test/v1", transport=httpx.MockTransport(api))

    assert [p["markdown"] for p in c.ocr_pdf(b"%PDF")] == ["A", "B"]
    c.chat_json("system", "user", {"type": "object"}, "document_metadata")
    c.chat_json("system", "user", {"type": "object"}, "document_metadata")

    # Under the model asked for, not the one the alias resolved to; cached
    # prompt tokens are billed apart, so they are not in `input`.
    assert counted() == {
        "mistral": {
            "mistral-ocr-latest": {"direct": {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "pages": 2}},
            "mistral-large-latest": {"direct": {"input": 1200, "output": 100, "cache_read": 800, "cache_write": 0, "pages": 0}},
        }
    }
