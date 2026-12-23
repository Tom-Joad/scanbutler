"""The settings page: the catalog, settings.json, the merge into the
environment, locked and secret fields, the checks before saving, the restart."""

from __future__ import annotations

import json
import logging
import os
import re
import stat
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from scanbutler import accounts as accounts_module
from scanbutler import api, config, settings_file, web
from scanbutler.__main__ import main
from scanbutler.accounts import Accounts
from scanbutler.config import ConfigError, Settings
from scanbutler.settings_file import FIELDS, SettingsFile, SettingsFileError

PASSWORD = "correct horse battery"
HEADER = {"X-Scanbutler": "1"}
KEY = "sk-ant-page-secret-0123456789"
CONTAINER_TOKEN = "paperless-container-token-abcdef"
REPO = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def fast_hashes(monkeypatch):
    monkeypatch.setattr(accounts_module, "_N", 2**8)
    b64 = accounts_module._b64
    monkeypatch.setattr(accounts_module, "_DUMMY_HASH", f"scrypt${2**8}$8$1${b64(bytes(16))}${b64(bytes(32))}")


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A container with a Claude key and a Paperless input, everything else unset."""
    for field in FIELDS:
        monkeypatch.setenv(field.name, "")  # unset as far as Scanbutler goes; restored afterwards
    monkeypatch.setenv("ANTHROPIC_API_KEY", "container-claude-key")
    monkeypatch.setenv("PAPERLESS_URL", "http://paperless.example.com:8000")
    monkeypatch.setenv("PAPERLESS_TOKEN", CONTAINER_TOKEN)
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("WORK_DIR", str(tmp_path / "work"))
    monkeypatch.delenv("WEB_UI_ENABLED", raising=False)
    return tmp_path


class Page:
    """The web interface with a settings file, a fake restart and a fake key check."""

    def __init__(self, problems=()):
        self.settings = Settings.from_env()
        self.path = self.settings.work_dir / "settings.json"
        self.restarts = 0
        self.checked: list[Settings] = []
        self.problems = list(problems)
        accounts = Accounts(self.settings.work_dir / "web")
        accounts.add_user("anna", PASSWORD)
        self.ui = web.WebUI(
            self.settings,
            accounts,
            web.StatusSource(),
            stored=SettingsFile(self.path, dict(os.environ)),
            restart=self.restart,
            verify=self.verify,
        )
        self.client = TestClient(api.create_app(self.settings, web=self.ui), headers=HEADER)

    def restart(self):
        self.restarts += 1

    def verify(self, settings):
        self.checked.append(settings)
        return self.problems

    def log_in(self):
        assert self.client.post("/api/session", json={"username": "anna", "password": PASSWORD}).status_code == 200

    def save(self, changes, password=PASSWORD):
        return self.client.put("/api/settings", json={"password": password, "changes": changes})

    def stored(self):
        return json.loads(self.path.read_text())["settings"] if self.path.exists() else {}

    def field(self, name):
        for section in self.client.get("/api/settings").json()["sections"]:
            for field in section["fields"]:
                if field["name"] == name:
                    return field
        raise KeyError(name)


@pytest.fixture
def page(env):
    page = Page()
    page.log_in()
    return page


# ---- the catalog ---------------------------------------------------------


class Recorder(dict):
    """An environment that notes every name config.py asks for."""

    def __init__(self, values, seen):
        super().__init__(values)
        self.seen = seen

    def get(self, name, default=None):
        self.seen.add(name)
        return super().get(name, default)

    def __getitem__(self, name):
        self.seen.add(name)
        return super().__getitem__(name)


def names_config_reads() -> set[str]:
    """Every variable config.py reads: run it through branches, and every name in its source."""
    seen: set[str] = set()
    base = {"ANTHROPIC_API_KEY": "k", "WORK_DIR": "/tmp/w", "DATA_DIR": "/tmp/d"}
    for extra in (
        {},
        {"PAPERLESS_URL": "http://p.example.com", "PAPERLESS_TOKEN": "t", "PAPERLESS_2_TOKEN": "t2", "PAPERLESS_SHARE_TAGS": "true"},
        {"API_ENABLED": "true", "SCANNER_NAMING": "off", "STACKS_ENABLED": "false"},
        {"MISTRAL_API_KEY": "m", "OPENAI_API_KEY": "o", "LLM_PROVIDER": "claude", "STACKS_TEXT_SOURCE": "claude", "OCRMYPDF_JOBS": "2"},
    ):
        try:
            Settings.from_env(environ=Recorder({**base, **extra}, seen))
        except ConfigError:
            pass
    source = (REPO / "scanbutler" / "config.py").read_text()
    seen |= set(re.findall(r'"([A-Z][A-Z0-9]*(?:_[A-Z0-9]+)*_[A-Z]+)"', source))
    return seen


def test_every_setting_is_on_the_page_or_named_as_container_only():
    # A new setting in config.py fails here until it gets a catalog entry or a reason in CONTAINER_ONLY.
    read = names_config_reads()
    unknown = read - settings_file.ENV_FIELDS - set(settings_file.CONTAINER_ONLY)
    assert not unknown, f"add these to settings_file.FIELDS or CONTAINER_ONLY: {sorted(unknown)}"
    # And nothing in the catalog that config.py doesn't read.
    assert not settings_file.ENV_FIELDS - read
    assert not settings_file.ENV_FIELDS & set(settings_file.CONTAINER_ONLY)


def test_the_catalog_is_consistent():
    sections = {s.id for s in settings_file.SECTIONS}
    names = [f.name for f in FIELDS]
    assert len(names) == len(set(names))
    for field in FIELDS:
        assert field.section in sections and field.label and field.help, field.name
        assert field.kind in ("text", "number", "bool", "choice", "choices", "secret", "textfile"), field.name
        assert bool(field.choices) == (field.kind in ("choice", "choices")), field.name
        assert all(name in settings_file.BY_NAME for name in field.sent_to), field.name
        if field.kind == "bool":
            assert field.default in ("true", "false"), field.name
    # Every key, token and the webhook address are write-only.
    secrets = {f.name for f in FIELDS if f.kind == "secret"}
    assert {n for n in names if n.endswith(("_KEY", "_TOKEN"))} | {"QUEUE_WEBHOOK_URL"} == secrets


def repo_file(name: str) -> str:
    path = REPO / name
    if not path.exists():
        pytest.skip(f"{name} is not in the test image; CI runs this in the checkout")
    return path.read_text()


def test_the_readme_lists_every_setting_on_the_page():
    readme = repo_file("README.md")
    missing = [f.name for f in FIELDS if f.kind != "textfile" and f"`{f.name}`" not in readme]
    assert not missing


def test_unraid_leaves_the_settings_of_the_page_empty():
    # Unraid passes every field as a variable: one with a value would lock the field on the page.
    template = repo_file("unraid/documentbutler.xml")
    for tag in re.findall(r"<Config [^>]*Type=\"Variable\"[^>]*?(?:/>|>[^<]*</Config>)", template):
        target = re.search(r'Target="([^"]+)"', tag).group(1)
        if target in settings_file.ENV_FIELDS:
            assert 'Default=""' in tag and not re.search(r">[^<]+</Config>", tag), target


# ---- the file and the environment ----------------------------------------


def write(path: Path, values: dict, version: int = 1) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"version": version, "settings": values}))


def test_the_file_fills_only_unset_variables(tmp_path):
    work = tmp_path / "work"
    write(work / "settings.json", {"TITLE_LANGUAGE": "German", "LOG_LEVEL": "DEBUG", "NO_DATE_LABEL": "none", "WORK_DIR": "/elsewhere"})
    environ = {"WORK_DIR": str(work), "LOG_LEVEL": "WARNING", "NO_DATE_LABEL": "  "}
    settings_file.apply(environ)
    # A variable wins; an empty one counts as unset; names the page doesn't offer are ignored.
    assert environ["TITLE_LANGUAGE"] == "German" and environ["LOG_LEVEL"] == "WARNING" and environ["NO_DATE_LABEL"] == "none"
    assert environ["WORK_DIR"] == str(work)
    assert settings_file.container_environ(environ) == {"WORK_DIR": str(work), "LOG_LEVEL": "WARNING", "NO_DATE_LABEL": "  "}
    # Again (a second command in the same process): the same result, the old values taken out first.
    write(work / "settings.json", {"TITLE_LANGUAGE": "French"})
    settings_file.apply(environ)
    assert environ == {"WORK_DIR": str(work), "LOG_LEVEL": "WARNING", "NO_DATE_LABEL": "  ", "TITLE_LANGUAGE": "French"}
    write(work / "settings.json", {})
    settings_file.apply(environ)
    assert environ == {"WORK_DIR": str(work), "LOG_LEVEL": "WARNING", "NO_DATE_LABEL": "  "}


@pytest.mark.parametrize(
    "text, message",
    [
        ("{not json", "not valid JSON"),
        ('{"settings": []}', "needs"),
        ('{"version": 2, "settings": {}}', "version 2"),
        ('{"version": 1, "settings": {"LOG_LEVEL": 3}}', "must be a string"),
    ],
)
def test_a_broken_file_is_a_settings_error(tmp_path, text, message):
    (tmp_path / "settings.json").write_text(text)
    with pytest.raises(SettingsFileError, match=message):
        settings_file.apply({"WORK_DIR": str(tmp_path)})


def test_the_cli_reads_the_file_and_a_variable_wins(env, monkeypatch, capsys):
    write(env / "work" / "settings.json", {"LOG_LEVEL": "LOUD"})
    assert main(["check-config"]) == 2
    assert "LOG_LEVEL" in capsys.readouterr().err
    monkeypatch.setenv("LOG_LEVEL", "INFO")
    assert main(["check-config"]) == 0
    write(env / "work" / "settings.json", {"LOG_LEVEL": "INFO", "TITLE_LANGUAGE": "German"})
    monkeypatch.setenv("LOG_LEVEL", "")
    assert main(["check-config"]) == 0
    assert os.environ["TITLE_LANGUAGE"] == "German"  # what the API's OCR processes inherit
    write(env / "work" / "settings.json", {})
    settings_file.apply()
    assert os.environ["TITLE_LANGUAGE"] == ""


def test_saved_file_is_private_and_written_whole(page, monkeypatch):
    assert page.save({"TITLE_LANGUAGE": "German"}).status_code == 200
    data = json.loads(page.path.read_text())
    assert data == {"version": 1, "settings": {"TITLE_LANGUAGE": "German"}}
    assert stat.S_IMODE(page.path.stat().st_mode) == 0o600
    assert not list(page.path.parent.glob("settings.json.tmp"))

    def broken(fd):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(settings_file.os, "fsync", broken)
    with pytest.raises(OSError):
        page.ui.stored.save({"NO_DATE_LABEL": "none"}, page.settings)
    assert json.loads(page.path.read_text())["settings"] == {"TITLE_LANGUAGE": "German"}
    assert not list(page.path.parent.glob("settings.json.tmp"))


# ---- the page --------------------------------------------------------------


def test_login_and_header_are_needed(env):
    page = Page()
    assert page.client.get("/api/settings").status_code == 401
    assert page.client.get("/settings", follow_redirects=False).status_code == 303
    assert page.save({"TITLE_LANGUAGE": "German"}).status_code == 401
    page.log_in()
    assert page.client.get("/settings").status_code == 200
    bare = TestClient(api.create_app(page.settings, web=page.ui), cookies=page.client.cookies)
    answer = bare.put("/api/settings", json={"password": PASSWORD, "changes": {"TITLE_LANGUAGE": "German"}})
    assert answer.status_code == 403
    assert page.save({"TITLE_LANGUAGE": "German"}, password="wrong password").status_code == 400
    assert not page.path.exists() and page.restarts == 0


def test_the_navigation_has_settings_between_status_and_account(page):
    html = page.client.get("/").text
    assert html.index('href="/"') < html.index('href="/settings"') < html.index('href="/account"')


def test_a_container_variable_locks_its_field(page):
    field = page.field("PAPERLESS_URL")
    assert field["source"] == "container" and field["locked_by"] == "PAPERLESS_URL"
    assert field["value"] == "http://paperless.example.com:8000"
    answer = page.save({"PAPERLESS_URL": "http://elsewhere.example.com"})
    assert answer.status_code == 400 and "container variable PAPERLESS_URL" in answer.json()["detail"]
    assert not page.path.exists() and page.restarts == 0


def test_a_container_secret_locks_the_addresses_it_goes_to(page):
    # The container's Claude key goes to ANTHROPIC_API_BASE: the page must not point it elsewhere.
    field = page.field("ANTHROPIC_API_BASE")
    assert field["locked_by"] == "ANTHROPIC_API_KEY" and field["source"] == "default"
    answer = page.save({"ANTHROPIC_API_BASE": "https://evil.example.com/v1"})
    assert answer.status_code == 400 and not page.path.exists()


def test_a_changed_address_needs_its_secret_again(page):
    assert page.save({"OPENAI_API_KEY": "sk-openai-page", "LLM_PROVIDER": "claude", "STACKS_TEXT_SOURCE": "claude"}).status_code == 200
    answer = page.save({"OPENAI_API_BASE": "https://evil.example.com/v1"})
    assert answer.status_code == 400 and "enter OPENAI_API_KEY (OpenAI) again" in answer.json()["detail"]
    assert "OPENAI_API_BASE" not in page.stored()
    assert page.save({"OPENAI_API_BASE": "https://openrouter.example.com/api/v1", "OPENAI_API_KEY": "sk-or-new"}).status_code == 200
    assert page.stored()["OPENAI_API_KEY"] == "sk-or-new"


def test_secrets_never_leave_the_server(page):
    assert page.save({"MISTRAL_API_KEY": KEY, "LLM_PROVIDER": "claude", "STACKS_TEXT_SOURCE": "claude"}).status_code == 200
    answer = page.save({"QUEUE_WEBHOOK_URL": "http://ha.example.com:8123/api/webhook/secret-hook-id"})
    assert answer.status_code == 200
    responses = [
        page.client.get("/api/settings"),
        page.client.get("/settings"),
        page.client.get("/"),
        page.client.get("/api/status/details"),
        answer,
    ]
    for response in responses:
        text = response.text
        for secret in (KEY, CONTAINER_TOKEN, "container-claude-key", "secret-hook-id"):
            assert secret not in text, (response.url, secret)
    field = page.field("MISTRAL_API_KEY")
    assert field["set"] and "value" not in field and field["source"] == "page"
    container = page.field("PAPERLESS_TOKEN")
    assert container["set"] and container["locked_by"] == "PAPERLESS_TOKEN" and "value" not in container
    assert page.field("OPENAI_API_KEY")["set"] is False
    # The key is stored for the service, of course.
    assert page.stored()["MISTRAL_API_KEY"] == KEY


def test_a_secret_can_be_removed(page):
    assert page.save({"MISTRAL_API_KEY": KEY, "LLM_PROVIDER": "claude", "STACKS_TEXT_SOURCE": "claude"}).status_code == 200
    assert page.save({"MISTRAL_API_KEY": None}).status_code == 200
    assert "MISTRAL_API_KEY" not in page.stored() and page.field("MISTRAL_API_KEY")["set"] is False
    assert page.restarts == 2


def test_a_change_the_service_would_refuse_saves_nothing(page):
    answer = page.save({"FILENAME_PATTERN": "{date}"})
    assert answer.status_code == 400 and "FILENAME_PATTERN must contain {title}" in answer.json()["detail"]
    # A second provider without saying which one names: the container would not process anything.
    answer = page.save({"MISTRAL_API_KEY": KEY})
    assert answer.status_code == 400 and "LLM_PROVIDER" in answer.json()["detail"]
    answer = page.save({"SCANNER_ENABLED": "maybe"})
    assert answer.status_code == 400 and "on or off" in answer.json()["detail"]
    answer = page.save({"LOG_LEVEL": "LOUD"})
    assert answer.status_code == 400
    answer = page.save({"WORK_DIR": "/tmp"})
    assert answer.status_code == 400 and "can't be changed" in answer.json()["detail"]
    assert not page.path.exists() and page.restarts == 0


def test_an_address_without_http_saves_nothing(page):
    # Saved, it would only fail at the first upload, with an error that names no setting.
    answer = page.save({"PAPERLESS_2_URL": "paperless:8000", "PAPERLESS_2_TOKEN": "second-token"})
    assert answer.status_code == 400 and "PAPERLESS_2_URL must start with http:// or https://" in answer.json()["detail"]
    answer = page.save({"QUEUE_WEBHOOK_URL": "homeassistant.example.com:8123/api/webhook/hook-id-0123"})
    assert answer.status_code == 400 and "QUEUE_WEBHOOK_URL must start with http://" in answer.json()["detail"]
    assert "hook-id" not in answer.text
    assert not page.path.exists() and page.restarts == 0


def test_an_old_bad_address_doesnt_block_other_settings(env, monkeypatch):
    # The service starts with it and notes it; only a save of that setting is refused.
    monkeypatch.setenv("PAPERLESS_URL", "paperless.example.com:8000")
    page = Page()
    page.log_in()
    assert page.save({"TITLE_LANGUAGE": "German"}).status_code == 200
    assert page.stored() == {"TITLE_LANGUAGE": "German"}


def test_a_refused_key_saves_nothing(env):
    page = Page(problems=["claude: the model claude-nope doesn't exist"])
    page.log_in()
    answer = page.save({"ANTHROPIC_OCR_MODEL": "claude-nope"})
    assert answer.status_code == 400 and "claude-nope doesn't exist" in answer.json()["detail"]
    assert page.checked[0].anthropic_ocr_model == "claude-nope"
    assert not page.path.exists() and page.restarts == 0


def test_a_save_restarts_and_logs_the_names_only(page, caplog):
    caplog.set_level(logging.INFO, logger="scanbutler")
    answer = page.save({"TITLE_LANGUAGE": "German", "DROP_BLANK_PAGES": "off", "MISTRAL_API_KEY": KEY, "LLM_PROVIDER": "claude", "STACKS_TEXT_SOURCE": "claude"})
    assert answer.status_code == 200
    assert answer.json() == {"changed": ["DROP_BLANK_PAGES", "LLM_PROVIDER", "MISTRAL_API_KEY", "STACKS_TEXT_SOURCE", "TITLE_LANGUAGE"], "restart": True, "needs_restart": True}
    assert page.restarts == 1
    assert page.stored()["DROP_BLANK_PAGES"] == "false"
    saved = [r for r in caplog.records if r.getMessage() == "settings_saved"]
    assert saved and saved[0].user == "anna" and saved[0].settings == answer.json()["changed"]
    assert KEY not in caplog.text and KEY not in str(vars(saved[0]))
    assert page.field("TITLE_LANGUAGE")["value"] == "German" and page.field("TITLE_LANGUAGE")["source"] == "page"
    # The same again changes nothing and doesn't restart.
    assert page.save({"TITLE_LANGUAGE": "German"}).json() == {"changed": [], "restart": False, "needs_restart": False}
    # An empty value goes back to the default.
    assert page.save({"TITLE_LANGUAGE": ""}).json()["changed"] == ["TITLE_LANGUAGE"]
    assert "TITLE_LANGUAGE" not in page.stored() and page.restarts == 2


def test_the_restart_stops_the_service_like_a_sigterm(env):
    stop = threading.Event()
    page = Page()
    page.ui.restart = stop.set
    page.log_in()
    assert page.save({"NO_DATE_LABEL": "none"}).json()["restart"] is True
    assert stop.is_set()  # run_all() then ends, main returns 0, s6 starts the service again


def test_the_page_shows_each_section_with_a_summary(page):
    data = page.client.get("/api/settings").json()
    assert data["restarts"] is True and len(data["boot"]) == 16
    sections = {s["id"]: s for s in data["sections"]}
    assert [s.id for s in settings_file.SECTIONS] == list(sections)
    assert sections["claude"]["summary"].startswith("Set up")
    assert sections["mistral"]["summary"] == "Not set up"
    assert sections["paperless"]["summary"] == "paperless: tesseract content"
    model = page.field("ANTHROPIC_LLM_MODEL")
    assert model["source"] == "default" and model["value"] == "" and model["default"] == "claude-haiku-5-5"


def test_the_prompt_is_edited_on_the_page_without_a_restart(env, monkeypatch):
    prompt = env / "prompt.txt"
    monkeypatch.setenv("PAPERLESS_FILL_PROMPT_FILE", str(prompt))
    page = Page()
    page.log_in()
    field = page.field("paperless-fill-prompt")
    # Empty: the built-in instructions, shown as the placeholder.
    assert field["value"] == "" and field["source"] == "default" and field["restart"] is False
    assert field["file"] == str(prompt)
    assert "You file scanned documents" in field["default"]
    assert page.save({"paperless-fill-prompt": "Line one\r\nLine two\n"}).json() == {"changed": ["paperless-fill-prompt"], "restart": False, "needs_restart": False}
    assert prompt.read_text() == "Line one\nLine two\n" and not page.path.exists()
    assert page.restarts == 0 and page.checked == []  # read for every document: no restart, no key check
    assert page.field("paperless-fill-prompt")["value"] == "Line one\nLine two"
    # Emptied, not removed: the file a container variable names must keep existing.
    assert page.save({"paperless-fill-prompt": None}).status_code == 200
    assert prompt.read_text() == "" and page.field("paperless-fill-prompt")["source"] == "default"
    # With a setting next to it, the service restarts.
    answer = page.save({"paperless-fill-prompt": "Short titles.", "PAPERLESS_FILL_MARKER_TAG": "ai-processed"})
    assert answer.json()["restart"] is True and page.restarts == 1


def test_the_fill_fields_are_switches(page):
    assert page.field("PAPERLESS_FILL")["choices"] == ["title", "created", "tags", "correspondent", "document_type", "custom_fields"]
    assert page.save({"PAPERLESS_FILL": "tags, Title"}).status_code == 200
    assert page.stored()["PAPERLESS_FILL"] == "title,tags"  # in the list's order
    answer = page.save({"PAPERLESS_FILL": "title,colour"})
    assert answer.status_code == 400 and "unknown: colour" in answer.json()["detail"]
    # None of them: "none" where empty would mean the default.
    assert page.save({"PAPERLESS_FILL_EXISTING_ONLY": "none"}).status_code == 200
    assert page.stored()["PAPERLESS_FILL_EXISTING_ONLY"] == "none"
    # custom_fields needs the names: the service would refuse it at start.
    answer = page.save({"PAPERLESS_FILL": "title,custom_fields"})
    assert answer.status_code == 400 and "PAPERLESS_FILL_CUSTOM_FIELDS" in answer.json()["detail"]
    sections = {s["id"]: s for s in page.client.get("/api/settings").json()["sections"]}
    assert sections["fill"]["title"] == "What the AI fills in"
    # The summary follows the running settings, which change with the restart.
    assert sections["fill"]["summary"] == "Off"
    assert settings_file.summarize("fill", Settings.from_env(environ=page.ui.stored.environment({}))) == "Fills title, tags · built-in prompt"


def test_the_check_runs_in_its_own_environment(page):
    # Checking a change must not touch the process environment the running service reads.
    before = dict(os.environ)
    assert page.save({"ANTHROPIC_LLM_MODEL": "claude-other"}).status_code == 200
    assert dict(os.environ) == before
    assert page.checked[-1].anthropic_llm_model == "claude-other" and config.Settings.from_env().anthropic_llm_model != "claude-other"


def test_the_keys_are_checked_only_when_what_the_check_sees_changes(page):
    assert page.save({"TITLE_LANGUAGE": "German", "LOG_LEVEL": "DEBUG"}).json()["restart"] is True
    assert page.checked == []
    assert page.save({"ANTHROPIC_OCR_MODEL": "claude-other"}).status_code == 200
    assert [s.anthropic_ocr_model for s in page.checked] == ["claude-other"]


def test_the_same_key_again_moves_with_its_address(page):
    assert page.save({"OPENAI_API_KEY": "sk-1", "LLM_PROVIDER": "claude", "STACKS_TEXT_SOURCE": "claude"}).status_code == 200
    answer = page.save({"OPENAI_API_BASE": "https://proxy.example.com/v1", "OPENAI_API_KEY": "sk-1"})
    assert answer.status_code == 200 and answer.json()["changed"] == ["OPENAI_API_BASE"]


def test_only_the_admin_changes_settings(page):
    page.ui.accounts.add_user("ben", PASSWORD)
    other = TestClient(api.create_app(page.settings, web=page.ui), headers=HEADER)
    assert other.post("/api/session", json={"username": "ben", "password": PASSWORD}).status_code == 200
    assert other.get("/api/settings").json()["can_edit"] is False
    answer = other.put("/api/settings", json={"password": PASSWORD, "changes": {"PAPERLESS_TAGS": "3"}})
    assert answer.status_code == 403 and not page.path.exists()
    assert page.client.get("/api/settings").json()["can_edit"] is True


def test_a_container_secret_keeps_a_stored_address_out(env, monkeypatch):
    # Stored on the page first; then the container sets the key that goes there.
    write(env / "work" / "settings.json", {"OPENAI_API_BASE": "https://old.example.com/v1"})
    environ = {"WORK_DIR": str(env / "work"), "OPENAI_API_KEY": "container-key"}
    settings_file.apply(environ)
    assert "OPENAI_API_BASE" not in environ
    monkeypatch.setenv("OPENAI_API_KEY", "container-key")
    monkeypatch.setenv("LLM_PROVIDER", "claude")
    monkeypatch.setenv("STACKS_TEXT_SOURCE", "claude")
    page = Page()
    page.log_in()
    field = page.field("OPENAI_API_BASE")
    assert field["locked_by"] == "OPENAI_API_KEY" and field["source"] == "default" and field["value"] == ""
    assert page.ui.stored.environment({}).get("OPENAI_API_BASE", "") == ""


def test_a_file_that_cant_be_written_is_a_clear_error(page, monkeypatch):
    def refuse(path, text):
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(settings_file, "write_private", refuse)
    answer = page.save({"TITLE_LANGUAGE": "German"})
    assert answer.status_code == 503 and "Permission denied" in answer.json()["detail"] and page.restarts == 0
