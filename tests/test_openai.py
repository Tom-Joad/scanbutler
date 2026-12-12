"""OpenAI and compatible servers next to Claude and Mistral: selection, the client, formats, fallbacks, pauses, key check."""

from __future__ import annotations

import io
import json
import logging
import threading

import httpx
import pytest
from PIL import Image

from scanbutler import __main__ as cli
from scanbutler import keycheck, pdfops
from scanbutler.config import AmbiguousProvider, ConfigError, Settings
from scanbutler.ocr import BatchOptions, run_ocr
from scanbutler.openai import Unusable, parse_json
from scanbutler.pause import PauseGates
from scanbutler.provider import ApiError, ApiLimitError, ApiUnavailable, Providers
from scanbutler.watcher import InboxWatcher

from .conftest import FakeBackend, make_pdf
from .fake_openai import FakeOpenAI, client

LOCAL = "http://ollama.test:11434/v1"
SCHEMA = {
    "type": "object",
    "properties": {"title": {"type": "string"}},
    "required": ["title"],
    "additionalProperties": False,
}


@pytest.fixture
def env(settings, monkeypatch):
    """The test settings with only OPENAI_API_KEY instead of MISTRAL_API_KEY."""
    monkeypatch.delenv("MISTRAL_API_KEY")
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai-key")
    return monkeypatch


@pytest.fixture
def fast(monkeypatch):
    """No backoff waits between retries."""
    monkeypatch.setattr("scanbutler.provider.ApiClient._back_off", lambda *a, **k: None)


# --- Which provider -------------------------------------------------------------


def test_only_the_openai_key_uses_openai_wherever_a_provider_is_used(env, monkeypatch):
    monkeypatch.setenv("API_ENABLED", "true")
    monkeypatch.setenv("OCRMYPDF_ENABLED", "true")
    settings = Settings.from_env()
    assert settings.profile("stacks").text_source == "openai"
    assert settings.profile("scanner").providers == ("openai",)  # tesseract text, OpenAI names
    assert settings.llm_provider == settings.api_provider == "openai"
    assert settings.openai_api_base == "https://api.openai.com/v1"
    assert settings.openai_ocr_model == settings.openai_llm_model == "gpt-6-luna"
    assert settings.openai_reasoning_effort == "low"
    assert "test-openai-key" not in repr(settings)


def test_a_local_server_without_a_key_is_set_up_by_its_base(settings, monkeypatch):
    monkeypatch.delenv("MISTRAL_API_KEY")
    monkeypatch.setenv("OPENAI_API_BASE", LOCAL + "/")
    settings = Settings.from_env()
    assert settings.openai_set_up and settings.openai_api_base == LOCAL
    assert settings.profile("stacks").text_source == "openai" and settings.llm_provider == "openai"
    # Not sent to compatible servers unless set: some reject it.
    assert settings.openai_reasoning_effort == ""
    built = keycheck.clients(settings)
    assert list(built) == ["openai"] and "authorization" not in built["openai"]._http.headers
    built.close()


def test_three_providers_without_a_choice_are_refused(env, monkeypatch):
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-claude-key")
    with pytest.raises(AmbiguousProvider) as error:
        Settings.from_env()
    message = str(error.value)
    assert "MISTRAL_API_KEY, ANTHROPIC_API_KEY and OPENAI_API_KEY are all set" in message
    assert "to mistral, claude or openai" in message and "LLM_PROVIDER" in message


def test_a_local_server_next_to_a_key_needs_a_choice(settings, monkeypatch):
    monkeypatch.setenv("OPENAI_API_BASE", LOCAL)
    with pytest.raises(AmbiguousProvider, match="MISTRAL_API_KEY and OPENAI_API_BASE are both set"):
        Settings.from_env()
    for name in ("LLM_PROVIDER", "STACKS_TEXT_SOURCE", "SCANNER_TEXT_SOURCE"):
        monkeypatch.setenv(name, "openai")
    monkeypatch.setenv("API_ENABLED", "true")
    monkeypatch.setenv("OCRMYPDF_ENABLED", "true")
    monkeypatch.setenv("API_TEXT_SOURCE", "mistral")
    settings = Settings.from_env()
    assert settings.profile("stacks").providers == ("openai",) and settings.api_provider == "mistral"


def test_openai_chosen_without_a_key_or_server(settings, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    with pytest.raises(ConfigError, match=r"OPENAI_API_KEY \(or OPENAI_API_BASE .*\) is not set; needed by: stacks, scanner$"):
        Settings.from_env()


def test_reasoning_effort_off_is_never_sent(env, monkeypatch):
    monkeypatch.setenv("OPENAI_REASONING_EFFORT", "off")
    assert Settings.from_env().openai_reasoning_effort == ""
    monkeypatch.setenv("OPENAI_REASONING_EFFORT", "")
    assert Settings.from_env().openai_reasoning_effort == "low"


def test_openai_settings_are_read(env, monkeypatch):
    monkeypatch.setenv("OPENAI_OCR_MODEL", "vision-model")
    monkeypatch.setenv("OPENAI_LLM_MODEL", "chat-model")
    monkeypatch.setenv("OPENAI_REASONING_EFFORT", "Medium")
    monkeypatch.setenv("OPENAI_TIMEOUT", "900")
    monkeypatch.setenv("OPENAI_MAX_RPS", "0")
    s = Settings.from_env()
    assert (s.openai_ocr_model, s.openai_llm_model, s.openai_reasoning_effort) == ("vision-model", "chat-model", "medium")
    assert (s.openai_timeout, s.openai_max_rps) == (900.0, 0.0)
    monkeypatch.setenv("OPENAI_TIMEOUT", "0")
    with pytest.raises(ConfigError, match="OPENAI_TIMEOUT"):
        Settings.from_env()


# --- The client -------------------------------------------------------------------


def test_chat_sends_a_strict_schema_and_the_key_and_counts_usage(counted):
    fake = FakeOpenAI()
    fake.answer = lambda body: {"choices": [{"finish_reason": "stop", "message": {"content": '{"title": "Rechnung"}'}}],
                                "usage": {"prompt_tokens": 100, "completion_tokens": 20, "prompt_tokens_details": {"cached_tokens": 30}}}

    assert client(fake, reasoning_effort="low").chat_json("system", "user", SCHEMA, "document_metadata") == {"title": "Rechnung"}

    body = fake.bodies[0]
    assert body["model"] == "llm-model" and body["reasoning_effort"] == "low"
    assert "temperature" not in body and "max_tokens" not in body
    assert body["response_format"] == {"type": "json_schema", "json_schema": {"name": "document_metadata", "schema": SCHEMA, "strict": True}}
    assert body["messages"] == [{"role": "system", "content": "system"}, {"role": "user", "content": "user"}]
    assert fake.headers[0]["authorization"] == "Bearer key"
    assert counted() == {"openai": {"llm-model": {"direct": {"input": 70, "output": 20, "cache_read": 30, "cache_write": 0, "pages": 0}}}}


def test_without_a_key_no_authorization_header_is_sent():
    fake = FakeOpenAI()
    client(fake, key="").chat_json("s", "[]", {"required": ["pages"]}, "page_boundaries")
    assert "authorization" not in fake.headers[0]
    assert "reasoning_effort" not in fake.bodies[0]


def test_a_refused_json_schema_falls_back_to_json_object_and_stays_there(caplog):
    fake = FakeOpenAI()
    fake.refuse_formats = {"json_schema"}
    c = client(fake)

    with caplog.at_level(logging.WARNING):
        c.chat_json("system", "[]", {"required": ["pages"]}, "page_boundaries")
        c.chat_json("system", "[]", {"required": ["pages"]}, "page_boundaries")

    assert [b.get("response_format", {}).get("type") for b in fake.bodies] == ["json_schema", "json_object", "json_object"]
    assert "matching this JSON schema" in fake.bodies[1]["messages"][0]["content"]
    assert sum("answer format refused" in r.message for r in caplog.records) == 1


def test_a_refused_schema_steps_down_only_for_that_schema():
    fake = FakeOpenAI()
    c = client(fake)
    original = fake.__call__

    def refuse_boundaries(request):
        body = json.loads(request.read())
        if (body.get("response_format") or {}).get("json_schema", {}).get("name") == "page_boundaries":
            return httpx.Response(400, json={"error": {"message": "Invalid schema for response_format 'page_boundaries'"}})
        return original(request)

    c._http = httpx.Client(base_url="https://api.test/v1", transport=httpx.MockTransport(refuse_boundaries))
    c.chat_json("s", "[]", {"required": ["pages"]}, "page_boundaries")
    c.chat_json("s", "u ---\nLETTER Rechnung", SCHEMA, "document_metadata")

    assert [b.get("response_format", {}).get("type") for b in fake.bodies] == ["json_object", "json_schema"]


def test_a_server_without_json_modes_gets_text_and_fenced_answers_are_read():
    fake = FakeOpenAI()
    fake.refuse_formats = {"json_schema", "json_object"}
    fake.fenced = True

    answer = client(fake).chat_json("s", "[]", {"required": ["pages"]}, "page_boundaries")

    assert answer == {"pages": []}
    assert "response_format" not in fake.bodies[-1]
    assert len(fake.bodies) == 3


def test_a_400_about_something_else_is_not_a_format_problem():
    def handler(request):
        return httpx.Response(400, json={"error": {"message": "This model's maximum context length is 8192 tokens", "code": "context_length_exceeded"}})

    with pytest.raises(ApiError) as error:
        client(handler).chat_json("s", "u", SCHEMA, "x")
    assert error.value.status == 400 and not isinstance(error.value, (ApiUnavailable, ApiLimitError))


def test_a_malformed_answer_is_asked_once_more_then_fails():
    fake = FakeOpenAI()
    fake.malformed = 1
    assert client(fake).chat_json("s", "[]", {"required": ["pages"]}, "page_boundaries") == {"pages": []}
    fake.malformed = 2
    with pytest.raises(Unusable, match="not a JSON object"):
        client(fake).chat_json("s", "[]", {"required": ["pages"]}, "page_boundaries")


def test_a_refused_chat_is_not_asked_again():
    fake = FakeOpenAI()
    fake.answer = lambda body: {"choices": [{"finish_reason": "stop", "message": {"content": None, "refusal": "no"}}]}
    with pytest.raises(Unusable, match="refusal"):
        client(fake).chat_json("s", "u", SCHEMA, "x")
    assert fake.calls == ["POST /chat/completions"]


@pytest.mark.parametrize(
    "text, expected",
    [
        ('{"title": "A"}', {"title": "A"}),
        ('```json\n{"title": "A"}\n```', {"title": "A"}),
        ('Sure! {"title": "A"} Hope that helps.', {"title": "A"}),
    ],
)
def test_parse_json_finds_the_object(text, expected):
    assert parse_json(text, SCHEMA, "x") == expected


@pytest.mark.parametrize(
    "text",
    [
        '<think>The schema wants {title}.</think>\n{"title": "A"}',
        'Notes {not json} then {"title": "A"}',
    ],
)
def test_parse_json_skips_thinking_and_stray_braces(text):
    assert parse_json(text, SCHEMA, "x") == {"title": "A"}


@pytest.mark.parametrize("text", ["[1, 2]", '{"other": 1}', "no json", ""])
def test_parse_json_refuses_what_does_not_fit(text):
    with pytest.raises(Unusable):
        parse_json(text, SCHEMA, "x")


@pytest.mark.parametrize(
    "status, body, limit",
    [
        (401, {"error": {"message": "Incorrect API key provided", "code": "invalid_api_key"}}, True),
        (402, {"error": {"message": "Insufficient credits", "code": 402}}, True),  # OpenRouter
        (403, {"error": {"message": "Country not supported", "code": "unsupported_country_region_territory"}}, True),
        (429, {"error": {"message": "You exceeded your current quota", "type": "insufficient_quota", "code": "insufficient_quota"}}, True),
        # Gemini's per-minute quota is its rate limit: retried.
        (429, [{"error": {"code": 429, "message": "Resource has been exhausted (e.g. check quota).", "status": "RESOURCE_EXHAUSTED"}}], False),
        # OpenAI's rate-limit message names the billing page; the code decides.
        (429, {"error": {"message": "Rate limit reached. Add a payment method at https://platform.openai.com/account/billing", "type": "requests", "code": "rate_limit_exceeded"}}, False),
        (429, {"error": {"message": "Your credit balance is too low"}}, True),  # no code: the message decides
        (429, {"error": {"message": "Too many requests"}}, False),
        (429, {"error": {"message": "Rate limit reached for requests", "type": "requests", "code": "rate_limit_exceeded"}}, False),
        (400, {"error": {"message": "Invalid image"}}, False),
        (400, [{"error": {"code": 400, "message": "API key not valid. Please pass a valid API key.", "status": "INVALID_ARGUMENT"}}], True),  # Gemini
    ],
)
def test_limit_responses(status, body, limit):
    assert client(FakeOpenAI()).is_limit_response(httpx.Response(status, json=body)) is limit
    assert client(FakeOpenAI()).is_limit_response(httpx.Response(429, content=b"<html>busy</html>")) is False


def test_a_rate_limit_is_retried(fast):
    fake = FakeOpenAI()
    fake.rate_limited = 1
    assert client(fake).chat_json("s", "[]", {"required": ["pages"]}, "page_boundaries") == {"pages": []}
    assert fake.calls == ["POST /chat/completions"] * 2


def test_a_spent_quota_raises_a_limit_error_for_openai():
    fake = FakeOpenAI()
    fake.status, fake.error_code = 429, "insufficient_quota"
    with pytest.raises(ApiLimitError) as error:
        client(fake).chat_json("s", "u", SCHEMA, "x")
    assert error.value.provider == "openai"
    assert fake.calls == ["POST /chat/completions"]  # not retried


def test_a_server_that_stays_down_is_unavailable(fast):
    fake = FakeOpenAI()
    fake.status = 503
    with pytest.raises(ApiUnavailable):
        client(fake).chat_json("s", "u", SCHEMA, "x")


# --- Page text ---------------------------------------------------------------------


TEXTS = [f"page text {i}" for i in range(5)]


def test_pages_are_rendered_as_jpegs_no_larger_than_needed(tmp_path):
    make_pdf(tmp_path / "two.pdf", 2)
    jpegs = pdfops.page_jpegs((tmp_path / "two.pdf").read_bytes(), 200, 2048)
    assert len(jpegs) == 2
    with Image.open(io.BytesIO(jpegs[0])) as image:
        # A4 at 200 dpi would be 2339 px high: rendered at 2048 instead.
        assert image.format == "JPEG" and 2040 <= max(image.size) <= 2048


def test_ocr_goes_direct_even_in_batch_mode_and_reads_every_page(tmp_path, counted):
    fake = FakeOpenAI(TEXTS)
    make_pdf(tmp_path / "stack.pdf", len(TEXTS))

    pages = run_ocr(tmp_path / "stack.pdf", tmp_path / "ocr", client(fake), 50, 1, BatchOptions(poll_seconds=0))

    assert [p.markdown for p in pages] == TEXTS
    assert fake.calls == ["POST /chat/completions"] * len(TEXTS)
    content = fake.bodies[0]["messages"][1]["content"]
    assert content[0]["type"] == "image_url" and content[0]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert fake.bodies[0]["model"] == "ocr-model"
    assert fake.bodies[0]["response_format"]["json_schema"]["name"] == "page_text"
    assert sorted(path.name for path in (tmp_path / "ocr").iterdir()) == [f"chunk_{i:05d}_1.json" for i in range(5)]
    assert counted()["openai"]["ocr-model"]["direct"]["output"] == 20 * len(TEXTS)


@pytest.mark.parametrize("switch", ["refuse", "cut_off"])
def test_an_unusable_page_is_marked_unread_not_failed(tmp_path, caplog, switch):
    fake = FakeOpenAI(TEXTS)
    setattr(fake, switch, True)
    make_pdf(tmp_path / "stack.pdf", 2)

    with caplog.at_level(logging.WARNING):
        pages = run_ocr(tmp_path / "stack.pdf", tmp_path / "ocr", client(fake), 50, 1)

    assert all(p.unread for p in pages)
    assert "openai page text unusable" in caplog.text
    assert TEXTS[0] not in caplog.text  # never the content


def test_stacks_split_and_name_with_openai(env, monkeypatch):
    settings = Settings.from_env()  # OCR_MODE=batch by default: OpenAI goes direct
    assert settings.ocr_mode == "batch"
    profile = settings.profile("stacks")
    profile.inbox.mkdir(parents=True)
    make_pdf(profile.inbox / "stack.pdf", 4)
    fake = FakeOpenAI(["LETTER Rechnung\nBetrag 42 EUR", "more text on page two", "LETTER Befund\nLabor vom Mai", "more text on page four"])
    watcher = InboxWatcher(settings, profile, Providers(openai=client(fake)), threading.Event())

    watcher.poll_once()

    assert sorted(p.name for p in profile.output.rglob("*.pdf")) == ["Befund undated.pdf", "Rechnung undated.pdf"]
    assert set(fake.calls) == {"POST /chat/completions"}


def test_an_openai_limit_pauses_only_inputs_that_call_openai(env, monkeypatch):
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    monkeypatch.setenv("STACKS_TEXT_SOURCE", "mistral")
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("SCANNER_NAMING", "off")
    monkeypatch.setenv("OCRMYPDF_ENABLED", "true")
    settings = Settings.from_env()
    gates = PauseGates.per_provider(1800)
    fake = FakeOpenAI()
    fake.status = 402

    stacks = settings.profile("stacks")
    stacks.inbox.mkdir(parents=True)
    make_pdf(stacks.inbox / "stack.pdf", 2)
    backend = Providers(mistral=FakeBackend(["LETTER Rechnung über 42 EUR", "Seite zwei der Rechnung"]), openai=client(fake))
    watcher = InboxWatcher(settings, stacks, backend, threading.Event(), gate=gates)
    monkeypatch.setattr("scanbutler.pipeline.pdfops.make_searchable", lambda src, dst, *a, **k: dst.write_bytes(src.read_bytes()))

    watcher.poll_once()

    assert gates.get("openai").paused and not gates.get("mistral").paused
    assert (stacks.inbox / "stack.pdf").exists()
    assert gates.status()["pause_reason"].startswith("/chat/completions: HTTP 402")


# --- Line correction (HTTP API) --------------------------------------------------------


def test_the_api_plugin_builds_an_openai_client_and_corrects_lines(tmp_path):
    from scanbutler import ocr_plugin

    built = ocr_plugin.client_from_env({
        ocr_plugin.HYBRID_PROVIDER: "openai", "OPENAI_API_KEY": "", "OPENAI_API_BASE": LOCAL,
        "OPENAI_OCR_MODEL": "vision", "OPENAI_TIMEOUT": "60", "OPENAI_MAX_RPS": "2", "OPENAI_REASONING_EFFORT": "",
    })
    assert (built.provider, built.ocr_model, str(built._http.base_url)) == ("openai", "vision", LOCAL + "/")
    built.close()

    fake = FakeOpenAI()
    image = tmp_path / "page.png"
    Image.new("L", (300, 400), 255).save(image)
    c = client(fake)
    reading, digest = ocr_plugin.line_page(image, tmp_path, ["1: Ei@r vcrq;"], ask=c.correct_lines, provider="openai")

    assert digest.startswith("openai-") and (tmp_path / f"{digest}.json").exists()
    assert reading["markdown"] == "Handgeschriebene Notiz Zimtschnecken\nEi@r vcrq;"
    assert fake.bodies[0]["response_format"]["json_schema"]["name"] == "line_correction"


def test_the_api_hands_the_openai_settings_to_the_plugin(env, monkeypatch, tmp_path):
    from scanbutler import api

    monkeypatch.setenv("API_ENABLED", "true")
    monkeypatch.setenv("OCRMYPDF_ENABLED", "true")
    settings = Settings.from_env()
    seen = {}
    monkeypatch.setattr(api.pdfops, "make_searchable", lambda src, dst, *a, env, **k: (seen.update(env), dst.write_bytes(src.read_bytes())))
    monkeypatch.setattr(api, "_result_json", lambda job, folder, pdf: {"pages": []})
    folder = tmp_path / "job"
    folder.mkdir()
    make_pdf(folder / "input.pdf", 1)

    api.process({"id": "j", "kind": "pdf", "filename": "x.pdf"}, folder, settings)

    assert seen["SCANBUTLER_HYBRID_PROVIDER"] == "openai"
    assert seen["OPENAI_API_KEY"] == "test-openai-key" and seen["OPENAI_OCR_MODEL"] == "gpt-6-luna"
    assert seen["SCANBUTLER_RATE_FILE"].endswith("openai.rate")


# --- Key check -------------------------------------------------------------------------


def _check(settings, fake, caplog) -> bool:
    caplog.set_level(logging.INFO, logger="scanbutler")
    built = keycheck.clients(settings)
    for c in built.values():
        http = c._http
        c._http = httpx.Client(base_url=http.base_url, headers=http.headers, transport=httpx.MockTransport(fake))
        http.close()
    return keycheck.check(settings, built)


def _events(caplog):
    return [(r.levelname, r.getMessage(), getattr(r, "model", None), getattr(r, "reason", None))
            for r in caplog.records if r.name == "scanbutler"]


def test_key_check_ok(env, monkeypatch, caplog):
    fake = FakeOpenAI()
    assert _check(Settings.from_env(), fake, caplog)
    assert fake.calls == ["GET /models/gpt-6-luna"]
    assert fake.headers[0]["authorization"] == "Bearer test-openai-key"
    assert _events(caplog) == [("INFO", "api_key_ok", "gpt-6-luna", None)]
    assert "test-openai-key" not in caplog.text


@pytest.mark.parametrize("status", [401, 403])
def test_key_check_rejected_key_stops(env, monkeypatch, caplog, status):
    fake = FakeOpenAI()
    fake.status = status
    assert not _check(Settings.from_env(), fake, caplog)
    assert _events(caplog)[0][:2] == ("ERROR", "api_key_invalid")


@pytest.mark.parametrize("answer", ["model_not_found", "ollama"])
def test_key_check_unknown_model_stops(env, monkeypatch, caplog, answer):
    monkeypatch.setenv("OPENAI_LLM_MODEL", "unknown-model")
    fake = FakeOpenAI()
    fake.models_404 = answer
    assert not _check(Settings.from_env(), fake, caplog)
    assert ("ERROR", "model_unknown", "unknown-model", None) in _events(caplog)


def test_key_check_a_404_without_openais_answer_only_warns(settings, monkeypatch, caplog):
    monkeypatch.delenv("MISTRAL_API_KEY")
    monkeypatch.setenv("OPENAI_API_BASE", LOCAL)
    monkeypatch.setenv("OPENAI_LLM_MODEL", "unknown-model")
    monkeypatch.setenv("OPENAI_OCR_MODEL", "unknown-model")
    fake = FakeOpenAI()
    fake.models_404 = "plain"
    assert _check(Settings.from_env(), fake, caplog)
    assert _events(caplog) == [("WARNING", "api_key_unchecked", None, "http_404")]
    assert "authorization" not in fake.headers[0]


def test_key_check_geminis_wrong_key_stops(env, monkeypatch, caplog):
    def handler(request):
        return httpx.Response(400, json=[{"error": {"code": 400, "message": "API key not valid. Please pass a valid API key.", "status": "INVALID_ARGUMENT"}}])

    assert not _check(Settings.from_env(), handler, caplog)
    assert _events(caplog)[0][:2] == ("ERROR", "api_key_invalid")


def test_key_check_geminis_unknown_model_stops(env, monkeypatch, caplog):
    def handler(request):
        name = request.url.path.rsplit("/", 1)[1]
        return httpx.Response(404, json=[{"error": {"code": 404, "message": f"models/{name} is not found for API version v1main", "status": "NOT_FOUND"}}])

    assert not _check(Settings.from_env(), handler, caplog)
    assert _events(caplog)[0] == ("ERROR", "model_unknown", "gpt-6-luna", None)


@pytest.mark.parametrize("status, reason", [(500, "http_500"), (429, "http_429")])
def test_key_check_other_answers_warn_and_start(env, monkeypatch, caplog, status, reason):
    fake = FakeOpenAI()
    fake.status = status
    assert _check(Settings.from_env(), fake, caplog)
    assert _events(caplog) == [("WARNING", "api_key_unchecked", None, reason)]


def test_key_check_timeout_warns_and_starts(env, monkeypatch, caplog):
    def handler(request):
        raise httpx.ReadTimeout("slow", request=request)

    assert _check(Settings.from_env(), handler, caplog)
    assert _events(caplog) == [("WARNING", "api_key_unchecked", None, "timeout")]
