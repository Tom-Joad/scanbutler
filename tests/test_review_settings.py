"""Settings that used to stop the service or a whole page: addresses, tokens and the prompt file."""

from __future__ import annotations

from dataclasses import replace

import httpx
import pytest

from scanbutler import fill, keycheck, settings_file
from scanbutler.config import ConfigError, Settings
from scanbutler.notify import QueueReporter
from scanbutler.paperless import PaperlessClient, PaperlessUnavailable
from scanbutler.provider import ApiUnavailable
from scanbutler.settings_file import Refused, SettingsFile

BROKEN = ["http://host.example.com:port", "http://[abc", "host.example.com:8000"]


@pytest.mark.parametrize("url", BROKEN)
def test_a_malformed_webhook_address_doesnt_end_the_thread(settings, url, caplog):
    reporter = QueueReporter(url, settings.profiles)
    with httpx.Client() as client:
        assert reporter.report_if_due(client, 1000.0) is False
        assert reporter.report_if_due(client, 1010.0) is False
    assert [r.getMessage() for r in caplog.records] == ["queue webhook failed"]
    assert "host.example.com" not in caplog.text and "[abc" not in caplog.text


@pytest.mark.parametrize("url", BROKEN)
def test_a_malformed_paperless_address_is_an_outage(url):
    client = PaperlessClient(url, "token")
    with pytest.raises(PaperlessUnavailable):
        client.document(1)


@pytest.mark.parametrize("url", BROKEN)
def test_a_malformed_provider_address_is_an_outage(settings, url):
    s = replace(settings, api_base=url, anthropic_api_key="k", anthropic_api_base=url, openai_api_key="k", openai_api_base=url)
    clients = keycheck.clients(s)
    assert set(clients) == {"mistral", "claude", "openai"}
    try:
        for client in clients.values():
            client.max_attempts = 1
            with pytest.raises(ApiUnavailable):
                client._request("GET", "/models")
        assert keycheck.at_start(s, clients) == {}  # unchecked, not refused
    finally:
        clients.close()


# --- characters no header can carry ------------------------------------------

TOKENS = ["PAPERLESS_TOKEN", "PAPERLESS_2_TOKEN", "PAPERLESS_FILL_TOKEN", "MISTRAL_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY"]
NEEDED = {
    "PAPERLESS_URL": "http://paperless.test",
    "PAPERLESS_TOKEN": "t",
    "PAPERLESS_FILL": "title",
    "MISTRAL_API_KEY": "k",
    "LLM_PROVIDER": "mistral",
    "STACKS_TEXT_SOURCE": "mistral",
}


def tokens_of(s):
    return {s.api_key, s.anthropic_api_key, s.openai_api_key, s.paperless_token, s.paperless_fill.token} | {
        p.paperless.token for p in s.profiles if p.upload
    }


@pytest.mark.parametrize("name", TOKENS)
def test_an_invisible_character_in_a_token_is_dropped(tmp_path, name):
    s = Settings.from_env(environ={"DATA_DIR": str(tmp_path), **NEEDED, name: "\ufeffse\u200bcret-1\u200b"})
    assert "secret-1" in tokens_of(s)
    assert name in " ".join(s.notes)
    keycheck.clients(s).close()


@pytest.mark.parametrize("name", TOKENS)
def test_a_token_no_header_can_carry_names_its_setting(tmp_path, name):
    with pytest.raises(ConfigError, match=name) as caught:
        Settings.from_env(environ={"DATA_DIR": str(tmp_path), **NEEDED, name: "secret…"})
    assert "secret" not in str(caught.value)


@pytest.mark.parametrize("name", TOKENS[:1])
def test_the_page_cleans_or_refuses_such_a_token(tmp_path, name):
    page = SettingsFile(tmp_path / "settings.json", {})
    assert page.check({name: "sec\u200bret"}) == {name: "secret"}
    with pytest.raises(Refused, match=name) as caught:
        page.check({name: "sécret"})
    assert "sécret" not in str(caught.value)


# --- a prompt file saved by an older editor ----------------------------------

PROMPT = "Titel für Rechnungen: möglichst kurz"


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "cp1252", "utf-16"])
def test_a_prompt_file_in_another_encoding_is_read(settings, monkeypatch, tmp_path, encoding):
    path = tmp_path / "prompt.txt"
    path.write_bytes(PROMPT.encode(encoding))
    monkeypatch.setenv("PAPERLESS_URL", "http://paperless.test")
    monkeypatch.setenv("PAPERLESS_TOKEN", "t")
    monkeypatch.setenv("PAPERLESS_FILL", "title")
    monkeypatch.setenv("PAPERLESS_FILL_PROMPT_FILE", str(path))
    s = Settings.from_env()

    assert fill.user_prompt(s.paperless_fill) == PROMPT
    [field] = [f for section in SettingsFile(tmp_path / "s.json", {}).view(s) for f in section["fields"] if f["kind"] == settings_file.TEXT_FILE]
    assert field["value"] == PROMPT


def test_a_prompt_file_of_garbage_doesnt_stop_an_upload(tmp_path):
    path = tmp_path / "prompt.txt"
    path.write_bytes(b"\xff\xfe\x00")  # half a UTF-16 character
    assert isinstance(fill.user_prompt(replace(fill.PaperlessFill(), prompt_file=path)), str)
    path.write_bytes(b"caf\xe9 \x81")
    assert fill.user_prompt(replace(fill.PaperlessFill(), prompt_file=path)).startswith("café")
