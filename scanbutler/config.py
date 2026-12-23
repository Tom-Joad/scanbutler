"""Runtime configuration, read exclusively from environment variables.

Nothing environment-specific lives in the repository: the API key, paths and
tuning knobs all come from the container's environment (see .env.example).
"""

from __future__ import annotations

import contextvars
import ipaddress
import math
import os
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from .languages import DEFAULT_URL as TESSDATA_DEFAULT_URL
from .languages import LanguageError, parse
from .pdfops import OcrLimits


class ConfigError(RuntimeError):
    """Raised when a required setting is missing or malformed."""


class AmbiguousProvider(ConfigError):
    """More than one provider is set up and a setting that picks one is missing."""


# The cloud services; the settings name them in lower case.
PROVIDERS = ("mistral", "claude", "openai")
TEXT_SOURCES = (*PROVIDERS, "tesseract")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
INFERENCE_GEOS = ("global", "us")
# OpenAI's own API; any other OPENAI_API_BASE is a compatible server.
OPENAI_DEFAULT_BASE = "https://api.openai.com/v1"
OPENAI_DEFAULT_MODEL = "gpt-6-luna"


# The environment the settings are read from: the process environment, or the
# one Settings.from_env(environ=...) was given (the settings page checks a
# change with it before saving, without touching os.environ).
_ENVIRON: contextvars.ContextVar[Mapping[str, str] | None] = contextvars.ContextVar("environ", default=None)


def _env() -> Mapping[str, str]:
    environ = _ENVIRON.get()
    return os.environ if environ is None else environ


def _str(name: str, default: str) -> str:
    value = _env().get(name, "").strip()
    return value or default


def clean_secret(value: str) -> str:
    """A key or token without the invisible characters a copy from a web page or PDF may carry (U+200B, U+FEFF).

    ValueError when it still can't be sent: a header takes ASCII only.
    """
    value = "".join(ch for ch in value if unicodedata.category(ch) != "Cf").strip()
    if not value.isascii():
        raise ValueError("holds a character no key or token has; copy it again")
    return value


def _secret(name: str, notes: list[str]) -> str:
    raw = _env().get(name, "").strip()
    try:
        value = clean_secret(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} {exc}") from None
    if value != raw:
        notes.append(f"{name} held invisible characters; they are left out")
    return value


def _int(name: str, default: int, minimum: int = 0, maximum: int | None = None) -> int:
    raw = _env().get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from exc
    if value < minimum:
        raise ConfigError(f"{name} must be >= {minimum}, got {value}")
    if maximum is not None and value > maximum:
        raise ConfigError(f"{name} must be <= {maximum}, got {value}")
    return value


def _number(name: str, raw: str) -> float:
    """A finite number; `nan` and `inf` parse as floats but are never meant."""
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number, got {raw!r}") from exc
    if not math.isfinite(value):
        raise ConfigError(f"{name} must be a finite number, got {raw!r}")
    return value


def _float(
    name: str,
    default: float,
    minimum: float | None = None,
    maximum: float | None = None,
    above: float | None = None,
) -> float:
    """A finite number; `minimum`/`maximum` are inclusive, `above` is exclusive."""
    raw = _env().get(name, "").strip()
    if not raw:
        return default
    value = _number(name, raw)
    if above is not None and value <= above:
        raise ConfigError(f"{name} must be > {above:g}, got {raw!r}")
    if minimum is not None and value < minimum:
        raise ConfigError(f"{name} must be >= {minimum:g}, got {raw!r}")
    if maximum is not None and value > maximum:
        raise ConfigError(f"{name} must be <= {maximum:g}, got {raw!r}")
    return value


LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")
# How a true/false setting may be written.
TRUE_WORDS = frozenset({"1", "true", "yes", "on"})
FALSE_WORDS = frozenset({"0", "false", "no", "off"})


def _retention_days(notes: list[str]) -> int:
    """WORK_RETENTION_DAYS as 1.9.0 read it: fractions round, negatives mean 0.

    Until the next major version, so that an automatic update doesn't stop a
    container over a value the previous version took; `notes` gets what to warn about.
    """
    raw = _env().get("WORK_RETENTION_DAYS", "").strip()
    if not raw:
        return 30
    value = _number("WORK_RETENTION_DAYS", raw)
    days = max(0, math.floor(value + 0.5))
    if days != value:
        notes.append(f"WORK_RETENTION_DAYS={raw} is not a whole number of days 0 or more; using {days}")
    return days


def _bool(name: str, default: bool) -> bool:
    raw = _env().get(name, "").strip().lower()
    if not raw:
        return default
    if raw in TRUE_WORDS:
        return True
    if raw in FALSE_WORDS:
        return False
    raise ConfigError(f"{name} must be true/false, got {raw!r}")


def _public_url() -> str:
    """WEB_PUBLIC_URL: the address users open the web interface at; passkeys are bound to its host name."""
    raw = _env().get("WEB_PUBLIC_URL", "").strip().rstrip("/")
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
    except ValueError:  # such as an unclosed [ of an IPv6 address
        parts = None
    if (
        parts is None
        or parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.path
        or parts.query
        or parts.fragment
        or parts.username
        or parts.password
    ):
        raise ConfigError(f"WEB_PUBLIC_URL must be the address in the browser, such as https://documentbutler.example.com, got {raw!r}")
    try:
        ipaddress.ip_address(parts.hostname)
    except ValueError:
        pass
    else:
        raise ConfigError(f"WEB_PUBLIC_URL needs a host name, passkeys don't work with an IP address: {raw!r}")
    if parts.scheme == "http" and parts.hostname != "localhost":
        raise ConfigError(f"WEB_PUBLIC_URL must start with https:// (only localhost may use http), got {raw!r}")
    try:
        port = parts.port
    except ValueError as exc:
        raise ConfigError(f"WEB_PUBLIC_URL has an invalid port: {raw!r}") from exc
    # As the browser writes the origin: host name in lower case, no default port.
    default = 443 if parts.scheme == "https" else 80
    return f"{parts.scheme}://{parts.hostname}" + (f":{port}" if port and port != default else "")


def _http_url(name: str, value: str, example: str, problems: list[tuple[str, str]]) -> str:
    """An address the HTTP client (httpx) can send to, checked as leniently as httpx does.

    A malformed one is passed on as it is and noted in `problems` as (name,
    text): until the next major version, an update mustn't stop a container
    whose other inputs work; the settings page refuses to save one. The
    value is never shown: a webhook's address holds its id, and any address
    may hold a password.
    """
    if not value:
        return value
    try:
        url = httpx.URL(value)
    except httpx.InvalidURL:
        problem = "is not a valid address"
    else:
        if url.scheme not in ("http", "https"):
            problem = "must start with http:// or https://"
        elif not url.host:
            problem = "has no host name"
        else:
            return value
    problems.append((name, f"{name} {problem}; it should look like {example}"))
    return value


def _trusted_proxies(notes: list[str]) -> str:
    """WEB_TRUSTED_PROXIES, passed to uvicorn's forwarded_allow_ips as it is.

    uvicorn takes anything but * or addresses and networks as a literal it
    compares with the client's address; over TCP that is always an IP
    address, so such an entry (a host name, a network with host bits set)
    silently trusts nobody. Until the next major version it is only warned
    about, so that an update doesn't stop a container that started before;
    `notes` gets what to warn about.
    """
    raw = _str("WEB_TRUSTED_PROXIES", "*")
    if raw == "*":
        return raw
    for entry in (part.strip() for part in raw.split(",")):
        if not entry:
            continue  # a stray comma; uvicorn ignores it as well
        try:
            if "/" in entry:
                ipaddress.ip_network(entry)
            else:
                ipaddress.ip_address(entry)
        except ValueError:
            notes.append(
                f"WEB_TRUSTED_PROXIES entry {entry!r} trusts nobody: use an IP address or network, such as 172.17.0.1 or 10.0.0.0/8"
            )
    return raw


def _openai_effort(base: str) -> str:
    """OPENAI_REASONING_EFFORT: "off" is never sent; unset or empty is low with OpenAI, not sent elsewhere."""
    value = _str("OPENAI_REASONING_EFFORT", "low" if base == OPENAI_DEFAULT_BASE else "").lower()
    return "" if value == "off" else value


def _naming(name: str) -> bool:
    """on/off, also true/false: whether an input names its documents."""
    raw = _env().get(name, "").strip().lower()
    if not raw or raw in TRUE_WORDS:
        return True
    if raw in FALSE_WORDS:
        return False
    raise ConfigError(f"{name} must be on or off, got {raw!r}")


# Measured: four A4 pages with 1550-dpi colour images, downsampled to 600 dpi
# and OCR'd with 4 jobs, peaked at 1.64 GB. Budget with headroom per parallel
# page, plus a base for the app itself, Ghostscript and uploads.
JOB_MEMORY_GB = 0.75
BASE_MEMORY_GB = 1.0


def memory_limit_bytes() -> int | None:
    """The container's memory limit (cgroup v2/v1), else the machine's total memory."""
    for path in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        try:
            raw = Path(path).read_text().strip()
        except OSError:
            continue
        if raw.isdigit() and int(raw) < 1 << 60:  # cgroup v1 reports "no limit" as a huge number
            return int(raw)
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) * 1024
    except OSError:
        pass
    return None


CONFIG_DIR = Path("/config")


def default_work_dir(data: Path) -> Path:
    """The work folder when WORK_DIR is not set: /config, as in every
    linuxserver.io container. Outside the container (tests), data/work."""
    return CONFIG_DIR if CONFIG_DIR.is_dir() else data / "work"


def available_cpus() -> int:
    """CPUs this container may use: its CPU set and any --cpus quota (cgroup v2/v1).

    os.cpu_count() reports every core of the host, even with --cpus=2.
    """
    try:
        cpus = len(os.sched_getaffinity(0))  # honours --cpuset-cpus
    except (AttributeError, OSError):
        cpus = os.cpu_count() or 1
    quota = None
    try:
        limit, period = Path("/sys/fs/cgroup/cpu.max").read_text().split()[:2]
        if limit != "max":
            quota = int(limit) / int(period)
    except (OSError, ValueError):
        try:
            limit = int(Path("/sys/fs/cgroup/cpu/cpu.cfs_quota_us").read_text())
            period = int(Path("/sys/fs/cgroup/cpu/cpu.cfs_period_us").read_text())
            if limit > 0:
                quota = limit / period
        except (OSError, ValueError):
            pass
    if quota is not None:
        # --cpus=1.5 allows one and a half cores' worth of time: one job each.
        cpus = min(cpus, max(1, int(quota)))
    return max(1, cpus)


def auto_jobs(memory_bytes: int | None, cpus: int) -> int:
    """Parallel OCR pages that fit the memory: less memory just means slower."""
    if memory_bytes is None:
        return max(1, min(cpus, 4))
    fitting = int((memory_bytes / 2**30 - BASE_MEMORY_GB) / JOB_MEMORY_GB)
    return max(1, min(cpus, fitting))


# What the Paperless inputs can have a model fill in, as PAPERLESS_FILL names them.
FILL_FIELDS = ("title", "created", "tags", "correspondent", "document_type", "custom_fields")
# The fields that name Paperless objects, which may be limited to existing ones.
FILL_OBJECT_FIELDS = ("tags", "correspondent", "document_type")
FILL_PROMPT_FILE = CONFIG_DIR / "paperless-fill-prompt.txt"


def _names(name: str, default: str = "") -> tuple[str, ...]:
    """A comma-separated list, without blanks and repeats; empty means `default`, `none` nothing."""
    raw = _env().get(name, "").strip() or default
    if raw.lower() == "none":
        return ()
    return tuple(dict.fromkeys(part.strip() for part in raw.split(",") if part.strip()))


def _choices(name: str, allowed: tuple[str, ...], default: str = "") -> tuple[str, ...]:
    values = tuple(value.lower() for value in _names(name, default))
    unknown = [value for value in values if value not in allowed]
    if unknown:
        raise ConfigError(f"{name} takes {', '.join(allowed)}; unknown: {', '.join(unknown)}")
    return values


@dataclass(frozen=True)
class PaperlessFill:
    """What a model fills in for the documents of both Paperless inputs (fill.py)."""

    # Empty: off, and nothing is asked.
    fields: tuple[str, ...] = ()
    # Of FILL_OBJECT_FIELDS: names the model may only pick from what exists.
    existing_only: tuple[str, ...] = ("tags", "document_type")
    # Paperless custom fields the model fills, by name.
    custom_fields: tuple[str, ...] = ()
    prompt_file: Path = FILL_PROMPT_FILE
    # A Paperless user that may see and change the documents of both inputs;
    # empty: each input's own token.
    token: str = field(default="", repr=False)
    unfilled_tag: str = "scanbutler-unfilled"
    marker_tag: str = ""

    @property
    def enabled(self) -> bool:
        return bool(self.fields)

    def restricted(self, kind: str) -> bool:
        return kind in self.existing_only

    @classmethod
    def from_env(cls, notes: list[str]) -> "PaperlessFill":
        fields = _choices("PAPERLESS_FILL", FILL_FIELDS)
        custom = _names("PAPERLESS_FILL_CUSTOM_FIELDS")
        if "custom_fields" in fields and not custom:
            raise ConfigError("PAPERLESS_FILL lists custom_fields, but PAPERLESS_FILL_CUSTOM_FIELDS names none")
        if custom and "custom_fields" not in fields:
            raise ConfigError("PAPERLESS_FILL_CUSTOM_FIELDS is set, but PAPERLESS_FILL doesn't list custom_fields")
        prompt = _env().get("PAPERLESS_FILL_PROMPT_FILE", "").strip()
        if prompt and fields and not Path(prompt).is_file():
            raise ConfigError(f"PAPERLESS_FILL_PROMPT_FILE={prompt} doesn't exist; leave it empty for the built-in prompt")
        return cls(
            fields=fields,
            existing_only=_choices("PAPERLESS_FILL_EXISTING_ONLY", FILL_OBJECT_FIELDS, "tags,document_type"),
            custom_fields=custom,
            prompt_file=Path(prompt) if prompt else FILL_PROMPT_FILE,
            token=_secret("PAPERLESS_FILL_TOKEN", notes),
            unfilled_tag=_str("PAPERLESS_FILL_UNFILLED_TAG", "scanbutler-unfilled"),
            marker_tag=_env().get("PAPERLESS_FILL_MARKER_TAG", "").strip(),
        )


@dataclass(frozen=True)
class PaperlessTarget:
    """Where a Paperless input uploads to, and as which user."""

    url: str
    token: str = field(repr=False)
    tags: tuple[int, ...]
    # The setting that holds the token, for error messages.
    token_setting: str = "PAPERLESS_TOKEN"


@dataclass(frozen=True)
class Profile:
    """One input channel with its own folders.

    `stacks` takes large scans holding many documents and splits them;
    `scanner` takes what a document scanner drops off, one document per file.
    """

    name: str
    root: Path
    split: bool
    # Where the text for splitting and naming comes from: "mistral" (Mistral
    # OCR), "claude" or "openai" (all paid), or "tesseract" (the text layer ocrmypdf
    # adds anyway, free).
    text_source: str = "mistral"
    # Hand the result to Paperless-ngx instead of writing it to output/.
    paperless: PaperlessTarget | None = None
    # Name documents after their content. Off (scanner only): the output
    # keeps the input's file name, and no model is asked.
    naming: bool = True
    # The provider whose chat model splits and names (LLM_PROVIDER).
    chat: str = "mistral"
    # Have the chat model fill in title, tags and more (Paperless inputs, PAPERLESS_FILL).
    fill: bool = False

    @property
    def upload(self) -> bool:
        return self.paperless is not None

    @property
    def env_prefix(self) -> str:
        """Prefix of this input's settings: "paperless-2" -> "PAPERLESS_2"."""
        return self.name.upper().replace("-", "_")

    @property
    def priority(self) -> bool:
        """Single documents someone is waiting for go ahead of stacks."""
        return not self.split

    @property
    def calls(self) -> tuple[tuple[str, str], ...]:
        """(provider, "ocr" or "llm") for each model files of this input call."""
        # Stacks and a naming scanner ask the chat model for names; the
        # Paperless input asks it only to fill in fields (PAPERLESS_FILL).
        used = [(self.text_source, "ocr")] if self.text_source in PROVIDERS else []
        if (not self.upload and self.naming) or self.fill:
            used.append((self.chat, "llm"))
        return tuple(used)

    @property
    def providers(self) -> tuple[str, ...]:
        """The cloud providers files of this input call (and whose pause they obey)."""
        return tuple(dict.fromkeys(provider for provider, _ in self.calls))

    @property
    def inbox(self) -> Path:
        return self.root / "inbox"

    @property
    def output(self) -> Path:
        return self.root / "output"

    @property
    def archive(self) -> Path:
        return self.root / "archive"

    @property
    def failed(self) -> Path:
        return self.root / "failed"

    @property
    def duplicates(self) -> Path:
        """Files Paperless already has. Kept apart from failed/: nothing to fix there."""
        return self.failed / "duplicates"


@dataclass(frozen=True)
class Settings:
    # repr=False: a repr of the settings (a traceback, a debug line) must
    # never carry the key, as with PaperlessTarget.token.
    api_key: str = field(repr=False)
    api_base: str
    ocr_model: str
    llm_model: str
    reasoning_effort: str
    request_timeout: float
    max_rps: float

    profiles: tuple[Profile, ...]
    work_dir: Path

    poll_interval: int
    stable_seconds: int

    ocr_chunk_pages: int
    ocr_mode: str
    batch_poll_seconds: int
    batch_max_wait_hours: float
    ocr_concurrency: int
    llm_concurrency: int

    boundary_window: int
    boundary_step: int
    review_confidence: float
    drop_blank_pages: bool
    blank_max_chars: int
    blank_max_ink: float
    metadata_max_chars: int

    title_language: str
    filename_pattern: str
    no_date_label: str

    ocrmypdf_enabled: bool
    ocrmypdf_languages: str
    tessdata_url: str
    ocrmypdf_jobs: int
    ocrmypdf_extra_args: str
    ocr_limits: OcrLimits

    pause_retry_minutes: float
    paperless_url: str
    paperless_token: str = field(repr=False)
    paperless_max_wait_minutes: float
    paperless_share_tags: bool
    paperless_share_correspondents: bool
    paperless_share_document_types: bool
    paperless_share_tags_readonly: tuple[str, ...]
    paperless_share_tags_minutes: float
    queue_webhook_url: str
    queue_webhook_check_seconds: int
    queue_webhook_heartbeat_seconds: int
    work_retention_days: int

    log_level: str

    # Claude (Anthropic), next to the Mistral settings above.
    anthropic_api_key: str = field(default="", repr=False)
    anthropic_api_base: str = "https://api.anthropic.com/v1"
    anthropic_ocr_model: str = "claude-haiku-5-5"
    anthropic_llm_model: str = "claude-haiku-5-5"
    anthropic_effort: str = "low"
    anthropic_timeout: float = 300.0
    anthropic_max_rps: float = 1.0
    anthropic_inference_geo: str = "global"
    # OpenAI, or a server that speaks its Chat Completions protocol (OPENAI_API_BASE).
    openai_api_key: str = field(default="", repr=False)
    openai_api_base: str = OPENAI_DEFAULT_BASE
    openai_ocr_model: str = OPENAI_DEFAULT_MODEL
    openai_llm_model: str = OPENAI_DEFAULT_MODEL
    openai_reasoning_effort: str = "low"
    openai_timeout: float = 300.0
    openai_max_rps: float = 1.0
    # Who splits and names: "mistral", "claude" or "openai".
    llm_provider: str = "mistral"
    # Who corrects Tesseract's text layer in the HTTP API.
    api_provider: str = "mistral"

    # HTTP API for other programs (api.py); off unless API_ENABLED.
    api_enabled: bool = False
    api_port: int = 8080
    api_max_upload_mb: int = 100
    api_result_hours: float = 24.0
    # The web interface (web.py) on the same port; on unless WEB_UI_ENABLED=false.
    web_ui_enabled: bool = True
    web_public_url: str = ""
    web_session_days: int = 90
    web_trusted_proxies: str = "*"
    # What a model fills in for Paperless documents; off unless PAPERLESS_FILL.
    paperless_fill: PaperlessFill = field(default_factory=PaperlessFill)
    # Things to warn about once logging is set up (loading the settings runs before).
    notes: tuple[str, ...] = field(default=(), repr=False)
    # Addresses httpx can't send to, as (setting, text); their texts are in
    # `notes` too. The settings page refuses to save one.
    address_problems: tuple[tuple[str, str], ...] = field(default=(), repr=False)

    @classmethod
    def from_env(cls, require_api_key: bool = True, environ: Mapping[str, str] | None = None) -> "Settings":
        """The settings from `environ`, by default the process environment."""
        token = _ENVIRON.set(environ)
        try:
            return cls._from_env(require_api_key)
        finally:
            _ENVIRON.reset(token)

    @classmethod
    def _from_env(cls, require_api_key: bool) -> "Settings":
        notes: list[str] = []
        api_key = _secret("MISTRAL_API_KEY", notes)
        anthropic_key = _secret("ANTHROPIC_API_KEY", notes)
        openai_key = _secret("OPENAI_API_KEY", notes)
        # Addresses httpx can't send to: (name, text), see _http_url.
        address_problems: list[tuple[str, str]] = []
        openai_base = _http_url(
            "OPENAI_API_BASE", _str("OPENAI_API_BASE", OPENAI_DEFAULT_BASE).rstrip("/"), "http://ollama:11434/v1", address_problems
        )
        # How each provider is set up: by its key; OpenAI also by another
        # OPENAI_API_BASE, a compatible server that may need no key (a local one).
        set_up = {
            "mistral": "MISTRAL_API_KEY" if api_key else "",
            "claude": "ANTHROPIC_API_KEY" if anthropic_key else "",
            "openai": "OPENAI_API_KEY" if openai_key else "OPENAI_API_BASE" if openai_base != OPENAI_DEFAULT_BASE else "",
        }
        ready = [provider for provider in PROVIDERS if set_up[provider]]
        # The provider follows the one set up. With several, every setting
        # that picks one has to be explicit (checked below). With none it is
        # Claude, the supported provider; the others only when set up alone.
        default_provider = None if len(ready) > 1 else ready[0] if ready else "claude"
        # Settings left to the default provider while several providers are set up.
        undecided: list[str] = []

        def provider_setting(name: str, fallback: str | None, allowed: tuple[str, ...]) -> str:
            value = _env().get(name, "").strip().lower()
            if not value:
                if fallback is None:
                    undecided.append(name)
                    return PROVIDERS[0]  # placeholder; the settings are refused below
                value = fallback
            if value not in allowed:
                raise ConfigError(f"{name} must be {', '.join(allowed[:-1])} or {allowed[-1]}, got {value!r}")
            return value

        window = _int("BOUNDARY_WINDOW", 12, minimum=3)
        step = _int("BOUNDARY_STEP", max(1, window // 2), minimum=1)
        if step >= window:
            raise ConfigError("BOUNDARY_STEP must be smaller than BOUNDARY_WINDOW")

        pattern = _str("FILENAME_PATTERN", "{title} {date}")
        if "{title}" not in pattern:
            raise ConfigError("FILENAME_PATTERN must contain {title}")

        ocr_mode = _str("OCR_MODE", "batch").lower()
        if ocr_mode not in {"batch", "direct"}:
            raise ConfigError(f"OCR_MODE must be batch or direct, got {ocr_mode!r}")

        try:
            languages = "+".join(parse(_str("OCRMYPDF_LANGUAGES", "deu+eng")))
        except LanguageError as exc:
            raise ConfigError(str(exc)) from exc

        data = Path(_str("DATA_DIR", "/data"))
        # Splitting profits from Mistral OCR's structure; naming a single
        # scanner file showed no measurable difference (README > Choosing the
        # text source), so scanner files skip the paid OCR by default. Without
        # ocrmypdf there is no Tesseract layer to read, so fall back to Mistral.
        scanner_default = "tesseract" if _bool("OCRMYPDF_ENABLED", True) else default_provider
        scanner_naming = _naming("SCANNER_NAMING")
        if not scanner_naming:
            # Only the Tesseract text layer: the output is the searchable PDF
            # under the scanner's own file name.
            if not _bool("OCRMYPDF_ENABLED", True):
                raise ConfigError("SCANNER_NAMING=off needs OCRMYPDF_ENABLED=true: the text layer is all it adds")
            source = _str("SCANNER_TEXT_SOURCE", "tesseract").lower()
            if source in PROVIDERS:
                raise ConfigError(f"SCANNER_TEXT_SOURCE={source} has no use with SCANNER_NAMING=off")
            scanner_default = "tesseract"
        enabled = [
            (name, split, default_source, naming)
            for name, split, default_source, naming in (
                ("stacks", True, default_provider, True),
                ("scanner", False, scanner_default, scanner_naming),
            )
            if _bool(f"{name.upper()}_ENABLED", True)
        ]
        fill = PaperlessFill.from_env(notes)
        # Only asked for when an input names documents or fills in Paperless fields.
        llm_provider = (
            provider_setting("LLM_PROVIDER", default_provider, PROVIDERS)
            if any(naming for *_, naming in enabled) or fill.enabled or _env().get("LLM_PROVIDER", "").strip()
            else default_provider or "claude"
        )
        profiles = [
            Profile(
                name,
                Path(_str(f"{name.upper()}_DIR", str(data / name))),
                split,
                provider_setting(f"{name.upper()}_TEXT_SOURCE", default_source, TEXT_SOURCES),
                naming=naming,
                chat=llm_provider,
            )
            for name, split, default_source, naming in enabled
        ]
        paperless_url = _http_url("PAPERLESS_URL", _env().get("PAPERLESS_URL", "").strip(), "http://paperless:8000", address_problems)
        paperless_token = _secret("PAPERLESS_TOKEN", notes)
        if paperless_url and not paperless_token:
            raise ConfigError("PAPERLESS_URL is set but PAPERLESS_TOKEN is not")
        # The second input uploads with its own token, so its documents
        # belong to another Paperless user; by default on the same instance.
        second_token = _secret("PAPERLESS_2_TOKEN", notes)
        second_raw = _env().get("PAPERLESS_2_URL", "").strip()
        second_url = _http_url("PAPERLESS_2_URL", second_raw, "http://paperless:8000", address_problems) or paperless_url
        if second_raw and not second_token:
            raise ConfigError("PAPERLESS_2_URL is set but PAPERLESS_2_TOKEN is not")
        if second_token and not second_url:
            raise ConfigError("PAPERLESS_2_TOKEN needs PAPERLESS_URL or PAPERLESS_2_URL")
        for name, url, token in (("paperless", paperless_url, paperless_token), ("paperless-2", second_url, second_token)):
            if not (url and token):
                continue
            prefix = name.upper().replace("-", "_")
            try:
                tags = tuple(int(t) for t in _env().get(f"{prefix}_TAGS", "").replace(" ", "").split(",") if t)
            except ValueError as exc:
                raise ConfigError(f"{prefix}_TAGS must be comma-separated tag ids, e.g. 3,7") from exc
            # Paperless (and an AI tagger behind it) does the naming and
            # tagging; this input only adds the Tesseract text layer.
            profiles.append(
                Profile(
                    name,
                    Path(_str(f"{prefix}_DIR", str(data / name))),
                    False,
                    # mistral, claude or openai: the provider's text (with tables)
                    # replaces the document's content in Paperless after upload.
                    provider_setting(f"{prefix}_TEXT_SOURCE", "tesseract", TEXT_SOURCES),
                    PaperlessTarget(url, token, tags, f"{prefix}_TOKEN"),
                    chat=llm_provider,
                    fill=fill.enabled,
                )
            )
        if fill.enabled and not any(p.upload for p in profiles):
            raise ConfigError("PAPERLESS_FILL needs a Paperless input: set PAPERLESS_URL and PAPERLESS_TOKEN")
        if fill.enabled and fill.token and len({p.paperless.url.rstrip("/") for p in profiles if p.upload}) > 1:
            raise ConfigError("PAPERLESS_FILL_TOKEN is for one Paperless instance, but PAPERLESS_2_URL points to another")
        share_tags = _bool("PAPERLESS_SHARE_TAGS", False)
        share_correspondents = _bool("PAPERLESS_SHARE_CORRESPONDENTS", False)
        share_document_types = _bool("PAPERLESS_SHARE_DOCUMENT_TYPES", False)
        for name, on in (
            ("PAPERLESS_SHARE_TAGS", share_tags),
            ("PAPERLESS_SHARE_CORRESPONDENTS", share_correspondents),
            ("PAPERLESS_SHARE_DOCUMENT_TYPES", share_document_types),
        ):
            if on and not paperless_url:
                raise ConfigError(f"{name} needs PAPERLESS_URL and PAPERLESS_TOKEN")
        share_minutes = _float("PAPERLESS_SHARE_TAGS_MINUTES", 1.0, above=0)
        for profile in profiles:
            if profile.text_source == "tesseract" and not profile.upload and not _bool("OCRMYPDF_ENABLED", True):
                raise ConfigError(f"{profile.env_prefix}_TEXT_SOURCE=tesseract needs OCRMYPDF_ENABLED=true")
        api_enabled = _bool("API_ENABLED", False)
        api_provider = provider_setting("API_TEXT_SOURCE", default_provider, PROVIDERS) if api_enabled else default_provider or "claude"
        # Less than an hour would remove results before a program polling now and then fetches them.
        result_hours = _float("API_RESULT_HOURS", 24.0, minimum=1)
        log_level = _str("LOG_LEVEL", "INFO").upper()
        if log_level not in LOG_LEVELS:
            raise ConfigError(f"LOG_LEVEL must be one of {', '.join(LOG_LEVELS)}, got {log_level!r}")
        if not profiles and not api_enabled:
            raise ConfigError("STACKS_ENABLED and SCANNER_ENABLED are both off")
        if api_enabled and not _bool("OCRMYPDF_ENABLED", True):
            raise ConfigError("API_ENABLED=true needs OCRMYPDF_ENABLED=true: the API returns a searchable PDF")
        if undecided:
            names = [set_up[provider] for provider in ready]
            raise AmbiguousProvider(
                f"{', '.join(names[:-1])} and {names[-1]} are {'both' if len(names) == 2 else 'all'} set, but nothing says which provider to use, so nothing is processed: "
                f"set {', '.join(undecided)} to {', '.join(ready[:-1])} or {ready[-1]}"
            )
        # A key is only needed by inputs that call its provider: stacks always,
        # the scanner when it names files, Paperless with a cloud TEXT_SOURCE,
        # and the API, with the provider of API_TEXT_SOURCE.
        for provider, setting in (
            ("mistral", "MISTRAL_API_KEY"),
            ("claude", "ANTHROPIC_API_KEY"),
            ("openai", "OPENAI_API_KEY (or OPENAI_API_BASE for a server without a key)"),
        ):
            needing = [p.name for p in profiles if provider in p.providers]
            if api_enabled and provider == api_provider:
                needing.append("api")
            if require_api_key and needing and not set_up[provider]:
                raise ConfigError(f"{setting} is not set; needed by: {', '.join(needing)}")
        effort = _str("ANTHROPIC_EFFORT", "low").lower()
        if effort not in EFFORTS:
            raise ConfigError(f"ANTHROPIC_EFFORT must be one of {', '.join(EFFORTS)}, got {effort!r}")
        geo = _str("ANTHROPIC_INFERENCE_GEO", "global").lower()
        if geo not in INFERENCE_GEOS:
            raise ConfigError(f"ANTHROPIC_INFERENCE_GEO must be global or us, got {geo!r}")
        llm_model = _str("MISTRAL_LLM_MODEL", "mistral-large-4-0")
        work_dir = _str("WORK_DIR", "")
        mistral_base = _http_url(
            "MISTRAL_API_BASE", _str("MISTRAL_API_BASE", "https://api.mistral.ai/v1").rstrip("/"), "https://api.mistral.ai/v1", address_problems
        )
        tessdata_url = _http_url("TESSDATA_URL", _str("TESSDATA_URL", TESSDATA_DEFAULT_URL), TESSDATA_DEFAULT_URL, address_problems)
        webhook_url = _http_url(
            "QUEUE_WEBHOOK_URL", _env().get("QUEUE_WEBHOOK_URL", "").strip(), "http://homeassistant:8123/api/webhook/<id>", address_problems
        )
        anthropic_base = _http_url(
            "ANTHROPIC_API_BASE", _str("ANTHROPIC_API_BASE", "https://api.anthropic.com/v1").rstrip("/"), "https://api.anthropic.com/v1",
            address_problems,
        )
        return cls(
            api_key=api_key,
            api_base=mistral_base,
            ocr_model=_str("MISTRAL_OCR_MODEL", "mistral-ocr-latest"),
            llm_model=llm_model,
            # Large 4 always reasons, and low is enough here; Large 3 and most
            # other models reject the parameter, so it is not sent for them.
            reasoning_effort=_str("MISTRAL_REASONING_EFFORT", "low" if llm_model.startswith("mistral-large-4") else ""),
            request_timeout=_float("MISTRAL_TIMEOUT", 300.0, above=0),
            max_rps=_float("MISTRAL_MAX_RPS", 1.0, minimum=0),
            profiles=tuple(profiles),
            work_dir=Path(work_dir) if work_dir else default_work_dir(data),
            poll_interval=_int("POLL_INTERVAL", 30, minimum=1),
            stable_seconds=_int("STABLE_SECONDS", 60, minimum=0),
            ocr_chunk_pages=_int("OCR_CHUNK_PAGES", 50, minimum=1),
            ocr_mode=ocr_mode,
            batch_poll_seconds=_int("BATCH_POLL_SECONDS", 15, minimum=1),
            batch_max_wait_hours=_float("BATCH_MAX_WAIT_HOURS", 24.0, above=0),
            ocr_concurrency=_int("OCR_CONCURRENCY", 3, minimum=1),
            llm_concurrency=_int("LLM_CONCURRENCY", 4, minimum=1),
            boundary_window=window,
            boundary_step=step,
            review_confidence=_float("REVIEW_CONFIDENCE", 0.75, minimum=0, maximum=1),
            drop_blank_pages=_bool("DROP_BLANK_PAGES", True),
            blank_max_chars=_int("BLANK_MAX_CHARS", 15),
            # Percent of the page area. Empty scans measure 0-0.05 %, also with the
            # other side showing through; a page in pale print starts at about 0.35 %.
            blank_max_ink=_float("BLANK_MAX_INK_PERCENT", 0.1, minimum=0, maximum=100) / 100,
            metadata_max_chars=_int("METADATA_MAX_CHARS", 24000, minimum=1000),
            title_language=_str("TITLE_LANGUAGE", "the language of the document"),
            filename_pattern=pattern,
            no_date_label=_str("NO_DATE_LABEL", "undated"),
            ocrmypdf_enabled=_bool("OCRMYPDF_ENABLED", True),
            ocrmypdf_languages=languages,
            tessdata_url=tessdata_url,
            ocrmypdf_jobs=(
                auto_jobs(memory_limit_bytes(), available_cpus())
                if _str("OCRMYPDF_JOBS", "auto").lower() == "auto"
                else _int("OCRMYPDF_JOBS", 1, minimum=1)
            ),
            ocrmypdf_extra_args=_env().get("OCRMYPDF_EXTRA_ARGS", "").strip(),
            ocr_limits=OcrLimits(
                max_ocr_mpixels=_int("OCRMYPDF_MAX_OCR_MPIXELS", 50, minimum=1),
                page_timeout=_int("OCRMYPDF_PAGE_TIMEOUT", 300, minimum=10),
                file_timeout_minutes=_int("OCRMYPDF_FILE_TIMEOUT_MINUTES", 120, minimum=1),
                skip_big_mpixels=_int("OCRMYPDF_SKIP_BIG_MPIXELS", 200, minimum=1),
                max_image_dpi=_int("OCRMYPDF_MAX_IMAGE_DPI", 600, minimum=0),
            ),
            pause_retry_minutes=_float("PAUSE_RETRY_MINUTES", 30.0, above=0),
            paperless_url=paperless_url,
            paperless_token=paperless_token,
            paperless_max_wait_minutes=_float("PAPERLESS_MAX_WAIT_MINUTES", 30.0, above=0),
            paperless_share_tags=share_tags,
            paperless_share_correspondents=share_correspondents,
            paperless_share_document_types=share_document_types,
            paperless_share_tags_readonly=tuple(
                name.strip() for name in _env().get("PAPERLESS_SHARE_TAGS_READONLY", "").split(",") if name.strip()
            ),
            paperless_share_tags_minutes=share_minutes,
            queue_webhook_url=webhook_url,
            queue_webhook_check_seconds=_int("QUEUE_WEBHOOK_CHECK_SECONDS", 10, minimum=1),
            queue_webhook_heartbeat_seconds=_int("QUEUE_WEBHOOK_HEARTBEAT_SECONDS", 300, minimum=10),
            work_retention_days=_retention_days(notes),
            log_level=log_level,
            anthropic_api_key=anthropic_key,
            anthropic_api_base=anthropic_base,
            anthropic_ocr_model=_str("ANTHROPIC_OCR_MODEL", "claude-haiku-5-5"),
            anthropic_llm_model=_str("ANTHROPIC_LLM_MODEL", "claude-haiku-5-5"),
            anthropic_effort=effort,
            anthropic_timeout=_float("ANTHROPIC_TIMEOUT", 300.0, above=0),
            anthropic_max_rps=_float("ANTHROPIC_MAX_RPS", 1.0, minimum=0),
            anthropic_inference_geo=geo,
            openai_api_key=openai_key,
            openai_api_base=openai_base,
            openai_ocr_model=_str("OPENAI_OCR_MODEL", OPENAI_DEFAULT_MODEL),
            openai_llm_model=_str("OPENAI_LLM_MODEL", OPENAI_DEFAULT_MODEL),
            # OpenAI's models reason, and low is enough here; compatible servers
            # may reject the parameter, so it is not sent to them unless set.
            # "off" never sends it, for a model of OpenAI's that doesn't reason.
            openai_reasoning_effort=_openai_effort(openai_base),
            openai_timeout=_float("OPENAI_TIMEOUT", 300.0, above=0),
            openai_max_rps=_float("OPENAI_MAX_RPS", 1.0, minimum=0),
            llm_provider=llm_provider,
            api_provider=api_provider,
            api_enabled=api_enabled,
            api_port=_int("API_PORT", 8080, minimum=1, maximum=65535),
            api_max_upload_mb=_int("API_MAX_UPLOAD_MB", 100, minimum=1),
            api_result_hours=result_hours,
            web_ui_enabled=_bool("WEB_UI_ENABLED", True),
            web_public_url=_public_url(),
            web_session_days=_int("WEB_SESSION_DAYS", 90, minimum=1, maximum=3650),
            web_trusted_proxies=_trusted_proxies(notes),
            paperless_fill=fill,
            address_problems=tuple(address_problems),
            notes=(*notes, *(text for _, text in address_problems)),
        )

    @property
    def openai_set_up(self) -> bool:
        """OpenAI by its key, or a compatible server at another OPENAI_API_BASE (maybe without a key)."""
        return bool(self.openai_api_key) or self.openai_api_base != OPENAI_DEFAULT_BASE

    @property
    def paperless_share_kinds(self) -> tuple[str, ...]:
        """The Paperless object kinds to keep ownerless, as API names."""
        return tuple(
            kind
            for kind, on in (
                ("tags", self.paperless_share_tags),
                ("correspondents", self.paperless_share_correspondents),
                ("document_types", self.paperless_share_document_types),
            )
            if on
        )

    @property
    def calls(self) -> tuple[tuple[str, str], ...]:
        """(provider, "ocr" or "llm") for each model the inputs and the API call, without repeats."""
        used = [call for profile in self.profiles for call in profile.calls]
        if self.api_enabled:
            # The API reads text with the provider's OCR model (Claude: line corrections).
            used.append((self.api_provider, "ocr"))
        return tuple(dict.fromkeys(used))

    @property
    def http_enabled(self) -> bool:
        """Whether the HTTP server runs: for the API, the web interface or both."""
        return self.api_enabled or self.web_ui_enabled

    @property
    def web_trusts_every_proxy(self) -> bool:
        """Whether X-Forwarded-For/-Proto are believed from every client (WEB_TRUSTED_PROXIES=*, the default)."""
        return self.web_trusted_proxies == "*"

    @property
    def passkey_rp_id(self) -> str:
        """The host name passkeys are bound to; empty while passkeys are off."""
        return urlsplit(self.web_public_url).hostname or ""

    def rate_file(self, provider: str) -> Path:
        """The request slots of one provider, shared with the API's OCR processes."""
        return self.work_dir / "api" / f"{provider}.rate"

    @property
    def usage_file(self) -> Path:
        """Tokens and pages used per provider (usage.py), shared with the API's OCR processes."""
        return self.work_dir / "usage.json"

    def profile(self, name: str) -> Profile:
        for profile in self.profiles:
            if profile.name == name:
                return profile
        raise ConfigError(f"profile {name!r} is not enabled")

