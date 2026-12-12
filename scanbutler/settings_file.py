"""Settings made on the web interface's settings page, kept in WORK_DIR/settings.json.

A container variable always wins: the file only fills in the variables that
are unset or empty in the container's environment. `apply()` merges it into
the process environment before the settings are read, so the service, the
`docker exec scanbutler ...` commands and the API's OCR processes (they get
a copy of the environment) all read the same values; config.py stays
environment-based.

The file (mode 0600, written atomically):

    {
      "version": 1,
      "settings": {"ANTHROPIC_LLM_MODEL": "claude-sonnet-5-5", "TITLE_LANGUAGE": "German"}
    }

Values are strings, as in the environment. Names the page doesn't offer are
ignored. `FIELDS` below is the one list of what the page offers; the page,
the checks before saving and the tests all follow it.
"""

from __future__ import annotations

import fcntl
import json
import os
import threading
from collections.abc import Callable, Iterator, Mapping, MutableMapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .config import (
    EFFORTS,
    FALSE_WORDS,
    FILL_FIELDS,
    FILL_OBJECT_FIELDS,
    INFERENCE_GEOS,
    OPENAI_DEFAULT_BASE,
    OPENAI_DEFAULT_MODEL,
    PROVIDERS,
    TEXT_SOURCES,
    TRUE_WORDS,
    ConfigError,
    Settings,
    default_work_dir,
)
from .fileio import write_text

FORMAT_VERSION = 1
FILE_NAME = "settings.json"
# Longest value the page accepts: a model name or URL is far shorter; a prompt is longer.
MAX_VALUE = 2000
MAX_TEXT_FILE = 20000

# The kinds of field: how the page shows it and what it accepts.
TEXT = "text"
NUMBER = "number"
BOOL = "bool"
CHOICE = "choice"
SECRET = "secret"  # write-only: the page shows "set" or "not set", never the value
CHOICES = "choices"  # several of `choices`, stored comma-separated
TEXT_FILE = "textfile"  # a text kept in its own file (a prompt), not in settings.json


class SettingsFileError(ConfigError):
    """settings.json can't be read; the service doesn't start, as with a wrong variable."""


class Refused(ValueError):
    """A change the page can't make; the message says why."""


@dataclass(frozen=True)
class Section:
    id: str
    title: str


@dataclass(frozen=True)
class Field:
    """One setting on the page."""

    name: str  # the variable; for a TEXT_FILE, an id of the page's own
    section: str
    kind: str
    label: str
    help: str
    # The code's default, shown as the placeholder of an empty field.
    default: str = ""
    choices: tuple[str, ...] = ()
    # A warning next to the field: what to think of before changing it.
    care: str = ""
    # SECRET: the address settings it is sent to. Changing one of them needs
    # the secret entered again, and a secret set by a container variable
    # locks them: otherwise the page could send it somewhere else.
    sent_to: tuple[str, ...] = ()
    # TEXT_FILE: where the text lives, from the running settings.
    file: Callable[[Settings], Path] | None = None
    # CHOICES: what "none of them" is stored as; "" goes back to the default.
    none: str = ""
    # The placeholder when it is too long for `default` here (the built-in prompt).
    placeholder: Callable[[], str] | None = None

    @property
    def restart(self) -> bool:
        """Whether a change needs the service restarted; a text file (the prompt) is read while it runs."""
        return self.kind != TEXT_FILE


SECTIONS = (
    Section("claude", "Claude"),
    Section("mistral", "Mistral"),
    Section("openai", "OpenAI"),
    Section("inputs", "Inputs"),
    Section("naming", "Naming"),
    Section("paperless", "Paperless"),
    Section("fill", "What the AI fills in"),
    Section("blank", "Blank pages"),
    Section("ocr", "OCR"),
    Section("notifications", "Notifications"),
    Section("api", "HTTP API"),
    Section("maintenance", "Maintenance"),
)

def _builtin_prompt() -> str:
    from .fill import DEFAULT_PROMPT  # only for the page: the health check needn't load it

    return DEFAULT_PROMPT


_PAID = "A paid provider costs per page; see Choosing the text source in the README."

FIELDS: tuple[Field, ...] = (
    # ---- Claude ----
    Field("ANTHROPIC_API_KEY", "claude", SECRET, "API key", "Needed by every input that calls Claude.", sent_to=("ANTHROPIC_API_BASE",)),
    Field("ANTHROPIC_OCR_MODEL", "claude", TEXT, "OCR model", "The model that reads the pages.", "claude-haiku-5-5"),
    Field("ANTHROPIC_LLM_MODEL", "claude", TEXT, "Naming model", "The model that splits and names.", "claude-haiku-5-5"),
    Field("ANTHROPIC_EFFORT", "claude", CHOICE, "Effort", "Low is enough for reading, splitting and naming.", "low", EFFORTS),
    Field("ANTHROPIC_MAX_RPS", "claude", NUMBER, "Requests per second", "Across all workers; set it below your account's limit.", "1"),
    Field("ANTHROPIC_INFERENCE_GEO", "claude", CHOICE, "Where it runs", "us keeps processing in the US, at 1.1 times the price.", "global", INFERENCE_GEOS),
    Field("ANTHROPIC_TIMEOUT", "claude", NUMBER, "Timeout", "Seconds per request.", "300"),
    Field("ANTHROPIC_API_BASE", "claude", TEXT, "API address", "Only for a proxy in front of Anthropic's API.", "https://api.anthropic.com/v1"),
    # ---- Mistral ----
    Field("MISTRAL_API_KEY", "mistral", SECRET, "API key", "Needed by every input that calls Mistral.", sent_to=("MISTRAL_API_BASE",)),
    Field("MISTRAL_OCR_MODEL", "mistral", TEXT, "OCR model", "Mistral's OCR model.", "mistral-ocr-latest"),
    Field("MISTRAL_LLM_MODEL", "mistral", TEXT, "Naming model", "The model that splits and names.", "mistral-large-4-0"),
    Field("MISTRAL_REASONING_EFFORT", "mistral", TEXT, "Reasoning effort", "low, medium or high, for reasoning models. Empty: low for Mistral Large 4, not sent for other models.", "low for Large 4"),
    Field("MISTRAL_MAX_RPS", "mistral", NUMBER, "Requests per second", "Across all workers; set it below your account's limit.", "1"),
    Field("MISTRAL_TIMEOUT", "mistral", NUMBER, "Timeout", "Seconds per request.", "300"),
    Field("MISTRAL_API_BASE", "mistral", TEXT, "API address", "Mistral's API; see Privacy in the README for the EU address.", "https://api.mistral.ai/v1"),
    # ---- OpenAI ----
    Field("OPENAI_API_KEY", "openai", SECRET, "API key", "Of OpenAI or a compatible service. A server without a key only needs its address.", sent_to=("OPENAI_API_BASE",)),
    Field("OPENAI_API_BASE", "openai", TEXT, "Server address", "Up to /v1: OpenAI, OpenRouter, LM Studio, Ollama and others. Another address than OpenAI's sets the provider up, also without a key.", OPENAI_DEFAULT_BASE),
    Field("OPENAI_OCR_MODEL", "openai", TEXT, "OCR model", "Reads the page images; must accept images.", OPENAI_DEFAULT_MODEL),
    Field("OPENAI_LLM_MODEL", "openai", TEXT, "Naming model", "The model that splits and names.", OPENAI_DEFAULT_MODEL),
    Field("OPENAI_REASONING_EFFORT", "openai", TEXT, "Reasoning effort", "Sent as reasoning_effort. Empty: low with OpenAI, not sent to other servers. off: never sent.", "low with OpenAI"),
    Field("OPENAI_MAX_RPS", "openai", NUMBER, "Requests per second", "Across all workers; 0 means no throttle.", "1"),
    Field("OPENAI_TIMEOUT", "openai", NUMBER, "Timeout", "Seconds per request; more for a local server on a CPU.", "300"),
    # ---- Inputs ----
    Field("LLM_PROVIDER", "inputs", CHOICE, "Naming provider", "Whose model splits and names. Required when more than one provider is set up.", "the provider that is set up", PROVIDERS),
    Field("STACKS_ENABLED", "inputs", BOOL, "Stacks input", "Large scans that are split into documents.", "true"),
    Field("STACKS_TEXT_SOURCE", "inputs", CHOICE, "Stacks text", "Text for splitting and naming stacks. Required when more than one provider is set up. " + _PAID, "the provider that is set up", TEXT_SOURCES),
    Field("SCANNER_ENABLED", "inputs", BOOL, "Scanner input", "One document per file, from a document scanner.", "true"),
    Field("SCANNER_NAMING", "inputs", BOOL, "Name scanner files", "Off: scanner files keep their file name and only get the text layer, no provider is asked.", "true"),
    Field("SCANNER_TEXT_SOURCE", "inputs", CHOICE, "Scanner text", "Text for naming scanner files. " + _PAID, "tesseract", TEXT_SOURCES),
    Field("POLL_INTERVAL", "inputs", NUMBER, "Inbox check", "Seconds between inbox checks.", "30"),
    Field("STABLE_SECONDS", "inputs", NUMBER, "Settle time", "Seconds a file must stay unchanged before it is picked up.", "60"),
    # ---- Naming ----
    Field("TITLE_LANGUAGE", "naming", TEXT, "Title language", "For example English or German.", "the language of the document"),
    Field("FILENAME_PATTERN", "naming", TEXT, "File name", "{title} is required; {date} is YYYY-MM-DD.", "{title} {date}"),
    Field("NO_DATE_LABEL", "naming", TEXT, "Without a date", "Replaces {date} when no date is found.", "undated"),
    Field("BOUNDARY_WINDOW", "naming", NUMBER, "Pages per request", "Pages the model looks at to find where documents start (at least 3).", "12"),
    Field("BOUNDARY_STEP", "naming", NUMBER, "Window step", "How far each window moves on; smaller than the pages per request.", "half the window"),
    Field("REVIEW_CONFIDENCE", "naming", NUMBER, "Review below", "A document the model is less sure of is flagged in review.md (0 to 1).", "0.75"),
    Field("METADATA_MAX_CHARS", "naming", NUMBER, "Text for naming", "Characters per document sent for naming; longer documents are shortened in the middle.", "24000"),
    # ---- Paperless ----
    Field("PAPERLESS_URL", "paperless", TEXT, "Paperless address", "Base URL of Paperless-ngx, e.g. http://paperless:8000. Setting it enables the Paperless input.", care="Documents from the Paperless input are uploaded to this address."),
    Field("PAPERLESS_TOKEN", "paperless", SECRET, "API token", "Of the Paperless user that should own the documents.", sent_to=("PAPERLESS_URL",)),
    Field("PAPERLESS_TAGS", "paperless", TEXT, "Tags", "Comma-separated tag ids to add on upload, e.g. 3,7."),
    Field("PAPERLESS_TEXT_SOURCE", "paperless", CHOICE, "Content", "mistral, claude or openai replaces the document's content with that provider's text, tables included. " + _PAID, "tesseract", TEXT_SOURCES),
    Field("PAPERLESS_MAX_WAIT_MINUTES", "paperless", NUMBER, "Wait for Paperless", "Minutes to wait for Paperless to consume a file before trying again later.", "30"),
    Field("PAPERLESS_2_TOKEN", "paperless", SECRET, "Second user's token", "Setting it enables the second input (paperless-2/inbox/); its uploads belong to that user.", sent_to=("PAPERLESS_2_URL", "PAPERLESS_URL")),
    Field("PAPERLESS_2_URL", "paperless", TEXT, "Second user's address", "Paperless URL for the second input.", "the Paperless address", care="Documents from the second input are uploaded to this address."),
    Field("PAPERLESS_2_TAGS", "paperless", TEXT, "Second user's tags", "Comma-separated tag ids for uploads through the second input."),
    Field("PAPERLESS_2_TEXT_SOURCE", "paperless", CHOICE, "Second user's content", "As Content, for the second input.", "tesseract", TEXT_SOURCES),
    Field("PAPERLESS_SHARE_TAGS", "paperless", BOOL, "Share tags", "Removes the owner from every tag, so all users see it. Needs a superuser token.", "false"),
    Field("PAPERLESS_SHARE_CORRESPONDENTS", "paperless", BOOL, "Share correspondents", "The same for correspondents.", "false"),
    Field("PAPERLESS_SHARE_DOCUMENT_TYPES", "paperless", BOOL, "Share document types", "The same for document types.", "false"),
    Field("PAPERLESS_SHARE_TAGS_READONLY", "paperless", TEXT, "Read-only tags", "Comma-separated tag names that keep their owner and are only visible to other users."),
    Field("PAPERLESS_SHARE_TAGS_MINUTES", "paperless", NUMBER, "Share check", "Minutes between checks, for all three kinds.", "1"),
    # ---- What the AI fills in ----
    Field("PAPERLESS_FILL", "fill", CHOICES, "Fields", "What the chat model fills in for the documents of both Paperless inputs: created is the document's date. None: off.", choices=FILL_FIELDS),
    Field("PAPERLESS_FILL_EXISTING_ONLY", "fill", CHOICES, "Only existing names", "Kinds that only take names that exist in Paperless; the others are created when nothing matches.", "tags,document_type", FILL_OBJECT_FIELDS, none="none"),
    Field("PAPERLESS_FILL_CUSTOM_FIELDS", "fill", TEXT, "Custom fields", "Comma-separated names of the Paperless custom fields to fill, e.g. Amount,Due date; needs custom_fields above."),
    Field("PAPERLESS_FILL_TOKEN", "fill", SECRET, "Fill user's token", "A Paperless user that may see and change the documents of both inputs; reads the lists and sets the fields. Empty: each input's own token.", sent_to=("PAPERLESS_URL", "PAPERLESS_2_URL")),
    Field("PAPERLESS_FILL_MARKER_TAG", "fill", TEXT, "Marker tag", "Added to every document filled or tried, e.g. ai-processed, so an AI tagger running alongside skips it."),
    Field("PAPERLESS_FILL_UNFILLED_TAG", "fill", TEXT, "Unfilled tag", "Added to documents the model couldn't fill.", "scanbutler-unfilled"),
    Field(
        "paperless-fill-prompt", "fill", TEXT_FILE, "Prompt",
        "Your instructions for the model, in plain words; the lists and the form of the answer are added. Empty: the built-in instructions, shown in the empty field. Read for every document: a change needs no restart.",
        file=lambda s: s.paperless_fill.prompt_file, placeholder=_builtin_prompt,
    ),
    # ---- Blank pages ----
    Field("DROP_BLANK_PAGES", "blank", BOOL, "Drop blank pages", "Clearly empty pages are left out of documents and uploads; the original in archive/ keeps them.", "true"),
    Field("BLANK_MAX_INK_PERCENT", "blank", NUMBER, "Ink limit", "A page with less visible ink than this (percent of the page), no small marks and no word is blank. 0 switches the ink check off.", "0.1"),
    Field("BLANK_MAX_CHARS", "blank", NUMBER, "Text limit", "Only with the ink limit at 0: pages with no image and at most this much text are blank.", "15"),
    # ---- OCR ----
    Field("OCRMYPDF_ENABLED", "ocr", BOOL, "Text layer", "Off keeps the scan's own text layer, if any.", "true"),
    Field("OCRMYPDF_LANGUAGES", "ocr", TEXT, "Languages", "Tesseract languages joined with +, e.g. deu+eng+fra. Others than deu and eng are downloaded once.", "deu+eng"),
    Field("OCRMYPDF_JOBS", "ocr", TEXT, "Parallel pages", "A number, or auto: as many as the memory and CPU limits allow.", "auto"),
    Field("OCR_MODE", "ocr", CHOICE, "Provider OCR", "batch: half price, minutes per job. direct: full price, seconds. OpenAI always goes direct.", "batch", ("batch", "direct")),
    Field("OCR_CHUNK_PAGES", "ocr", NUMBER, "Pages per request", "At most 5 with Claude, 1 with OpenAI.", "50"),
    Field("OCR_CONCURRENCY", "ocr", NUMBER, "Parallel OCR requests", "The provider's requests per second still apply.", "3"),
    Field("LLM_CONCURRENCY", "ocr", NUMBER, "Parallel naming requests", "The provider's requests per second still apply.", "4"),
    Field("BATCH_POLL_SECONDS", "ocr", NUMBER, "Batch check", "Seconds between checks of a running batch job.", "15"),
    Field("BATCH_MAX_WAIT_HOURS", "ocr", NUMBER, "Batch limit", "Hours after which a batch job is cancelled and its pages are read directly.", "24"),
    Field("PAUSE_RETRY_MINUTES", "ocr", NUMBER, "Retry while paused", "Minutes between tries while a provider refuses work (spending limit).", "30"),
    Field("OCRMYPDF_MAX_IMAGE_DPI", "ocr", NUMBER, "Image limit", "Images sharper than this (dpi) are downsampled before OCR; 0 disables it.", "600"),
    Field("OCRMYPDF_MAX_OCR_MPIXELS", "ocr", NUMBER, "OCR image size", "Megapixels; larger page images are downsampled for OCR only.", "50"),
    Field("OCRMYPDF_PAGE_TIMEOUT", "ocr", NUMBER, "Page timeout", "Seconds Tesseract may spend on one page.", "300"),
    Field("OCRMYPDF_FILE_TIMEOUT_MINUTES", "ocr", NUMBER, "File timeout", "Minutes one ocrmypdf run may take.", "120"),
    Field("OCRMYPDF_SKIP_BIG_MPIXELS", "ocr", NUMBER, "Skip pages above", "Megapixels; last-resort mode only.", "200"),
    # ---- Notifications ----
    Field("QUEUE_WEBHOOK_URL", "notifications", SECRET, "Queue webhook", "Queue counts are sent here, e.g. a Home Assistant webhook. Its address holds the webhook's id, so it is kept like a key."),
    Field("QUEUE_WEBHOOK_CHECK_SECONDS", "notifications", NUMBER, "Count every", "Seconds between counts of the queue.", "10"),
    Field("QUEUE_WEBHOOK_HEARTBEAT_SECONDS", "notifications", NUMBER, "Resend every", "Seconds after which the counts are sent again without a change.", "300"),
    # ---- HTTP API ----
    Field("API_ENABLED", "api", BOOL, "HTTP API", "Other programs send a file and get a searchable PDF back. Tokens: docker exec scanbutler scanbutler token add NAME.", "false"),
    Field("API_TEXT_SOURCE", "api", CHOICE, "API provider", "Who reads the pages next to Tesseract. Required when more than one provider is set up.", "the provider that is set up", PROVIDERS),
    Field("API_MAX_UPLOAD_MB", "api", NUMBER, "Largest file", "Megabytes.", "100"),
    Field("API_RESULT_HOURS", "api", NUMBER, "Keep results", "Hours a finished job is kept (at least 1).", "24"),
    # ---- Maintenance ----
    Field("WORK_RETENTION_DAYS", "maintenance", NUMBER, "Keep work folders", "Days after which a processed file's work folder is deleted; rebuild works until then. 0 keeps everything.", "30"),
    Field("LOG_LEVEL", "maintenance", CHOICE, "Log level", "How much the container log says.", "INFO", ("DEBUG", "INFO", "WARNING", "ERROR")),
)

# What config.py reads but the page doesn't offer, and why.
_PATH = "a folder inside the container; it follows the volumes, which are set where the container is defined"
_WEB = "the web interface itself: a wrong value could lock everyone out or break the reverse proxy"
CONTAINER_ONLY: dict[str, str] = {
    "DATA_DIR": _PATH,
    "STACKS_DIR": _PATH,
    "SCANNER_DIR": _PATH,
    "PAPERLESS_DIR": _PATH,
    "PAPERLESS_2_DIR": _PATH,
    "WORK_DIR": "the folder this file lives in",
    "API_PORT": "the port inside the container; it changes together with the published port",
    "WEB_UI_ENABLED": _WEB,
    "WEB_PUBLIC_URL": _WEB,
    "WEB_SESSION_DAYS": _WEB,
    "WEB_TRUSTED_PROXIES": _WEB,
    "OCRMYPDF_EXTRA_ARGS": "options for ocrmypdf, which can load code (--plugin)",
    "TESSDATA_URL": "Tesseract loads the files it downloads from there",
    "PAPERLESS_FILL_PROMPT_FILE": "a path inside the container; the page edits the text of the file it names",
}

BY_NAME = {field.name: field for field in FIELDS}
# The fields kept in settings.json (and merged into the environment).
ENV_FIELDS = frozenset(field.name for field in FIELDS if field.kind != TEXT_FILE)


def path_in(environ: Mapping[str, str]) -> Path:
    """WORK_DIR/settings.json, from the environment alone (the other settings may be incomplete)."""
    work = environ.get("WORK_DIR", "").strip()
    if work:
        return Path(work) / FILE_NAME
    return default_work_dir(Path(environ.get("DATA_DIR", "").strip() or "/data")) / FILE_NAME


def read(path: Path) -> dict[str, str]:
    """The stored values; empty without a file. A broken file is a settings error."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise SettingsFileError(f"{path} can't be read: {exc.strerror}") from None
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise SettingsFileError(f"{path} is not valid JSON: {exc}") from None
    if not isinstance(data, dict) or not isinstance(data.get("settings"), dict):
        raise SettingsFileError(f'{path} needs {{"version": {FORMAT_VERSION}, "settings": {{...}}}}')
    version = data.get("version")
    if not isinstance(version, int) or version > FORMAT_VERSION:
        raise SettingsFileError(f"{path} has version {version!r}; this Scanbutler reads version {FORMAT_VERSION}")
    values = {}
    for name, value in data["settings"].items():
        if name not in ENV_FIELDS:
            continue  # not offered on the page; a container variable sets it
        if not isinstance(value, str):
            raise SettingsFileError(f"{path}: {name} must be a string, got {value!r}")
        values[name] = value
    return values


# Names apply() filled in from the file: (the value, the value before or None).
# A second call (tests, a command run twice in one process) puts them back first.
_filled: dict[str, tuple[str, str | None]] = {}
_lock = threading.Lock()


def _unset(environ: Mapping[str, str], name: str) -> bool:
    return not environ.get(name, "").strip()


def _bound_secret(container: Mapping[str, str], name: str) -> str | None:
    """The container-set secret that would be sent to the address `name`, if any."""
    for secret in FIELDS:
        if name in secret.sent_to and not _unset(container, secret.name):
            return secret.name
    return None


def _restore(environ: MutableMapping[str, str]) -> None:
    """Put back what apply() filled in, where nothing changed it since; call with _lock held."""
    for name, (value, before) in _filled.items():
        if environ.get(name) == value:
            if before is None:
                del environ[name]
            else:
                environ[name] = before


def apply(environ: MutableMapping[str, str] = os.environ) -> None:
    """Fill the variables that are unset or empty in `environ` from settings.json.

    Runs before Settings.from_env(), for every command and the health check.
    Raises SettingsFileError when the file can't be read.
    """
    with _lock:
        _restore(environ)
        _filled.clear()
        container = dict(environ)
        for name, value in read(path_in(environ)).items():
            # An address a container-set secret goes to stays the container's.
            if _unset(container, name) and value.strip() and not _bound_secret(container, name):
                _filled[name] = (value, environ.get(name))
                environ[name] = value


def container_environ(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """The container's own environment: `environ` (default os.environ) as it was before apply()."""
    environ = os.environ if environ is None else environ
    with _lock:
        own = dict(environ)
        _restore(own)
        return own


class SettingsFile:
    """settings.json next to the container's environment, for the settings page."""

    def __init__(self, path: Path, container: Mapping[str, str]) -> None:
        self.path = path
        self.container = dict(container)
        self._lock = threading.Lock()

    # ---- what the page shows ----

    def stored(self) -> dict[str, str]:
        return read(self.path)

    def locked_by(self, name: str) -> str | None:
        """The container variable that decides this field, or None when the page may change it."""
        field = BY_NAME[name]
        if field.kind != TEXT_FILE and not _unset(self.container, name):
            return name
        # An address a container-set secret is sent to: changing it would send the secret elsewhere.
        return _bound_secret(self.container, name)

    def view(self, settings: Settings) -> list[dict]:
        """The sections with their fields, as the page shows them; never a secret's value."""
        stored = self.stored()
        sections = []
        for section in SECTIONS:
            fields = []
            for field in (f for f in FIELDS if f.section == section.id):
                locked = self.locked_by(field.name)
                extra = {}
                if field.kind == TEXT_FILE:
                    value = _text_file(field, settings)
                    source = "page" if value else "default"
                    extra["file"] = str(field.file(settings))
                elif locked == field.name:
                    value, source = self.container[field.name].strip(), "container"
                elif not locked and stored.get(field.name, "").strip():
                    value, source = stored[field.name], "page"
                else:
                    value, source = "", "default"
                entry = {
                    "name": field.name,
                    "kind": field.kind,
                    "label": field.label,
                    "help": field.help,
                    "default": field.placeholder() if field.placeholder else field.default,
                    "choices": list(field.choices),
                    "care": field.care,
                    "source": source,
                    "locked_by": locked,
                    "restart": field.restart,
                    **extra,
                }
                if field.kind == SECRET:
                    entry["set"] = bool(value)
                else:
                    entry["value"] = value
                fields.append(entry)
            sections.append({"id": section.id, "title": section.title, "summary": summarize(section.id, settings), "fields": fields})
        return sections

    # ---- changing ----

    def check(self, changes: Mapping[str, str | None]) -> dict[str, str | None]:
        """Normalize the submitted changes; Refused when one can't be made.

        A value of None or "" removes the field's stored value (the default,
        or for a secret: no secret). Changes that equal what is stored are
        dropped, so saving an untouched form changes nothing.
        """
        stored = self.stored()
        wanted: dict[str, str | None] = {}
        for name, raw in changes.items():
            field = BY_NAME.get(name)
            if field is None:
                raise Refused(f"{name} can't be changed on this page")
            locked = self.locked_by(name)
            if locked:
                raise Refused(f"{name} is set by the container variable {locked}")
            value = None if raw is None else _normalize(field, raw)
            if field.kind == TEXT_FILE:
                wanted[name] = value
            elif (value or None) != (stored.get(name) or None):
                wanted[name] = value or None
        # A changed address needs its secret entered again (or removed), else
        # the stored secret would go to whatever address was typed in.
        for secret in FIELDS:
            moved = [a for a in secret.sent_to if a in wanted]
            if moved and secret.name not in changes and stored.get(secret.name):
                where = next(s.title for s in SECTIONS if s.id == secret.section)
                raise Refused(f"enter {secret.name} ({where}) again in the same save as the new {moved[0]}: it is sent to that address")
        return wanted

    def environment(self, changes: Mapping[str, str | None]) -> dict[str, str]:
        """The environment the service would start with after `changes`."""
        environ = dict(self.container)
        for name, value in {**self.stored(), **changes}.items():
            if name in ENV_FIELDS and self.locked_by(name) is None:
                if value:
                    environ[name] = value
                else:
                    environ.pop(name, None)
        return environ

    def save(self, changes: Mapping[str, str | None], settings: Settings) -> None:
        """Write the changes: settings.json (0600, atomic), and any text file."""
        with self._locked():
            values = self.stored()
            for name, value in changes.items():
                field = BY_NAME[name]
                if field.kind == TEXT_FILE:
                    self._write_text_file(field, settings, value or "")
                elif value:
                    values[name] = value
                else:
                    values.pop(name, None)
            if any(BY_NAME[name].kind != TEXT_FILE for name in changes):
                _write_private(self.path, json.dumps({"version": FORMAT_VERSION, "settings": dict(sorted(values.items()))}, indent=2) + "\n")

    @contextmanager
    def _locked(self) -> Iterator[None]:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.path.with_name(f".{FILE_NAME}.lock"), os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield
            finally:
                os.close(fd)

    @staticmethod
    def _write_text_file(field: Field, settings: Settings, text: str) -> None:
        path = field.file(settings)
        # Emptied, not removed: a file a container variable names must keep existing.
        if text or path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            write_text(path, text + "\n" if text else "")


def _text_file(field: Field, settings: Settings) -> str:
    """A TEXT_FILE field's text; empty without the file."""
    try:
        return field.file(settings).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _normalize(field: Field, raw: str) -> str:
    """The value as it is stored: trimmed, booleans as true/false, choices from their list."""
    if field.kind == TEXT_FILE:
        value = raw.replace("\r\n", "\n").strip()
        if len(value) > MAX_TEXT_FILE:
            raise Refused(f"{field.name} is longer than {MAX_TEXT_FILE} characters")
        return value
    value = raw.strip()
    if "\n" in value or "\r" in value or "\x00" in value:
        raise Refused(f"{field.name} must be one line")
    if len(value) > MAX_VALUE:
        raise Refused(f"{field.name} is longer than {MAX_VALUE} characters")
    if not value:
        return ""
    if field.kind == BOOL:
        lowered = value.lower()
        if lowered not in TRUE_WORDS | FALSE_WORDS:
            raise Refused(f"{field.name} must be on or off")
        return "true" if lowered in TRUE_WORDS else "false"
    if field.kind == CHOICE and value not in field.choices:
        raise Refused(f"{field.name} must be one of {', '.join(field.choices)}")
    if field.kind == CHOICES:
        if field.none and value.lower() == field.none:
            return field.none
        picked = {part.strip().lower() for part in value.split(",") if part.strip()}
        unknown = picked - set(field.choices)
        if unknown:
            raise Refused(f"{field.name} takes {', '.join(field.choices)}; unknown: {', '.join(sorted(unknown))}")
        return ",".join(choice for choice in field.choices if choice in picked)
    return value


def _write_private(path: Path, text: str) -> None:
    """Write `path` with mode 0600 through a temporary file, synced before the rename."""
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o600)  # an older .tmp kept its mode
        tmp.replace(path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


# ---- one line per section, from the running settings ----


def _provider(set_up: bool, ocr: str, llm: str) -> str:
    return f"Set up · reads with {ocr} · names with {llm}" if set_up else "Not set up"


def summarize(section: str, s: Settings) -> str:
    """What a section's settings amount to now, in one line."""
    if section == "claude":
        return _provider(bool(s.anthropic_api_key), s.anthropic_ocr_model, s.anthropic_llm_model)
    if section == "mistral":
        return _provider(bool(s.api_key), s.ocr_model, s.llm_model)
    if section == "openai":
        return _provider(s.openai_set_up, s.openai_ocr_model, s.openai_llm_model)
    if section == "inputs":
        parts = []
        for name in ("stacks", "scanner"):
            profile = next((p for p in s.profiles if p.name == name), None)
            if profile is None:
                parts.append(f"{name.capitalize()} off")
            elif profile.naming:
                parts.append(f"{name.capitalize()}: {profile.text_source} text, named by {profile.chat}")
            else:
                parts.append(f"{name.capitalize()}: {profile.text_source} text, not named")
        return " · ".join(parts)
    if section == "naming":
        return f"{s.filename_pattern} · titles in {s.title_language}"
    if section == "paperless":
        uploads = [p for p in s.profiles if p.upload]
        if not uploads:
            return "Off"
        return " · ".join(f"{p.name}: {p.text_source} content" for p in uploads)
    if section == "fill":
        fill = s.paperless_fill
        if not fill.enabled:
            return "Off"
        prompt = "own prompt" if _text_file(BY_NAME["paperless-fill-prompt"], s) else "built-in prompt"
        return f"Fills {', '.join(fill.fields)} · {prompt}"
    if section == "blank":
        if not s.drop_blank_pages:
            return "Blank pages are kept"
        if s.blank_max_ink:
            return f"Dropped below {s.blank_max_ink * 100:g} % ink"
        return f"Dropped at {s.blank_max_chars} characters or fewer"
    if section == "ocr":
        layer = f"Tesseract {s.ocrmypdf_languages}, {s.ocrmypdf_jobs} at a time" if s.ocrmypdf_enabled else "No new text layer"
        return f"{layer} · provider OCR {s.ocr_mode}"
    if section == "notifications":
        return "Queue webhook set" if s.queue_webhook_url else "No queue webhook"
    if section == "api":
        return f"On · {s.api_provider} reads the pages" if s.api_enabled else "Off"
    if section == "maintenance":
        kept = f"Work folders kept {s.work_retention_days} days" if s.work_retention_days else "Work folders kept"
        return f"{kept} · log level {s.log_level}"
    return ""
