"""Claude next to Mistral: provider selection, the client, batches, fallbacks, pauses."""

from __future__ import annotations

import json
import logging
import threading

import httpx
import pytest

from scanbutler import __main__ as cli
from scanbutler.claude import MAX_CHUNK_PAGES, Unusable
from scanbutler.config import AmbiguousProvider, ConfigError, Settings
from scanbutler.ocr import BATCH_STATE, BatchOptions, run_ocr
from scanbutler.pause import PauseGates
from scanbutler.provider import ApiLimitError, Providers
from scanbutler.watcher import InboxWatcher

from .conftest import FakeBackend, make_pdf
from .fake_claude import FakeClaude, client
from .test_paperless import FakePaperless

OPTIONS = BatchOptions(poll_seconds=0, max_wait_seconds=60)


@pytest.fixture
def env(settings, monkeypatch):
    """The test settings with only ANTHROPIC_API_KEY instead of MISTRAL_API_KEY."""
    monkeypatch.delenv("MISTRAL_API_KEY")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-claude-key")
    return monkeypatch


# --- Which provider -------------------------------------------------------------


def test_only_the_mistral_key_keeps_everything_as_before(settings):
    assert settings.profile("stacks").text_source == "mistral"
    assert settings.llm_provider == "mistral"
    assert settings.profile("stacks").providers == ("mistral",)
    assert settings.profile("scanner").providers == ("mistral",)  # tesseract text, Mistral names


def test_only_the_anthropic_key_uses_claude_wherever_a_provider_is_used(env, monkeypatch):
    monkeypatch.setenv("API_ENABLED", "true")
    monkeypatch.setenv("OCRMYPDF_ENABLED", "true")
    settings = Settings.from_env()
    assert settings.profile("stacks").text_source == "claude"
    assert settings.profile("stacks").providers == ("claude",)
    assert settings.profile("scanner").text_source == "tesseract"
    assert settings.llm_provider == "claude"
    assert settings.api_provider == "claude"


def test_both_keys_without_a_choice_are_refused(env, monkeypatch):
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    with pytest.raises(AmbiguousProvider) as error:
        Settings.from_env()
    # Without ocrmypdf the scanner has no Tesseract text either.
    for name in ("LLM_PROVIDER", "STACKS_TEXT_SOURCE", "SCANNER_TEXT_SOURCE"):
        assert name in str(error.value)


def test_both_keys_with_explicit_settings_are_allowed(env, monkeypatch):
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    monkeypatch.setenv("STACKS_TEXT_SOURCE", "claude")
    monkeypatch.setenv("LLM_PROVIDER", "claude")
    monkeypatch.setenv("API_ENABLED", "true")
    monkeypatch.setenv("OCRMYPDF_ENABLED", "true")
    monkeypatch.setenv("API_TEXT_SOURCE", "mistral")
    monkeypatch.setenv("PAPERLESS_URL", "http://paperless.test:8000")
    monkeypatch.setenv("PAPERLESS_TOKEN", "t")
    monkeypatch.setenv("PAPERLESS_TEXT_SOURCE", "claude")
    settings = Settings.from_env()
    assert settings.profile("paperless").providers == ("claude",)
    assert settings.api_provider == "mistral"
    assert settings.profile("stacks").providers == ("claude",)


def test_a_chosen_provider_needs_its_key(settings, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "claude")
    with pytest.raises(ConfigError, match="ANTHROPIC_API_KEY is not set; needed by: stacks, scanner"):
        Settings.from_env()


@pytest.mark.parametrize(
    "name, value",
    [("STACKS_TEXT_SOURCE", "gemini"), ("LLM_PROVIDER", "tesseract"), ("ANTHROPIC_EFFORT", "none"),
     ("ANTHROPIC_INFERENCE_GEO", "eu")],
)
def test_invalid_provider_settings(env, monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ConfigError, match=name):
        Settings.from_env()


def test_the_init_check_tells_an_unchosen_provider_apart(env, monkeypatch, capsys):
    # Exit code 3 makes the container's init step print the WARNING.
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    assert cli.main(["check-config"]) == 3
    assert "LLM_PROVIDER" in capsys.readouterr().err
    monkeypatch.setenv("LLM_PROVIDER", "banana")
    assert cli.main(["check-config"]) == 2


def test_both_keys_without_a_choice_warn_and_process_nothing(env, monkeypatch, capsys):
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")

    assert cli.main(["process", "/nonexistent.pdf"]) == 2

    lines = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    assert [line["level"] for line in lines] == ["WARNING", "ERROR"]
    assert lines[1]["event"] == "config_invalid" and "LLM_PROVIDER" in lines[1]["reason"]


def test_starting_line_names_the_provider_per_input(env, monkeypatch, capsys):
    monkeypatch.setenv("STACKS_TEXT_SOURCE", "tesseract")
    monkeypatch.setenv("OCRMYPDF_ENABLED", "true")
    monkeypatch.setattr(cli, "prepare_languages", lambda settings: settings)
    monkeypatch.setattr(cli, "rebuild", lambda work, settings, backend: [])

    cli.main(["rebuild", "somewhere"])

    starting = next(json.loads(l) for l in capsys.readouterr().err.splitlines() if '"starting"' in l)
    assert starting["providers"] == {"stacks": {"text": "tesseract", "llm": "claude"}, "scanner": {"text": "tesseract", "llm": "claude"}}


# --- The client -------------------------------------------------------------------


def test_chat_sends_effort_and_schema_without_sampling_parameters(counted):
    sent = []

    def handler(request):
        sent.append(json.loads(request.read()))
        return FakeClaude()(request)

    c = client(handler, inference_geo="us")
    answer = c.chat_json("system", "--- page 1 ---\nLETTER Invoice", {"type": "object", "properties": {"title": {}}}, "document_metadata")

    assert answer["title"] == "Invoice"
    body = sent[0]
    assert body["output_config"]["effort"] == "low" and body["output_config"]["format"]["type"] == "json_schema"
    assert "temperature" not in body and "top_p" not in body
    assert body["inference_geo"] == "us"
    # The instructions are cached for the next document; the document itself is not.
    assert body["system"] == [{"type": "text", "text": "system", "cache_control": {"type": "ephemeral"}}]
    assert "cache_control" not in body["messages"][0]["content"][0]
    assert counted() == {"claude": {"llm-model": {"direct": {"input": 100, "output": 20, "cache_read": 0, "cache_write": 0, "pages": 0}}}}


def test_a_refused_chat_is_not_parsed():
    fake = FakeClaude()
    fake.answer = lambda params: {"content": [{"type": "text", "text": "{}"}], "stop_reason": "refusal", "stop_details": {"category": "bio"}}
    with pytest.raises(Unusable, match="refusal"):
        client(fake).chat_json("s", "u", {}, "x")
    assert fake.calls == ["POST /messages"]  # not asked again


def test_a_cut_off_chat_is_asked_once_more():
    fake = FakeClaude()
    answers = iter([{"content": [], "stop_reason": "max_tokens"}, {"content": [{"type": "text", "text": '{"a": 1}'}], "stop_reason": "end_turn"}])
    fake.answer = lambda params: next(answers)
    assert client(fake).chat_json("s", "u", {}, "x") == {"a": 1}


@pytest.mark.parametrize(
    "status, body, limit",
    [
        (400, {"type": "error", "error": {"type": "invalid_request_error", "message": "Your credit balance is too low to access the Anthropic API."}}, True),
        (400, {"type": "error", "error": {"type": "invalid_request_error", "message": "max_tokens: too large"}}, False),
        (401, {"type": "error", "error": {"type": "authentication_error", "message": "invalid x-api-key"}}, True),
        (429, {"type": "error", "error": {"type": "rate_limit_error", "message": "Number of request tokens has exceeded your per-minute rate limit"}}, False),
    ],
)
def test_limit_responses(status, body, limit):
    assert client(FakeClaude()).is_limit_response(httpx.Response(status, json=body)) is limit


def test_a_spending_limit_raises_a_limit_error_for_claude():
    def handler(request):
        return httpx.Response(400, json={"type": "error", "error": {"type": "invalid_request_error", "message": "Your credit balance is too low"}})

    with pytest.raises(ApiLimitError) as error:
        client(handler).chat_json("s", "u", {}, "x")
    assert error.value.provider == "claude"


# --- Page text, batches, fallbacks ------------------------------------------------------


TEXTS = [f"page text {i}" for i in range(12)]


def ocr(tmp_path, fake, batch=OPTIONS, pages=len(TEXTS)):
    src = tmp_path / "stack.pdf"
    if not src.exists():
        make_pdf(src, pages)
    return run_ocr(src, tmp_path / "ocr", client(fake), chunk_pages=50, concurrency=1, batch=batch)


def test_batch_reads_every_page_and_deletes_the_batch(tmp_path, counted):
    fake = FakeClaude(TEXTS)

    pages = ocr(tmp_path, fake)

    assert [p.markdown for p in pages] == TEXTS
    assert not any(p.unread for p in pages)
    # OCR_CHUNK_PAGES=50 is capped for Claude: 12 pages in chunks of 5.
    assert len(fake.batches["msgbatch_0"]["requests"]) == -(-len(TEXTS) // MAX_CHUNK_PAGES)
    assert fake.deleted == ["msgbatch_0"]
    # Batch requests run spread out: their cached instructions are kept for an hour.
    assert all(r["params"]["system"][0]["cache_control"] == {"type": "ephemeral", "ttl": "1h"} for r in fake.batches["msgbatch_0"]["requests"])
    assert "POST /messages" not in fake.calls  # nothing at full price
    assert not (tmp_path / "ocr" / BATCH_STATE).exists()
    # Counted as batch tokens, under the OCR model, once per chunk.
    chunks = len(fake.batches["msgbatch_0"]["requests"])
    assert counted() == {"claude": {"ocr-model": {"batch": {"input": 100 * chunks, "output": 20 * chunks, "cache_read": 0, "cache_write": 0, "pages": 0}}}}


def test_restart_resumes_the_batch_instead_of_paying_again(tmp_path, monkeypatch):
    fake = FakeClaude(TEXTS)
    fake.polls_until_ended = 10**6

    class Stop(Exception):
        pass

    def crash(_):
        raise Stop  # the process dies while waiting

    with monkeypatch.context() as patch:
        patch.setattr("scanbutler.claude.time.sleep", crash)
        with pytest.raises(Stop):
            ocr(tmp_path, fake)
    state = json.loads((tmp_path / "ocr" / BATCH_STATE).read_text())
    assert [job["job"] for job in state] == ["msgbatch_0"]

    fake.polls_until_ended = 1
    pages = ocr(tmp_path, fake)

    assert [p.markdown for p in pages] == TEXTS
    assert list(fake.batches) == ["msgbatch_0"]  # nothing submitted again
    assert fake.deleted == ["msgbatch_0"]


def test_an_errored_batch_request_is_read_directly(tmp_path):
    fake = FakeClaude(TEXTS)
    fake.errored = {"chunk-00005"}

    pages = ocr(tmp_path, fake)

    assert [p.markdown for p in pages] == TEXTS
    assert fake.calls.count("POST /messages") == 1


def test_a_refused_chunk_is_marked_unread_not_failed(tmp_path, caplog):
    fake = FakeClaude(TEXTS)
    fake.refuse = {5}
    fake.skip_pages = {11}

    with caplog.at_level(logging.WARNING):
        pages = ocr(tmp_path, fake, batch=None)

    assert [p.index for p in pages if p.unread] == [5, 6, 7, 8, 9, 11]
    assert pages[4].markdown == TEXTS[4] and pages[10].markdown == TEXTS[10]
    assert sum("ocr pages unread, using the text layer" in r.message for r in caplog.records) == 2


def test_paperless_with_claude_replaces_the_content_and_falls_back_to_tesseract(env, monkeypatch):
    monkeypatch.setenv("PAPERLESS_URL", "http://paperless.test:8000")
    monkeypatch.setenv("PAPERLESS_TOKEN", "t")
    monkeypatch.setenv("PAPERLESS_TEXT_SOURCE", "claude")
    settings = Settings.from_env()
    profile = settings.profile("paperless")
    profile.inbox.mkdir(parents=True)
    make_pdf(profile.inbox / "lab.pdf", 7)
    fake = FakeClaude([f"Seite {i}" for i in range(7)])
    fake.refuse = {6}  # OCR_CHUNK_PAGES=3 in the tests: the third chunk, page 7
    paperless = FakePaperless()
    watcher = InboxWatcher(settings, profile, Providers(claude=client(fake)), threading.Event(), paperless=paperless)

    watcher.poll_once()

    # The test PDF has no text layer: Tesseract's text of the refused pages is empty.
    assert paperless.contents == [(42, "\n\n".join(f"Seite {i}" for i in range(6)))]
    assert fake.deleted == ["msgbatch_0"]
    assert (profile.archive / "lab.pdf").exists()


def test_stacks_split_and_name_with_claude(env, settings, monkeypatch):
    monkeypatch.setenv("OCR_MODE", "direct")
    settings = Settings.from_env()
    profile = settings.profile("stacks")
    profile.inbox.mkdir(parents=True)
    make_pdf(profile.inbox / "stack.pdf", 4)
    fake = FakeClaude(["LETTER Rechnung\nBetrag 42 EUR", "more text on page two", "LETTER Befund\nLabor vom Mai", "more text on page four"])
    watcher = InboxWatcher(settings, profile, Providers(claude=client(fake)), threading.Event())

    watcher.poll_once()

    assert sorted(p.name for p in profile.output.rglob("*.pdf")) == ["Befund undated.pdf", "Rechnung undated.pdf"]


# --- Pauses per provider ------------------------------------------------------------------


def test_a_claude_limit_pauses_only_inputs_that_call_claude(env, monkeypatch):
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    monkeypatch.setenv("STACKS_TEXT_SOURCE", "mistral")
    monkeypatch.setenv("LLM_PROVIDER", "claude")
    monkeypatch.setenv("SCANNER_NAMING", "off")
    monkeypatch.setenv("OCRMYPDF_ENABLED", "true")
    settings = Settings.from_env()
    gates = PauseGates.per_provider(1800)

    def limited(request):
        return httpx.Response(400, json={"type": "error", "error": {"type": "invalid_request_error", "message": "credit balance is too low"}})

    stacks = settings.profile("stacks")
    stacks.inbox.mkdir(parents=True)
    make_pdf(stacks.inbox / "stack.pdf", 2)
    backend = Providers(mistral=FakeBackend(["LETTER Rechnung über 42 EUR", "Seite zwei der Rechnung"]), claude=client(limited))
    watcher = InboxWatcher(settings, stacks, backend, threading.Event(), gate=gates)
    monkeypatch.setattr("scanbutler.pipeline.pdfops.make_searchable", lambda src, dst, *a, **k: dst.write_bytes(src.read_bytes()))

    watcher.poll_once()

    assert gates.get("claude").paused and not gates.get("mistral").paused
    assert (stacks.inbox / "stack.pdf").exists()
    assert gates.status()["pause_reason"].startswith("/messages: HTTP 400")
    # The scanner without naming calls no provider: it is not held up.
    scanner = InboxWatcher(settings, settings.profile("scanner"), backend, threading.Event(), gate=gates)
    assert scanner.gates == [] and scanner._may_start()


def test_mistral_is_named_in_the_starting_line_without_a_warning(env, monkeypatch, capsys):
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    monkeypatch.setenv("API_ENABLED", "true")
    monkeypatch.setenv("OCRMYPDF_ENABLED", "true")
    monkeypatch.setattr(cli, "prepare_languages", lambda settings: settings)
    monkeypatch.setattr(cli, "rebuild", lambda work, settings, backend: [])

    cli.main(["rebuild", "somewhere"])

    lines = [json.loads(l) for l in capsys.readouterr().err.splitlines()]
    starting = next(l for l in lines if l["event"] == "starting")
    assert starting["providers"]["stacks"] == {"text": "mistral", "llm": "mistral"}
    assert starting["providers"]["api"] == {"text": "tesseract+mistral"}
    assert not [l for l in lines if l["level"] == "WARNING"]
