"""Settings that used to pass unchecked: addresses, folders with stray
spaces, WEB_PUBLIC_URL that urlsplit can't parse, WEB_TRUSTED_PROXIES."""

from __future__ import annotations

import pytest

from scanbutler.config import ConfigError, Settings

WEBHOOK = "http://homeassistant.example.com:8123/api/webhook/secret-id-0123456789"


def settings(tmp_path, **values) -> Settings:
    base = {"ANTHROPIC_API_KEY": "k", "DATA_DIR": str(tmp_path / "data"), "WORK_DIR": str(tmp_path / "work")}
    return Settings.from_env(environ={**base, **values})


ADDRESSES = {
    "PAPERLESS_URL": {"PAPERLESS_TOKEN": "t"},
    "PAPERLESS_2_URL": {"PAPERLESS_2_TOKEN": "t"},
    "QUEUE_WEBHOOK_URL": {},
    "MISTRAL_API_BASE": {},
    "ANTHROPIC_API_BASE": {},
    "OPENAI_API_BASE": {"LLM_PROVIDER": "claude", "STACKS_TEXT_SOURCE": "claude"},  # another base sets OpenAI up
    "TESSDATA_URL": {},
}


@pytest.mark.parametrize(
    ("name", "value", "problem"),
    [
        *[(name, "paperless.example.com:8000", "must start with http:// or https://") for name in ADDRESSES],
        ("PAPERLESS_URL", "ftp://paperless.example.com", "must start with http:// or https://"),
        ("PAPERLESS_URL", "http:///api", "has no host name"),
        ("PAPERLESS_URL", "http://paperless.example.com:port", "is not a valid address"),
    ],
)
def test_an_address_without_http_is_named_in_a_note_and_still_starts(tmp_path, name, value, problem):
    # It started before: refusing it now would stop the container's other inputs on an update.
    s = settings(tmp_path, **{name: value}, **ADDRESSES[name])
    [(named, text)] = s.address_problems
    assert named == name and text.startswith(f"{name} {problem}; it should look like http")
    assert text in s.notes and value not in text
    # Passed on as it is, as before.
    passed = {s.queue_webhook_url, s.api_base, s.anthropic_api_base, s.openai_api_base, s.tessdata_url}
    assert value in passed | {p.paperless.url for p in s.profiles if p.upload}


@pytest.mark.parametrize(
    "value",
    [
        "http://paperless:8000",
        "http://paperless:8000/",
        "https://example.com/paperless/",
        "HTTPS://Example.com",
        "http://user:password@paperless.example.com:8000",
        "http://[::1]:8000",
        "http://10.0.0.5:8000/api",
    ],
)
def test_every_address_httpx_takes_still_works(tmp_path, value):
    s = settings(tmp_path, PAPERLESS_URL=value, PAPERLESS_TOKEN="t", QUEUE_WEBHOOK_URL=value, MISTRAL_API_BASE=value, TESSDATA_URL=value)
    assert s.paperless_url == value and s.queue_webhook_url == value
    assert s.api_base == value.rstrip("/") and s.tessdata_url == value
    assert not s.address_problems and not s.notes


def test_the_second_paperless_address_is_only_named_when_set(tmp_path):
    s = settings(tmp_path, PAPERLESS_URL="paperless:8000", PAPERLESS_TOKEN="t", PAPERLESS_2_TOKEN="t2")
    assert [name for name, _ in s.address_problems] == ["PAPERLESS_URL"]


def test_the_webhook_address_is_never_shown(tmp_path):
    [note] = settings(tmp_path, QUEUE_WEBHOOK_URL=WEBHOOK.replace("http://", "htp://")).notes
    assert note.startswith("QUEUE_WEBHOOK_URL ")
    assert "secret-id" not in note and "homeassistant.example.com" not in note


@pytest.mark.parametrize("value", ["https://[abc", "https://[::1", "http://scanbutler.example.com]"])
def test_a_public_url_urlsplit_cant_parse_is_a_settings_error(tmp_path, value):
    with pytest.raises(ConfigError, match="^WEB_PUBLIC_URL must be the address in the browser"):
        settings(tmp_path, WEB_PUBLIC_URL=value)


def test_spaces_around_the_work_folder_are_dropped(tmp_path):
    work = tmp_path / "work"
    assert settings(tmp_path, WORK_DIR=f" {work} ").work_dir == work
    assert settings(tmp_path, WORK_DIR=f"{work} ").usage_file == work / "usage.json"


def test_spaces_around_the_other_folders_are_dropped(tmp_path):
    s = settings(
        tmp_path,
        DATA_DIR=f"{tmp_path / 'data'} ",
        STACKS_DIR=f" {tmp_path / 's'}",
        SCANNER_DIR=f"{tmp_path / 'sc'}\t",
        PAPERLESS_URL="http://paperless.example.com",
        PAPERLESS_TOKEN="t",
        PAPERLESS_DIR=f"{tmp_path / 'p'} ",
    )
    assert {p.name: p.root for p in s.profiles} == {"stacks": tmp_path / "s", "scanner": tmp_path / "sc", "paperless": tmp_path / "p"}


@pytest.mark.parametrize(
    "value",
    ["*", "172.17.0.1", "172.17.0.1, 10.0.0.0/8", "::1,fd00::/8", "192.168.1.10,", " 127.0.0.1 "],
)
def test_trusted_proxies_takes_what_uvicorn_can_match(tmp_path, value):
    s = settings(tmp_path, WEB_TRUSTED_PROXIES=value)
    assert s.web_trusted_proxies == value.strip() and not s.notes


@pytest.mark.parametrize(
    ("value", "entry"),
    [
        ("nginx", "nginx"),
        ("172.17.0.1, proxy.example.com", "proxy.example.com"),
        ("192.168.1.1/24", "192.168.1.1/24"),  # host bits set: uvicorn would compare it as text
        ("10.0.0.1 10.0.0.2", "10.0.0.1 10.0.0.2"),
        ("*, 10.0.0.1", "*"),  # only * alone trusts everyone
    ],
)
def test_a_trusted_proxy_that_trusts_nobody_is_named_in_a_note_and_still_starts(tmp_path, value, entry):
    # It started before: refusing it now would stop the container on an update.
    s = settings(tmp_path, WEB_TRUSTED_PROXIES=value)
    assert s.web_trusted_proxies == value  # on to uvicorn unchanged
    assert s.notes == (
        f"WEB_TRUSTED_PROXIES entry {entry!r} trusts nobody: use an IP address or network, such as 172.17.0.1 or 10.0.0.0/8",
    )


def test_trusting_every_proxy_is_known(tmp_path):
    assert settings(tmp_path).web_trusts_every_proxy
    assert settings(tmp_path, WEB_TRUSTED_PROXIES="*").web_trusts_every_proxy
    assert not settings(tmp_path, WEB_TRUSTED_PROXIES="172.17.0.1").web_trusts_every_proxy
