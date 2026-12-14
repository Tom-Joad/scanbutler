"""What the clients repeat, and what they make of answers that are not JSON (provider.py)."""

from __future__ import annotations

import json

import httpx
import pytest

from scanbutler.mistral import MistralClient
from scanbutler.ocr import BATCH_STATE, BatchOptions, run_ocr
from scanbutler.pause import unavailable_error_in
from scanbutler.provider import ApiError, ApiLimitError, ApiUnavailable

from .conftest import make_pdf
from .fake_claude import FakeClaude
from .fake_claude import client as claude_client
from .fake_openai import FakeOpenAI
from .fake_openai import client as openai_client

HTML = b"<!DOCTYPE html><html><body>Please log in to the guest network</body></html>"


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    """No backoff waits between retries."""
    monkeypatch.setattr("scanbutler.provider.ApiClient._back_off", lambda *a, **k: None)


class Scripted:
    """Answers each request to `route` with the next of `answers`, every other one by `fallback`."""

    def __init__(self, fallback, route: str, *answers: httpx.Response):
        self.fallback = fallback
        self.route = route
        self.answers = list(answers)
        self.hits = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if f"{request.method} {request.url.path}" == self.route and self.answers:
            self.hits += 1
            return self.answers.pop(0)
        return self.fallback(request)


def claude(handler, attempts: int = 3):
    c = claude_client(FakeClaude())
    c.max_attempts = attempts
    c._http = httpx.Client(base_url="https://api.test/v1", transport=httpx.MockTransport(handler))
    return c


def mistral(handler) -> MistralClient:
    c = MistralClient("key", "https://api.test/v1", "ocr-model", "llm-model", max_attempts=3)
    c._http = httpx.Client(base_url="https://api.test/v1", transport=httpx.MockTransport(handler))
    return c


def status(code: int) -> httpx.Response:
    return httpx.Response(code, json={"type": "error", "error": {"type": "api_error", "message": "upstream"}})


LINES = [("chunk-00000", {"model": "ocr-model", "max_tokens": 10, "system": [{"type": "text", "text": "s"}],
                          "messages": [{"role": "user", "content": [{"type": "text", "text": "t"}]}]})]


# --- Creating a batch is repeated only when it was turned away -------------------------


@pytest.mark.parametrize("code", [500, 502, 503, 504, 409, 425])
def test_a_gateway_error_on_batch_creation_is_not_repeated(code):
    fake = FakeClaude()
    handler = Scripted(fake, "POST /v1/messages/batches", status(code), status(code), status(code))

    with pytest.raises(ApiError) as raised:
        claude(handler).submit_batch("/v1/messages", "ocr-model", LINES)

    # The batch may exist already: a second one would be paid twice and never deleted.
    assert handler.hits == 1
    # Not a bad file: it waits in the inbox and is sent again later as a whole.
    assert type(raised.value) is ApiUnavailable
    assert raised.value.status == code
    # Only a 5xx can have followed a created batch; a 409 or 425 turned it away.
    assert raised.value.maybe_processed is (code >= 500)


def test_a_500_on_a_repeatable_request_is_repeated_and_then_fails_the_file():
    fake = FakeClaude()
    handler = Scripted(fake, "POST /v1/messages", status(500), status(500), status(500))

    with pytest.raises(ApiError) as raised:
        claude(handler).chat_json("system", "text", {"type": "object"}, "chat")

    assert handler.hits == 3
    assert type(raised.value) is ApiError and raised.value.status == 500


@pytest.mark.parametrize(
    "error, maybe_processed",
    [(httpx.ConnectError("refused"), False), (httpx.ConnectTimeout("slow"), False), (httpx.ReadTimeout("late"), True)],
)
def test_a_transport_error_on_batch_creation_says_whether_it_was_sent(error, maybe_processed):
    def handler(request):
        if f"{request.method} {request.url.path}" == "POST /v1/messages/batches":
            raise error
        return FakeClaude()(request)

    with pytest.raises(ApiUnavailable) as raised:
        claude(handler).submit_batch("/v1/messages", "ocr-model", LINES)
    assert raised.value.maybe_processed is maybe_processed


@pytest.mark.parametrize("code", [429, 529])
def test_a_rate_limit_or_overload_on_batch_creation_is_repeated(code):
    fake = FakeClaude()
    handler = Scripted(fake, "POST /v1/messages/batches", status(code))

    ids = claude(handler).submit_batch("/v1/messages", "ocr-model", LINES)

    assert handler.hits == 1 and ids["job"] == "msgbatch_0"
    assert list(fake.batches) == ["msgbatch_0"]


def test_a_spending_limit_on_batch_creation_still_pauses():
    limit = httpx.Response(400, json={"type": "error", "error": {"type": "invalid_request_error",
                                                                 "message": "Your credit balance is too low"}})
    handler = Scripted(FakeClaude(), "POST /v1/messages/batches", limit)

    with pytest.raises(ApiLimitError):
        claude(handler).submit_batch("/v1/messages", "ocr-model", LINES)
    assert handler.hits == 1


def test_a_gateway_error_on_a_status_poll_is_still_repeated():
    fake = FakeClaude()
    c = claude(fake)
    job = c.submit_batch("/v1/messages", "ocr-model", LINES)["job"]
    handler = Scripted(fake, f"GET /v1/messages/batches/{job}", status(502), status(504))
    c._http = httpx.Client(base_url="https://api.test/v1", transport=httpx.MockTransport(handler))

    assert c.wait_batch(job, poll_seconds=0, max_wait_seconds=60)["processing_status"] == "ended"
    assert handler.hits == 2


@pytest.mark.parametrize("code", [504, 500])
def test_a_gateway_error_on_batch_creation_keeps_the_file_waiting(tmp_path, code):
    src = tmp_path / "stack.pdf"
    make_pdf(src, 3)
    fake = FakeClaude(["a", "b", "c"])
    handler = Scripted(fake, "POST /v1/messages/batches", status(code), status(code), status(code))

    with pytest.raises(ApiError) as raised:
        run_ocr(src, tmp_path / "ocr", claude(handler), chunk_pages=50, concurrency=1,
                batch=BatchOptions(poll_seconds=0, max_wait_seconds=60))

    assert handler.hits == 1
    # An outage, not a bad file: the watcher leaves it in the inbox.
    assert unavailable_error_in(raised.value)
    state = tmp_path / "ocr" / BATCH_STATE
    assert not state.exists() or json.loads(state.read_text()) == []


def mistral_api(request: httpx.Request) -> httpx.Response:
    route = f"{request.method} {request.url.path}"
    if route == "POST /v1/files":
        return httpx.Response(200, json={"id": "file-in"})
    if route == "POST /v1/batch/jobs":
        return httpx.Response(200, json={"id": "job-1", "status": "QUEUED"})
    if request.method == "DELETE":
        return httpx.Response(200, json={"deleted": True})
    return httpx.Response(404, json={"message": route})


@pytest.mark.parametrize("route", ["POST /v1/files", "POST /v1/batch/jobs"])
def test_a_gateway_error_on_mistral_upload_or_job_creation_is_not_repeated(route):
    handler = Scripted(mistral_api, route, status(502), status(502), status(502))
    c = mistral(handler)

    with pytest.raises(ApiUnavailable):
        c.submit_batch("/v1/ocr", "ocr-model", [("a", c.ocr_body(b"%PDF"))])
    assert handler.hits == 1


# --- Answers that are not the JSON object asked for ------------------------------------


@pytest.mark.parametrize("answer", [httpx.Response(200, content=HTML, headers={"content-type": "text/html"}),
                                    httpx.Response(200, json=["not", "an", "object"])])
def test_a_proxy_page_instead_of_a_chat_answer_is_an_outage(answer):
    fake = FakeOpenAI()
    handler = Scripted(fake, "POST /v1/chat/completions", answer)

    c = openai_client(fake)
    c._http = httpx.Client(base_url="https://api.test/v1", transport=httpx.MockTransport(handler))
    with pytest.raises(ApiUnavailable) as raised:
        c.chat_json("s", "u", {"required": []}, "x")

    assert raised.value.provider == "openai"
    assert "guest network" not in str(raised.value)  # the body may hold document text: never quoted


def test_a_batch_creation_answer_without_an_id_is_an_outage():
    handler = Scripted(FakeClaude(), "POST /v1/messages/batches", httpx.Response(200, json={"type": "message_batch"}))

    with pytest.raises(ApiUnavailable):
        claude(handler).submit_batch("/v1/messages", "ocr-model", LINES)


@pytest.mark.parametrize("answer", [httpx.Response(200, content=HTML), httpx.Response(200, json="ended")])
def test_a_proxy_page_instead_of_a_batch_status_is_an_outage(answer):
    fake = FakeClaude()
    c = claude(fake)
    job = c.submit_batch("/v1/messages", "ocr-model", LINES)["job"]
    c._http = httpx.Client(base_url="https://api.test/v1",
                           transport=httpx.MockTransport(Scripted(fake, f"GET /v1/messages/batches/{job}", answer)))

    with pytest.raises(ApiUnavailable):
        c.wait_batch(job, poll_seconds=0, max_wait_seconds=60)


def test_a_proxy_page_instead_of_batch_results_is_an_outage():
    fake = FakeClaude()
    c = claude(fake)
    job = c.wait_batch(c.submit_batch("/v1/messages", "ocr-model", LINES)["job"], poll_seconds=0, max_wait_seconds=60)
    c._http = httpx.Client(base_url="https://api.test/v1", transport=httpx.MockTransport(
        Scripted(fake, f"GET /v1/messages/batches/{job['id']}/results", httpx.Response(200, content=HTML))))

    with pytest.raises(ApiUnavailable):
        c.batch_results(job)


def test_odd_batch_result_lines_are_skipped_not_fatal(counted):
    lines = [{"custom_id": "a", "result": "succeeded"}, {"result": {"type": "succeeded", "message": {}}},
             {"custom_id": "b", "result": {"type": "succeeded", "message": {"content": []}}}]
    results_route = "GET /v1/messages/batches/msgbatch_0/results"
    c = claude(Scripted(FakeClaude(), results_route,
                        httpx.Response(200, content="\n".join(json.dumps(line) for line in lines).encode())))

    assert c.batch_results({"id": "msgbatch_0", "results_url": "https://api.test/x"}) == {"b": {"content": []}}


def test_a_proxy_page_instead_of_the_mistral_upload_answer_is_an_outage():
    handler = Scripted(mistral_api, "POST /v1/files", httpx.Response(200, content=HTML))
    c = mistral(handler)

    with pytest.raises(ApiUnavailable):
        c.submit_batch("/v1/ocr", "ocr-model", [("a", c.ocr_body(b"%PDF"))])
    assert handler.hits == 1


def test_a_proxy_page_instead_of_mistral_results_is_an_outage():
    handler = Scripted(mistral_api, "GET /v1/files/file-out/content", httpx.Response(200, content=HTML))

    with pytest.raises(ApiUnavailable):
        mistral(handler).batch_results({"id": "job-1", "output_file": "file-out"})


def test_mistral_ocr_pages_that_are_not_objects_fail_the_chunk():
    with pytest.raises(ApiError):
        MistralClient.ocr_pages({"pages": ["page one"]})
