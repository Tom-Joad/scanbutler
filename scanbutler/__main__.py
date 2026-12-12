"""Command line entry point: `scanbutler run|process|rebuild|fill|token|user`."""

from __future__ import annotations

import argparse
import dataclasses
import getpass
import json
import logging
import os
import sys
import tempfile
import threading
import traceback
from pathlib import Path, PurePosixPath

from . import __version__, dns, fill, keycheck, languages, logging_setup, pdfops, usage
from .accounts import AccountError, Accounts, Busy, StoreUnreadable, check_name
from .config import AmbiguousProvider, ConfigError, Settings, available_cpus, default_work_dir, memory_limit_bytes
from .claude import ClaudeClient
from .mistral import MistralClient
from .openai import OpenAIClient
from .paperless import client_for
from .pipeline import mark_archived, process_for_paperless, process_stack, rebuild, sha256
from .provider import Providers, pick
from .tokens import TokenError, TokenStore
from .watcher import run_all

log = logging.getLogger("scanbutler")


def _clients(settings: Settings) -> Providers:
    """A client for each provider that is set up (its key, or OpenAI's OPENAI_API_BASE)."""
    clients = Providers()
    if settings.api_key:
        clients["mistral"] = MistralClient(
            settings.api_key,
            settings.api_base,
            settings.ocr_model,
            settings.llm_model,
            settings.request_timeout,
            max_rps=settings.max_rps,
            reasoning_effort=settings.reasoning_effort,
            rate_file=settings.rate_file("mistral") if settings.api_enabled else None,
        )
    if settings.anthropic_api_key:
        clients["claude"] = ClaudeClient(
            settings.anthropic_api_key,
            settings.anthropic_api_base,
            settings.anthropic_ocr_model,
            settings.anthropic_llm_model,
            settings.anthropic_timeout,
            max_rps=settings.anthropic_max_rps,
            effort=settings.anthropic_effort,
            inference_geo=settings.anthropic_inference_geo,
            rate_file=settings.rate_file("claude") if settings.api_enabled else None,
        )
    if settings.openai_set_up:
        clients["openai"] = OpenAIClient(
            settings.openai_api_key,
            settings.openai_api_base,
            settings.openai_ocr_model,
            settings.openai_llm_model,
            settings.openai_timeout,
            max_rps=settings.openai_max_rps,
            reasoning_effort=settings.openai_reasoning_effort,
            rate_file=settings.rate_file("openai") if settings.api_enabled else None,
        )
    return clients


def provider_summary(settings: Settings) -> dict:
    """Which provider each input calls, for the `starting` line."""
    summary: dict = {}
    for profile in settings.profiles:
        entry = {"text": profile.text_source}
        if (not profile.upload and profile.naming) or profile.fill:
            entry["llm"] = profile.chat
        summary[profile.name] = entry
    if settings.api_enabled:
        summary["api"] = {"text": f"tesseract+{settings.api_provider}"}
    return summary


def prepare_tmpdir(work_dir: Path) -> None:
    """Point TMPDIR at the work folder unless it is set.

    ocrmypdf renders every page into the temp dir: several GB for a large
    stack. Inside the work folder they stay on disk instead of a RAM-backed
    /tmp, and the folder has to exist before the first tempfile is created.
    """
    wanted = os.environ.get("TMPDIR") or str(work_dir / "tmp")
    try:
        Path(wanted).mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        fallback = work_dir / "tmp"
        log.warning("TMPDIR not usable, using the work folder", extra={"tmpdir": wanted, "error": str(exc)})
        fallback.mkdir(parents=True, exist_ok=True)
        wanted = str(fallback)
    os.environ["TMPDIR"] = wanted
    tempfile.tempdir = None  # re-read TMPDIR on next use


def prepare_languages(settings: Settings) -> Settings:
    """Download languages that aren't built in; point Tesseract at them.

    Returns the settings with the languages that are actually available.
    """
    wanted = settings.ocrmypdf_languages.split("+")
    ready = languages.prepare(wanted, settings.work_dir / "tessdata", languages.system_dir(), settings.tessdata_url)
    if ready.tessdata:
        os.environ["TESSDATA_PREFIX"] = str(ready.tessdata)
    log.info(
        "languages ready",
        extra={
            "languages": "+".join(ready.languages),
            "downloaded": ready.downloaded,
            "cached": ready.cached,
            "missing": ready.missing,
        },
    )
    return dataclasses.replace(settings, ocrmypdf_languages="+".join(ready.languages))


def _process_one(args: argparse.Namespace, settings: Settings, client: Providers) -> None:
    profile = settings.profile(args.profile)
    if profile.upload:
        paperless = client_for(profile.paperless)
        try:
            document = process_for_paperless(args.pdf, PurePosixPath(args.folder), settings, paperless, profile, client)
        finally:
            paperless.close()
        # The file stays where it is, so nothing is waiting to be archived.
        mark_archived(settings, profile, sha256(args.pdf))
        print(f"Paperless document {document}")
    else:
        profile.output.mkdir(parents=True, exist_ok=True)
        process_stack(args.pdf, PurePosixPath(args.folder), settings, client, profile)


def _fill(args: argparse.Namespace, settings: Settings) -> int:
    """`scanbutler fill --dry-run ID...`: current and proposed values as JSON lines on stdout.

    Titles and names stay on the terminal; the log gets the counts.
    """
    if not settings.paperless_fill.enabled:
        print("error: PAPERLESS_FILL is empty, so there is nothing to fill", file=sys.stderr)
        return 2
    try:
        profile = settings.profile(args.profile)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    paperless = client_for(profile.paperless)
    clients = _clients(settings)
    try:
        filler = fill.Filler(settings, profile, paperless)
        results = []
        for result in fill.dry_run(filler, args.ids, pick(clients, profile.chat)):
            print(json.dumps(result, ensure_ascii=False), flush=True)
            results.append(result)
    finally:
        clients.close()
        paperless.close()
    log.info(
        "fill dry run done",
        extra={
            "documents": len(results),
            "proposed": sum(r.get("proposed") is not None for r in results),
            "unfilled": sum("unfilled" in r for r in results),
            "errors": sum("error" in r for r in results),
        },
    )
    return 0


def _work_dir() -> Path:
    # Only WORK_DIR matters to the token and user commands; the other
    # settings may be incomplete.
    if os.environ.get("WORK_DIR", "").strip():
        return Path(os.environ["WORK_DIR"])
    return default_work_dir(Path(os.environ.get("DATA_DIR", "/data").strip() or "/data"))


def _token(args: argparse.Namespace) -> int:
    store = TokenStore(_work_dir() / "api" / "tokens.json")
    try:
        if args.action == "add":
            print(store.add(args.name))
            print(f"Token for {args.name!r}; it is not shown again.", file=sys.stderr)
        elif args.action == "remove":
            store.remove(args.name)
            print(f"Token {args.name!r} removed.", file=sys.stderr)
        else:
            for known in store.tokens():
                print(f"{known.name}\t{known.created_at}")
    except TokenError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


def _new_password(args: argparse.Namespace) -> str:
    """The password from stdin (--password-stdin) or asked twice on the terminal."""
    if args.password_stdin:
        return sys.stdin.readline().rstrip("\r\n")
    first = getpass.getpass("Password: ")
    if getpass.getpass("Password again: ") != first:
        raise AccountError("the two passwords differ")
    return first


def _user(args: argparse.Namespace) -> int:
    """`scanbutler user add|list|remove|reset`: the users of the web interface."""
    # A JSON line on stderr for the changes, like every other log line.
    logging_setup.configure("INFO", sys.stderr)
    accounts = Accounts(_work_dir() / "web")
    try:
        if args.action == "list":
            for user in accounts.users():
                flags = ["admin"] if user.admin else []
                if not user.password_login:
                    flags.append("password login off")
                flags.append(f"{user.passkeys} passkey" + ("" if user.passkeys == 1 else "s"))
                print(f"{user.name}\t{user.created_at}\t{', '.join(flags)}")
        elif args.action == "remove":
            user = accounts.remove_user(args.name)
            log.info("user_removed", extra={"user_id": user.id})
            print(f"User {args.name!r} removed; their sessions ended.", file=sys.stderr)
        elif args.action == "add":
            # Before the password is asked for, not after.
            if any(u.name == check_name(args.name) for u in accounts.users()):
                raise AccountError(f"a user named {args.name!r} exists already")
            user = accounts.add_user(args.name, _new_password(args))
            log.info("user_added", extra={"user_id": user.id, "admin": user.admin})
            print(f"User {args.name!r} added.", file=sys.stderr)
        else:
            if not any(u.name == args.name for u in accounts.users()):
                raise AccountError(f"no user named {args.name!r}")
            user = accounts.reset_user(args.name, _new_password(args))
            log.warning("user_reset", extra={"user_id": user.id, "password_login": True})
            print(f"New password for {args.name!r}; password login is on, every session ended.", file=sys.stderr)
    except (AccountError, StoreUnreadable) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except Busy:
        print("error: not enough memory to hash the password; try again", file=sys.stderr)
        return 2
    except (EOFError, KeyboardInterrupt):
        print("error: no password given", file=sys.stderr)
        return 2
    return 0


THREAD_STACK_BYTES = 8 * 1024 * 1024


def main(argv: list[str] | None = None) -> int:
    """Run the command; whatever escapes becomes one JSON log line and exit code 1."""
    # musl gives new threads a much smaller stack than glibc's 8 MiB; the
    # native PDF libraries (qpdf, pdfium, lxml) run in worker threads and
    # recurse on deeply nested files.
    threading.stack_size(THREAD_STACK_BYTES)
    # musl also fails a lookup when the DNS server answers NXDOMAIN for the
    # IPv6 address of a name that has an IPv4 one; see dns.py.
    dns.install()
    try:
        return _main(argv)
    except Exception:  # noqa: BLE001 - the last line of defence
        if not logging.getLogger().handlers:
            logging_setup.configure("INFO", sys.stderr)
        log.exception("crashed")
        log.debug("crash traceback", extra={"traceback": traceback.format_exc()})
        return 1


def _main(argv: list[str] | None) -> int:
    parser = argparse.ArgumentParser(prog="scanbutler", description="Turn scanned paper into named, searchable PDFs.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("run", help="watch the inboxes of all enabled profiles (default)")
    one = sub.add_parser("process", help="process a single PDF without moving it")
    one.add_argument("pdf", type=Path)
    one.add_argument("--folder", default="", help="output sub-folder (default: none)")
    one.add_argument(
        "--profile",
        default="stacks",
        choices=["stacks", "scanner", "paperless", "paperless-2"],
        help="stacks: split; scanner: one document per file; paperless: text layer, then upload",
    )
    again = sub.add_parser("rebuild", help="re-cut a stack from its edited plan.json")
    again.add_argument("work_dir", help="the stack's work directory, absolute or relative to WORK_DIR")
    sub.add_parser("check-config", help="check the settings and exit; used by the container's init step")
    filling = sub.add_parser("fill", help="show what PAPERLESS_FILL would set for existing Paperless documents")
    filling.add_argument("--dry-run", action="store_true", required=True, help="write nothing to Paperless (the only mode)")
    filling.add_argument("--profile", default="paperless", choices=["paperless", "paperless-2"], help="the input whose Paperless and token to use")
    filling.add_argument("ids", nargs="+", type=int, metavar="ID", help="Paperless document ids")
    token = sub.add_parser("token", help="manage API tokens")
    token_sub = token.add_subparsers(dest="action", required=True)
    token_sub.add_parser("add", help="create a token for a program; it is shown once").add_argument("name")
    token_sub.add_parser("list", help="list the tokens' names")
    token_sub.add_parser("remove", help="revoke a token").add_argument("name")
    user = sub.add_parser("user", help="manage the users of the web interface")
    user_sub = user.add_subparsers(dest="action", required=True)
    for action, text in (("add", "add a user; the first one is the admin"), ("reset", "set a new password and switch password login on")):
        command_parser = user_sub.add_parser(action, help=text)
        command_parser.add_argument("name")
        command_parser.add_argument("--password-stdin", action="store_true", help="read the password from the first line of stdin")
    user_sub.add_parser("list", help="list the users")
    user_sub.add_parser("remove", help="remove a user and end their sessions").add_argument("name")
    args = parser.parse_args(argv)
    command = args.command or "run"

    if command == "token":
        return _token(args)
    if command == "user":
        return _user(args)
    # The interactive commands print their result on stdout; the log goes
    # to stderr there. `run` logs to stdout, where the container log reads it.
    stream = None if command == "run" else sys.stderr
    if command == "check-config":
        try:
            Settings.from_env()
        except AmbiguousProvider as exc:
            print(exc, file=sys.stderr)
            return 3  # the init step adds a WARNING: nothing is processed
        except ConfigError as exc:
            print(exc, file=sys.stderr)
            return 2
        return 0

    try:
        settings = Settings.from_env(require_api_key=command != "rebuild")
    except ConfigError as exc:
        # A JSON line like every other; LOG_LEVEL itself may be what's wrong.
        logging_setup.configure("INFO", stream)
        if isinstance(exc, AmbiguousProvider):
            log.warning("provider not chosen, nothing is processed", extra={"reason": str(exc)})
        log.error("config_invalid", extra={"reason": str(exc)})
        return 2
    logging_setup.configure(settings.log_level, stream)
    for note in settings.notes:
        log.warning("setting adjusted", extra={"note": note})
    pdfops.configure_jobs(settings.ocrmypdf_jobs)
    usage.configure(settings.usage_file)
    memory = memory_limit_bytes()
    log.info(
        "starting",
        extra={
            "version": __version__,
            "command": command,
            "memory_gb": round(memory / 2**30, 1) if memory else None,
            "cpus": available_cpus(),
            "ocr_jobs_total": settings.ocrmypdf_jobs,
            "ocr_priority": [p.name for p in settings.profiles if p.priority],
            "work_retention_days": settings.work_retention_days,
            "paperless_share": list(settings.paperless_share_kinds),
            "paperless_fill": list(settings.paperless_fill.fields),
            "api": settings.api_port if settings.api_enabled else False,
            "web": settings.api_port if settings.web_ui_enabled else False,
            "providers": provider_summary(settings),
        },
    )
    # A rejected key or an unknown model would fail every file alike: stop
    # (exit code 2, like a wrong setting; the service's finish script then
    # stops the container) instead of moving file after file aside.
    if command == "run":
        clients = _clients(settings)
        try:
            ok = keycheck.check(settings, clients)
        finally:
            clients.close()
        if not ok:
            return 2
    prepare_tmpdir(settings.work_dir)
    if command == "fill":
        return _fill(args, settings)
    if settings.ocrmypdf_enabled and command != "rebuild":
        settings = prepare_languages(settings)

    if command == "rebuild":
        work = Path(args.work_dir)
        if not work.is_absolute():
            work = settings.work_dir / work
        backend = _clients(settings)
        try:
            files = rebuild(work, settings, backend or None)
        finally:
            backend.close()
        for path in files:
            print(path)
        return 0

    client = _clients(settings)
    try:
        if command == "process":
            with logging_setup.working_on((PurePosixPath(args.folder) / args.pdf.name).as_posix()):
                _process_one(args, settings, client)
        else:
            run_all(settings, client)
    finally:
        client.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
