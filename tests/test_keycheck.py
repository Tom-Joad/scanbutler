"""The key check at start: every outcome against a fake, never the real services."""

from __future__ import annotations

import logging

import httpx
import pytest

from scanbutler import __main__ as cli
from scanbutler import keycheck
from scanbutler.config import Settings

KEY = "sk-test-secret-key"


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    monkeypatch.setattr(keycheck.time, "sleep", lambda _: None)


def make_settings(monkeypatch, tmp_path, provider="claude", **env) -> Settings:
    used, other = ("ANTHROPIC_API_KEY", "MISTRAL_API_KEY") if provider == "claude" else ("MISTRAL_API_KEY", "ANTHROPIC_API_KEY")
    monkeypatch.delenv(other, raising=False)
    monkeypatch.setenv(used, KEY)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("WORK_DIR", str(tmp_path / "work"))
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return Settings.from_env()


def claude_settings(monkeypatch, tmp_path, **env) -> Settings:
    return make_settings(monkeypatch, tmp_path, "claude", **env)


def mistral_settings(monkeypatch, tmp_path, **env) -> Settings:
    return make_settings(monkeypatch, tmp_path, "mistral", **env)


def clients(settings, handler):
    """The service's own clients, talking to `handler` instead of the network."""
    built = keycheck.clients(settings)
    for client in built.values():
        http = client._http
        client._http = httpx.Client(base_url=http.base_url, headers=http.headers, transport=httpx.MockTransport(handler))
        http.close()
    return built


def events(caplog) -> list[tuple[str, str, dict]]:
    fields = ("provider", "model", "status", "reason", "retires_at", "lifecycle")
    return [
        (r.levelname, r.getMessage(), {f: getattr(r, f) for f in fields if hasattr(r, f)})
        for r in caplog.records
        if r.name == "scanbutler"
    ]


def run(settings, handler, caplog) -> bool:
    caplog.set_level(logging.INFO, logger="scanbutler")
    ok = keycheck.check(settings, clients(settings, handler))
    assert KEY not in caplog.text
    return ok


# --- Claude ------------------------------------------------------------------------


def test_claude_ok_sends_the_key_version_and_user_agent(monkeypatch, tmp_path, caplog):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"type": "model", "id": "claude-haiku-5-5", "lifecycle": "active"})

    assert run(claude_settings(monkeypatch, tmp_path), handler, caplog)
    # OCR and naming use the same model: one request.
    assert [r.url.path for r in seen] == ["/v1/models/claude-haiku-5-5"]
    assert seen[0].headers["x-api-key"] == KEY
    assert seen[0].headers["anthropic-version"] == "2023-06-01"
    assert seen[0].headers["user-agent"].startswith("Scanbutler/")
    assert events(caplog) == [("INFO", "api_key_ok", {"provider": "claude", "model": "claude-haiku-5-5"})]


@pytest.mark.parametrize("status", [401, 403])
def test_claude_rejected_key_stops(monkeypatch, tmp_path, caplog, status):
    handler = lambda request: httpx.Response(status, json={"error": {"type": "authentication_error", "message": KEY}})
    assert not run(claude_settings(monkeypatch, tmp_path), handler, caplog)
    assert events(caplog) == [("ERROR", "api_key_invalid", {"provider": "claude", "status": status})]


def test_claude_unknown_model_stops(monkeypatch, tmp_path, caplog):
    handler = lambda request: httpx.Response(404, json={"type": "error", "error": {"type": "not_found_error"}})
    settings = claude_settings(monkeypatch, tmp_path, ANTHROPIC_LLM_MODEL="claude-nope")
    assert not run(settings, handler, caplog)
    assert events(caplog) == [
        ("ERROR", "model_unknown", {"provider": "claude", "model": "claude-haiku-5-5"}),
        ("ERROR", "model_unknown", {"provider": "claude", "model": "claude-nope"}),
    ]


def test_a_404_without_anthropics_answer_only_warns(monkeypatch, tmp_path, caplog):
    # A proxy behind ANTHROPIC_API_BASE that serves /messages but not /models.
    handler = lambda request: httpx.Response(404, text="Not Found")
    assert run(claude_settings(monkeypatch, tmp_path), handler, caplog)
    assert events(caplog) == [("WARNING", "api_key_unchecked", {"provider": "claude", "reason": "http_404"})]


def test_an_unknown_model_still_stops_when_the_next_check_fails(monkeypatch, tmp_path, caplog):
    def handler(request):
        if request.url.path.endswith("/claude-typo"):
            return httpx.Response(404, json={"type": "error", "error": {"type": "not_found_error"}})
        return httpx.Response(529, json={"type": "error", "error": {"type": "overloaded_error"}})

    settings = claude_settings(monkeypatch, tmp_path, ANTHROPIC_OCR_MODEL="claude-typo", ANTHROPIC_LLM_MODEL="claude-other")
    assert not run(settings, handler, caplog)
    assert events(caplog) == [
        ("ERROR", "model_unknown", {"provider": "claude", "model": "claude-typo"}),
        ("WARNING", "api_key_unchecked", {"provider": "claude", "reason": "http_529"}),
    ]


def test_the_model_name_is_one_path_segment(monkeypatch, tmp_path, caplog):
    seen = []

    def handler(request):
        seen.append(request.url.raw_path)
        return httpx.Response(200, json={"id": "x"})

    run(claude_settings(monkeypatch, tmp_path, ANTHROPIC_OCR_MODEL="../messages?x", ANTHROPIC_LLM_MODEL="m"), handler, caplog)
    assert seen[0] == b"/v1/models/..%2Fmessages%3Fx"


def test_claude_retired_model_stops(monkeypatch, tmp_path, caplog):
    handler = lambda request: httpx.Response(200, json={"id": "old", "lifecycle": "retired", "retires_at": "2026-01-01T00:00:00Z"})
    assert not run(claude_settings(monkeypatch, tmp_path), handler, caplog)
    assert events(caplog) == [
        ("ERROR", "model_unknown", {"provider": "claude", "model": "claude-haiku-5-5", "lifecycle": "retired"})
    ]


def test_claude_deprecated_model_warns_and_starts(monkeypatch, tmp_path, caplog):
    handler = lambda request: httpx.Response(200, json={"id": "x", "lifecycle": "deprecated", "retires_at": "2027-03-01T00:00:00Z"})
    assert run(claude_settings(monkeypatch, tmp_path), handler, caplog)
    assert events(caplog) == [
        ("INFO", "api_key_ok", {"provider": "claude", "model": "claude-haiku-5-5"}),
        ("WARNING", "model_deprecated", {"provider": "claude", "model": "claude-haiku-5-5", "retires_at": "2027-03-01T00:00:00Z"}),
    ]


def test_claude_deprecated_without_date(monkeypatch, tmp_path, caplog):
    handler = lambda request: httpx.Response(200, json={"id": "x", "lifecycle": "deprecated", "retires_at": None})
    assert run(claude_settings(monkeypatch, tmp_path), handler, caplog)
    assert events(caplog)[-1] == ("WARNING", "model_deprecated", {"provider": "claude", "model": "claude-haiku-5-5"})


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        (httpx.Response(500, json={"error": {}}), "http_500"),
        (httpx.Response(429, json={"error": {}}), "http_429"),
        (httpx.Response(200, content=b"<html>"), "unexpected_answer"),
        (httpx.Response(200, json=["model"]), "unexpected_answer"),
    ],
)
def test_claude_other_answers_warn_and_start(monkeypatch, tmp_path, caplog, answer, reason):
    calls = []

    def handler(request):
        calls.append(request)
        return answer

    assert run(claude_settings(monkeypatch, tmp_path), handler, caplog)
    assert len(calls) == 1  # only network errors are retried
    assert events(caplog) == [("WARNING", "api_key_unchecked", {"provider": "claude", "reason": reason})]


def test_connect_errors_are_retried_once_then_warn(monkeypatch, tmp_path, caplog):
    calls = []

    def handler(request):
        calls.append(request)
        raise httpx.ConnectError("Name or service not known", request=request)

    assert run(claude_settings(monkeypatch, tmp_path), handler, caplog)
    assert len(calls) == 2
    assert events(caplog) == [("WARNING", "api_key_unchecked", {"provider": "claude", "reason": "connect_error"})]


@pytest.mark.parametrize("error", [httpx.ConnectTimeout, httpx.ReadTimeout])
def test_a_timeout_is_not_retried(monkeypatch, tmp_path, caplog, error):
    calls = []

    def handler(request):
        calls.append(request)
        raise error("slow", request=request)

    assert run(claude_settings(monkeypatch, tmp_path), handler, caplog)
    assert len(calls) == 1
    assert events(caplog) == [("WARNING", "api_key_unchecked", {"provider": "claude", "reason": "timeout"})]


def test_a_network_error_then_success(monkeypatch, tmp_path, caplog):
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            raise httpx.ConnectError("down", request=request)
        return httpx.Response(200, json={"id": "x", "lifecycle": "active"})

    assert run(claude_settings(monkeypatch, tmp_path), handler, caplog)
    assert events(caplog) == [("INFO", "api_key_ok", {"provider": "claude", "model": "claude-haiku-5-5"})]


def test_the_timeout_is_ten_seconds(monkeypatch, tmp_path):
    seen = []

    def handler(request):
        seen.append(request.extensions["timeout"])
        return httpx.Response(200, json={"id": "x"})

    settings = claude_settings(monkeypatch, tmp_path)
    keycheck.check(settings, clients(settings, handler))
    assert seen[0] == {"connect": 10.0, "read": 10.0, "write": 10.0, "pool": 10.0}


# --- Mistral -----------------------------------------------------------------------

MISTRAL_MODELS = {
    "object": "list",
    "data": [{"id": "mistral-ocr-2512", "aliases": ["mistral-ocr-latest"]}, {"id": "mistral-large-4-0", "aliases": []}],
}


def test_mistral_ok_matches_ids_and_aliases(monkeypatch, tmp_path, caplog):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json=MISTRAL_MODELS)

    assert run(mistral_settings(monkeypatch, tmp_path), handler, caplog)
    assert [r.url.path for r in seen] == ["/v1/models"]
    assert seen[0].headers["authorization"] == f"Bearer {KEY}"
    assert seen[0].headers["user-agent"].startswith("Scanbutler/")
    assert events(caplog) == [
        ("INFO", "api_key_ok", {"provider": "mistral", "model": "mistral-ocr-latest"}),
        ("INFO", "api_key_ok", {"provider": "mistral", "model": "mistral-large-4-0"}),
    ]


def test_mistral_bare_list_answer(monkeypatch, tmp_path, caplog):
    handler = lambda request: httpx.Response(200, json=MISTRAL_MODELS["data"])
    assert run(mistral_settings(monkeypatch, tmp_path), handler, caplog)


def test_mistral_unknown_model_stops(monkeypatch, tmp_path, caplog):
    handler = lambda request: httpx.Response(200, json=MISTRAL_MODELS)
    assert not run(mistral_settings(monkeypatch, tmp_path, MISTRAL_LLM_MODEL="mistral-nope"), handler, caplog)
    assert ("ERROR", "model_unknown", {"provider": "mistral", "model": "mistral-nope"}) in events(caplog)


@pytest.mark.parametrize("status", [401, 403])
def test_mistral_rejected_key_stops(monkeypatch, tmp_path, caplog, status):
    handler = lambda request: httpx.Response(status, json={"detail": "Unauthorized"})
    assert not run(mistral_settings(monkeypatch, tmp_path), handler, caplog)
    assert events(caplog) == [("ERROR", "api_key_invalid", {"provider": "mistral", "status": status})]


def test_mistral_server_error_and_timeout_warn(monkeypatch, tmp_path, caplog):
    assert run(mistral_settings(monkeypatch, tmp_path), lambda request: httpx.Response(500), caplog)

    def timeout(request):
        raise httpx.ReadTimeout("slow", request=request)

    assert run(mistral_settings(monkeypatch, tmp_path), timeout, caplog)
    assert [e[2]["reason"] for e in events(caplog)] == ["http_500", "timeout"]


# --- what is checked ---------------------------------------------------------------


def test_only_providers_in_use_are_checked(monkeypatch, tmp_path, caplog):
    # OCR only: no input names files, no API, so no provider is called.
    settings = claude_settings(monkeypatch, tmp_path, STACKS_ENABLED="false", SCANNER_NAMING="off")
    assert settings.calls == ()

    def handler(request):
        raise AssertionError("no request expected")

    assert run(settings, handler, caplog)
    assert events(caplog) == []


def test_models_in_use_follow_the_settings(monkeypatch, tmp_path):
    settings = claude_settings(
        monkeypatch,
        tmp_path,
        MISTRAL_API_KEY=KEY,
        STACKS_TEXT_SOURCE="mistral",
        LLM_PROVIDER="claude",
        API_ENABLED="true",
        API_TEXT_SOURCE="claude",
        ANTHROPIC_OCR_MODEL="claude-ocr",
        ANTHROPIC_LLM_MODEL="claude-llm",
    )
    assert settings.calls == (("mistral", "ocr"), ("claude", "llm"), ("claude", "ocr"))
    seen = []

    def handler(request):
        seen.append(request.url.path)
        if request.url.host == "api.mistral.ai":
            return httpx.Response(200, json={"data": [{"id": "mistral-ocr-latest"}]})
        return httpx.Response(200, json={"id": "x"})

    assert keycheck.check(settings, clients(settings, handler))
    assert seen == ["/v1/models", "/v1/models/claude-llm", "/v1/models/claude-ocr"]


def test_a_rejected_key_stops_run_after_the_starting_line(monkeypatch, tmp_path, caplog):
    claude_settings(monkeypatch, tmp_path)
    monkeypatch.setattr(cli.keycheck, "at_start", lambda settings, clients: None)
    monkeypatch.setattr(cli, "run_all", lambda *a: pytest.fail("the watcher must not start"))
    monkeypatch.setattr(cli.logging_setup, "configure", lambda *a: None)
    caplog.set_level(logging.INFO, logger="scanbutler")
    assert cli.main(["run"]) == 2
    assert [r.getMessage() for r in caplog.records if r.name == "scanbutler"] == ["starting"]


# --- a refused key or model that the settings page can fix --------------------------


def start(monkeypatch, tmp_path, handler, stored: dict, **env) -> tuple[int | None, dict]:
    """main(["run"]) with the real check against `handler`; (exit code, what run_all was handed)."""
    import json

    from scanbutler import settings_file

    # What an earlier test's apply() filled in is not this container's.
    monkeypatch.setattr(settings_file, "_filled", {})
    for field in settings_file.FIELDS:
        monkeypatch.setenv(field.name, "")  # settings.json may fill them in; monkeypatch puts them back
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("WORK_DIR", str(tmp_path / "work"))
    monkeypatch.delenv("WEB_UI_ENABLED", raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    (tmp_path / "work").mkdir(exist_ok=True)
    (tmp_path / "work" / "settings.json").write_text(json.dumps({"version": 1, "settings": stored}))
    real = keycheck.clients
    monkeypatch.setattr(cli, "keycheck", keycheck)
    monkeypatch.setattr(keycheck, "clients", lambda settings: clients_of(real, settings, handler))
    monkeypatch.setattr(cli.logging_setup, "configure", lambda *a: None)
    monkeypatch.setattr(cli, "prepare_languages", lambda settings: settings)
    handed = {}
    monkeypatch.setattr(cli, "run_all", lambda settings, backend, held=None: handed.update(held=held))
    return cli.main(["run"]), handed


def clients_of(real, settings, handler):
    built = real(settings)
    for client in built.values():
        http = client._http
        client._http = httpx.Client(base_url=http.base_url, headers=http.headers, transport=httpx.MockTransport(handler))
        http.close()
    return built


def refuse_key(request):
    return httpx.Response(401, json={"error": {"type": "authentication_error"}})


def unknown_model(request):
    return httpx.Response(404, json={"type": "error", "error": {"type": "not_found_error", "message": "model: claude-gone"}})


def test_a_refused_key_from_the_settings_page_holds_the_provider(monkeypatch, tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="scanbutler")
    code, handed = start(monkeypatch, tmp_path, refuse_key, {"ANTHROPIC_API_KEY": KEY})
    # The service starts, so the page that can fix the key comes up.
    assert code == 0
    assert handed["held"] == {"claude": "claude: the API key was refused (HTTP 401) at start; set a new key under Settings"}
    assert KEY not in caplog.text


def test_a_refused_key_from_the_container_still_stops(monkeypatch, tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="scanbutler")
    code, handed = start(monkeypatch, tmp_path, refuse_key, {}, ANTHROPIC_API_KEY=KEY)
    assert code == 2 and handed == {}
    assert [e[1] for e in events(caplog) if e[0] == "ERROR"] == ["api_key_invalid"]


def test_a_refused_key_stops_without_the_web_interface(monkeypatch, tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="scanbutler")
    code, handed = start(monkeypatch, tmp_path, refuse_key, {"ANTHROPIC_API_KEY": KEY}, WEB_UI_ENABLED="false")
    assert code == 2 and handed == {}
    assert [e[1] for e in events(caplog) if e[0] == "ERROR"] == ["api_key_invalid"]


def test_an_unknown_model_from_the_settings_page_holds_the_provider(monkeypatch, tmp_path):
    # The key is the container's, the model the page's: the page can fix it.
    code, handed = start(monkeypatch, tmp_path, unknown_model, {"ANTHROPIC_OCR_MODEL": "claude-gone", "ANTHROPIC_LLM_MODEL": "claude-gone"}, ANTHROPIC_API_KEY=KEY)
    assert code == 0
    assert handed["held"] == {"claude": "claude: the model claude-gone doesn't exist (checked at start); choose another model under Settings"}


def test_an_unknown_model_from_the_container_still_stops(monkeypatch, tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="scanbutler")
    # One role's model on the page, the other's in the container: the page alone can't fix it.
    code, _ = start(monkeypatch, tmp_path, unknown_model, {"ANTHROPIC_OCR_MODEL": "claude-gone"}, ANTHROPIC_API_KEY=KEY, ANTHROPIC_LLM_MODEL="claude-gone")
    assert code == 2
    assert [e[1] for e in events(caplog) if e[0] == "ERROR"] == ["model_unknown"]


def test_one_refusal_the_page_cant_fix_stops_them_all(monkeypatch, tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="scanbutler")
    code, handed = start(
        monkeypatch, tmp_path, refuse_key, {"ANTHROPIC_API_KEY": KEY}, MISTRAL_API_KEY=KEY, STACKS_TEXT_SOURCE="mistral", LLM_PROVIDER="claude"
    )
    assert code == 2 and handed == {}
    assert sorted(e[2]["provider"] for e in events(caplog) if e[1] == "api_key_invalid") == ["claude", "mistral"]


def test_after_a_restart_with_a_good_key_nothing_is_held(monkeypatch, tmp_path):
    code, handed = start(monkeypatch, tmp_path, lambda request: httpx.Response(200, json={"id": "claude-haiku-5-5"}), {"ANTHROPIC_API_KEY": KEY})
    assert code == 0 and handed["held"] == {}


def test_verify_still_hands_the_page_the_texts(monkeypatch, tmp_path):
    settings = claude_settings(monkeypatch, tmp_path)
    real = keycheck.clients
    monkeypatch.setattr(keycheck, "clients", lambda settings: clients_of(real, settings, refuse_key))
    assert keycheck.verify(settings) == ["claude: the API key was refused (HTTP 401)"]
