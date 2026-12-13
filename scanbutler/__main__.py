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
from datetime import date
from pathlib import Path, PurePosixPath

from . import __version__, backfill, dns, fill, keycheck, languages, logging_setup, pdfops, settings_file, usage
from .accounts import AccountError, Accounts, Busy, StoreUnreadable, check_name
from .claude import ClaudeClient
from .config import AmbiguousProvider, ConfigError, Settings, available_cpus, memory_limit_bytes
from .paperless import PaperlessUnavailable, client_for
from .pipeline import mark_archived, process_for_paperless, process_stack, rebuild, sha256
from .provider import ApiError, Providers, pick
from .tokens import TokenError, TokenStore
from .watcher import run_all

log = logging.getLogger("scanbutler")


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


DRY_RUN_SAMPLE = 10


def _fill(args: argparse.Namespace, settings: Settings) -> int:
    """`scanbutler fill`: existing Paperless documents, as JSON lines on stdout.

    --dry-run shows current and proposed values, --apply fills them in as
    Claude batches, --retag swaps a tag, --abandon drops a stopped run's batch.
    Titles and names stay on the terminal; the log gets ids and counts.
    """
    if not settings.paperless_fill.enabled:
        print("error: PAPERLESS_FILL is empty, so there is nothing to fill", file=sys.stderr)
        return 2
    try:
        profile = settings.profile(args.profile)
        selection, choice = _fill_choices(args, settings)
    except (ConfigError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    paperless = client_for(profile.paperless)
    clients = keycheck.clients(settings)
    try:
        filler = fill.Filler(settings, profile, paperless)
        if args.retag:
            print(json.dumps({"documents": backfill.retag(filler, filler.catalog(), *args.retag)}), flush=True)
            return 0
        chat = pick(clients, profile.chat)
        if args.dry_run:
            return _fill_dry_run(args, filler, chat, selection, choice)
        if not isinstance(chat, ClaudeClient):
            print("error: --apply sends the documents to Claude as batches; this input's chat provider is not Claude", file=sys.stderr)
            return 2
        run = backfill.Run(filler, chat, choice, backfill.state_path(settings.work_dir, profile.name))
        if args.abandon:
            print(json.dumps({"abandoned": run.abandon()}), flush=True)
            return 0
        catalog = filler.catalog()
        pending = run.pending()
        documents = backfill.select(filler, catalog, selection, choice)
        print(json.dumps({"estimate": backfill.estimate(filler, catalog, documents, chat.llm_model), "pending_batch": pending and pending["batch"]}), flush=True)
        if not args.yes:
            print("nothing written; add --yes to start", file=sys.stderr)
            return 0
        counts = run.run(documents, settings.batch_poll_seconds, settings.batch_max_wait_hours * 3600)
        print(json.dumps(dict(counts)), flush=True)
        return 0
    except (ValueError, RuntimeError) as exc:
        # Such as a tag named in --tag or --retag that doesn't exist, or no key for the chat provider.
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except (PaperlessUnavailable, ApiError) as exc:
        # Paperless or the provider can't be reached or refused the lists; the
        # documents done so far stand, and a stopped batch is picked up again.
        print(f"error: {exc}", file=sys.stderr)
        return 2
    finally:
        clients.close()
        paperless.close()
        fill.close_clients()


def _fill_choices(args: argparse.Namespace, settings: Settings) -> tuple[backfill.Selection, fill.RunChoice]:
    """The documents and the changes `fill` was asked for; ValueError for a contradiction."""
    # As YYYY-MM-DD, the form they are compared in; ValueError names a bad date.
    days = {name: date.fromisoformat(value).isoformat() if (value := getattr(args, name)) else "" for name in ("created_from", "created_to", "added_from", "added_to")}
    if args.limit is not None and args.limit < 1:
        raise ValueError("--limit takes a number from 1")
    selection = backfill.Selection(
        ids=backfill.parse_ids(args.id_ranges) if args.id_ranges else (),
        tag=args.tag or "",
        limit=args.limit or 0,
        **days,
    )
    fields = None
    if args.fields:
        fields = frozenset(name.strip() for name in args.fields.split(",") if name.strip())
        if not fields or not fields <= set(settings.paperless_fill.fields):
            raise ValueError(f"--fields takes fields of PAPERLESS_FILL: {', '.join(settings.paperless_fill.fields)}")
    writes = args.apply or args.abandon
    if args.ids and not args.dry_run:
        raise ValueError("plain ids are for --dry-run; --apply takes --ids")
    if args.apply:
        if not (args.only_empty or args.overwrite):
            raise ValueError("--apply needs --only-empty or --overwrite")
        if selection.empty and not args.all:
            raise ValueError("--apply needs documents: --ids, --tag, a date range or --all")
    if args.dry_run and not args.ids and selection.empty:
        raise ValueError("--dry-run needs documents: ids, --ids, --tag or a date range")
    if not args.progress_tag.strip():
        raise ValueError("--progress-tag can't be empty")
    # A selection previews what --apply would do: done documents are left out
    # and get the progress tag; plain ids compare with the marker as before.
    preview = writes or not selection.empty
    return selection, fill.RunChoice(fields=fields, only_empty=args.only_empty, progress_tag=args.progress_tag.strip() if preview else "")


def _fill_dry_run(args: argparse.Namespace, filler: fill.Filler, chat, selection: backfill.Selection, choice: fill.RunChoice) -> int:
    ids = list(args.ids)
    if not selection.empty:
        # A sample: the first documents of the selection, DRY_RUN_SAMPLE unless --limit says otherwise.
        sample = dataclasses.replace(selection, limit=selection.limit or DRY_RUN_SAMPLE)
        ids += [doc["id"] for doc in backfill.select(filler, filler.catalog(), sample, choice) if doc["id"] not in ids]
    results = []
    for result in fill.dry_run(filler, ids, chat, choice):
        print(json.dumps(result, ensure_ascii=False), flush=True)
        results.append(result)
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
    return settings_file.path_in(os.environ).parent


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
            if user.admin and (admin := next((u for u in accounts.users() if u.admin), None)):
                print(f"{admin.name!r} is the admin now.", file=sys.stderr)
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
    filling = sub.add_parser("fill", help="fill in PAPERLESS_FILL for documents already in Paperless")
    mode = filling.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="show current and proposed values; write nothing")
    mode.add_argument("--apply", action="store_true", help="fill the documents in, as Claude batches (with --yes)")
    mode.add_argument("--retag", nargs=2, metavar=("OLD", "NEW"), help="replace the tag OLD with NEW on every document")
    mode.add_argument("--abandon", action="store_true", help="cancel the batch of a stopped --apply run")
    filling.add_argument("--profile", default="paperless", choices=["paperless", "paperless-2"], help="the input whose Paperless and token to use")
    filling.add_argument("ids", nargs="*", type=int, metavar="ID", help="Paperless document ids (--dry-run)")
    filling.add_argument("--ids", dest="id_ranges", metavar="RANGES", help="ids and id ranges, such as 1-500,612")
    filling.add_argument("--tag", help="only documents with this tag")
    filling.add_argument("--created-from", metavar="YYYY-MM-DD", help="only documents dated on or after this day")
    filling.add_argument("--created-to", metavar="YYYY-MM-DD", help="only documents dated on or before this day")
    filling.add_argument("--added-from", metavar="YYYY-MM-DD", help="only documents added on or after this day")
    filling.add_argument("--added-to", metavar="YYYY-MM-DD", help="only documents added on or before this day")
    filling.add_argument("--all", action="store_true", help="every document (--apply)")
    filling.add_argument("--limit", type=int, help="at most this many documents")
    filling.add_argument("--fields", metavar="LIST", help="only these fields of PAPERLESS_FILL, comma-separated")
    existing = filling.add_mutually_exclusive_group()
    existing.add_argument("--only-empty", action="store_true", help="leave values a document already has")
    existing.add_argument("--overwrite", action="store_true", help="replace values a document already has")
    filling.add_argument("--progress-tag", default="scanbutler-backfill", help="tag for documents done (default: scanbutler-backfill)")
    filling.add_argument("--yes", action="store_true", help="start --apply after the estimate")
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
            settings_file.apply()
            Settings.from_env()
        except AmbiguousProvider as exc:
            print(exc, file=sys.stderr)
            return 3  # the init step adds a WARNING: nothing is processed
        except ConfigError as exc:
            print(exc, file=sys.stderr)
            return 2
        return 0

    try:
        # Settings made on the web interface fill in what the container leaves unset.
        settings_file.apply()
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
        clients = keycheck.clients(settings)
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
        backend = keycheck.clients(settings)
        try:
            files = rebuild(work, settings, backend or None)
        finally:
            backend.close()
        for path in files:
            print(path)
        return 0

    client = keycheck.clients(settings)
    try:
        if command == "process":
            with logging_setup.working_on((PurePosixPath(args.folder) / args.pdf.name).as_posix()):
                _process_one(args, settings, client)
        else:
            run_all(settings, client)
            # An OCR run still going would outlive the service and, after a
            # restart inside the container, run next to the new one on the same file.
            pdfops.kill_groups()
    finally:
        client.close()
        fill.close_clients()
    return 0


if __name__ == "__main__":
    sys.exit(main())
