"""Fetches the accounts' documents on schedule, each account on its own.

One supervising thread starts a short-lived thread per due account, at most
POOL at a time. Whatever fails ends up in the account's status; the
supervising thread itself never ends before the service does.
"""

from __future__ import annotations

import copy
import hashlib
import heapq
import json
import logging
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ..config import Settings
from ..naming import readable
from . import sources
from .deliver import NotPdf, active_targets, clean_leftovers, deliver, finish
from .model import MAX_FILE_BYTES, SKIP, TARGETS, Account, AuthFailed, Item, ItemError, Ref, Source, SourceError, Unavailable, is_pdf
from .rules import decide
from .state import DONE, FAILED, NO_PDF, OLD, SKIPPED, Pending, State, StateLost
from .store import AccountStore, Refused

log = logging.getLogger(__name__)

POOL = 4
CHECK_SECONDS = 10  # how often the accounts are looked through for due ones
MAX_TRIES = 3  # fetches that may fail to read an item before it is given up
MAX_UNEXPECTED = 3  # errors nobody foresaw, in a row: then it isn't the items
MAX_BACKOFF = 3600
MAX_RETRY_AFTER = 86400
PREVIEW_SECONDS = 45
PREVIEW_DAYS = 30  # what the preview shows at least, for an account that starts now
PREVIEW_ITEMS = 500
MAIL_TEXT = "mail-text"


class _Interrupted(Exception):
    """The service stops, or the account was changed or deleted meanwhile."""


class _LimitReached(Exception):
    """As many documents as the account allows for one fetch."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _printable(text: str, limit: int) -> str:
    return " ".join(readable(text).split())[:limit]


def _key(key: str) -> str:
    """A source's key as the database takes it."""
    key = key.encode("utf-8", "backslashreplace").decode("utf-8")
    return key if len(key) <= 500 else "sha256:" + hashlib.sha256(key.encode("utf-8")).hexdigest()


def _aware(date: datetime) -> datetime:
    return date if date.tzinfo else date.replace(tzinfo=timezone.utc)


def _in_zone(date: datetime, zone: timezone | None = None) -> datetime:
    """In `zone`, the container's by default; a mail may claim a year where that isn't possible."""
    try:
        return _aware(date).astimezone(zone)
    except (OverflowError, ValueError, OSError):
        return date


def _where(exc: BaseException) -> dict[str, str]:
    """An unforeseen error for the log: its type and place. Its text could quote a mail or a password."""
    trace = exc.__traceback__
    while trace and trace.tb_next:
        trace = trace.tb_next
    place = f"{Path(trace.tb_frame.f_code.co_filename).name}:{trace.tb_lineno}" if trace else ""
    return {"error": type(exc).__name__, "at": place}


@contextmanager
def _foreseen() -> Iterator[None]:
    """Around calls into a source: anything but its own errors becomes one of them."""
    try:
        yield
    except SourceError:
        raise
    except OSError as exc:
        raise Unavailable(f"The connection failed ({type(exc).__name__})") from exc


def mail_name(item: Item) -> str:
    """The file name of a mail's own text."""
    return f"{_in_zone(item.date):%Y-%m-%d} {_printable(item.subject, 200) or 'Mail'}.pdf"


class Fetcher:
    def __init__(self, settings: Settings, store: AccountStore, state: State, stop: threading.Event) -> None:
        self.settings = settings
        self.store = store
        self.state = state
        self.stop = stop
        self._wake = threading.Event()
        self._lock = threading.Lock()
        # All by account id; times are monotonic.
        self._running: set[str] = set()
        self._due: dict[str, float] = {}
        self._revisions: dict[str, str] = {}
        self._refused_until: dict[str, float] = {}  # the server asked to wait
        self._failures: dict[str, int] = {}
        self._logged: dict[str, str] = {}  # the error that is in the log already
        self._resumed: set[str] = set()  # since their running fetch began
        # One delivery at a time per input: between looking for the same
        # content and recording it no other account may deliver it.
        self._delivering = {target: threading.Lock() for target in TARGETS}
        self._cleaned = False

    @classmethod
    def create(cls, settings: Settings, stop: threading.Event) -> Fetcher:
        root = settings.work_dir / "ingress"
        return cls(settings, AccountStore(root / "accounts.json"), State(root / "state.sqlite3"), stop)

    # ---- schedule --------------------------------------------------------

    def run(self) -> None:
        while not self.stop.is_set():
            self._wake.clear()
            try:
                self.tick()
                self._logged.pop("", None)
            except Exception as exc:  # noqa: BLE001 - nothing may end this thread: that would stop the service
                if self._logged.get("") != type(exc).__name__:
                    self._logged[""] = type(exc).__name__
                    log.error("ingress check failed, trying again", extra=_where(exc))
            until = time.monotonic() + CHECK_SECONDS
            while not self.stop.is_set() and time.monotonic() < until and not self._wake.wait(0.5):
                pass

    def wake(self) -> None:
        """Look at the accounts now: one was added or changed."""
        self._wake.set()

    def tick(self) -> None:
        """Start the fetches that are due."""
        entries = self.store.entries()
        if not entries and not self.store.complete():
            return  # never set up (or unreadable, which the store logged): no database either
        ids = {account.id for account, _ in entries}
        if self.store.complete():
            self.state.claim_reset(sorted(ids))
            with self._lock:
                running = set(self._running)
            for gone in set(self.state.ids()) - ids - running:
                self.state.forget(gone)
                for known in (self._due, self._revisions, self._refused_until, self._failures, self._logged):
                    known.pop(gone, None)
        if not self._cleaned:
            clean_leftovers(self.settings, {pending.tmp for pending in self.state.pending()})
            self._cleaned = True
        now = time.monotonic()
        due = []
        for account, revision in entries:
            if self._revisions.get(account.id) != revision:
                # New here or changed by someone: what the server said about the old settings is over.
                first = account.id not in self._revisions
                self._revisions[account.id] = revision
                self._refused_until.pop(account.id, None)
                self._failures.pop(account.id, None)
                self._due[account.id] = now + (self._remaining(account) if first else 0)
            at = max(self._due[account.id], self._refused_until.get(account.id, 0))
            if account.enabled and at <= now and self.state.status(account.id)["paused"] != revision:
                due.append((at, account, revision))
        for _, account, revision in sorted(due, key=lambda entry: entry[0]):
            with self._lock:
                if self.stop.is_set() or len(self._running) >= POOL:
                    break
                if account.id in self._running:
                    continue
                self._running.add(account.id)
                self._resumed.discard(account.id)
            try:
                threading.Thread(target=self._work, args=(account, revision), name=f"ingress-{account.id}", daemon=True).start()
            except RuntimeError:  # no more threads
                self._running.discard(account.id)
                raise

    def _remaining(self, account: Account) -> float:
        """Seconds of the interval left from before a restart."""
        last = self.state.status(account.id)["last_fetch"]
        if not last:
            return 0
        interval = account.interval_minutes * 60
        return min(interval, max(0.0, interval - (_now() - datetime.fromisoformat(last)).total_seconds()))

    def fetch_now(self, account_id: str) -> None:
        """Fetch this account without waiting for its time; Refused with the reason when that can't be."""
        entry = next(((a, r) for a, r in self.store.entries() if a.id == account_id), None)
        if entry is None:
            raise Refused("This account doesn't exist any more")
        account, revision = entry
        if not account.enabled:
            raise Refused("This account is switched off")
        if self.state.status(account_id)["paused"] == revision:
            raise Refused("This account is paused because its login was refused; correct or resume it first")
        wait = self._refused_until.get(account_id, 0) - time.monotonic()
        if wait > 0:
            raise Refused(f"The server asked to wait; next fetch in {int(wait // 60) + 1} min")
        self._due[account_id] = 0
        self.wake()

    def resume(self, account_id: str) -> None:
        """Try an account again that was paused because its login was refused."""
        with self._lock:
            self._resumed.add(account_id)
        self.state.resume(account_id)
        self._due[account_id] = 0
        self.wake()

    # ---- one account -----------------------------------------------------

    def _work(self, account: Account, revision: str) -> None:
        """One fetch with everything that can go wrong; runs in the account's own thread."""
        interval = account.interval_minutes * 60
        delay: float = interval
        try:
            error = paused = ""
            try:
                delivered = self._fetch(account, revision)
            except _Interrupted:
                delay = 0
            except StateLost:
                delay = CHECK_SECONDS  # tick() first tells the new database about the accounts
            except Exception as exc:  # noqa: BLE001 - the account's status says it, the others go on
                with self._lock:
                    resumed = account.id in self._resumed
                if isinstance(exc, AuthFailed):
                    paused = "" if resumed else revision
                    delay = 0 if resumed else interval
                elif isinstance(exc, Unavailable):
                    self._failures[account.id] = tries = self._failures.get(account.id, 0) + 1
                    delay = max(interval, min(MAX_BACKOFF, interval * 2 ** min(tries - 1, 10)))
                    if exc.retry_after and exc.retry_after > 0:
                        asked = min(exc.retry_after, MAX_RETRY_AFTER)
                        delay = max(delay, asked)
                        self._refused_until[account.id] = time.monotonic() + asked
                if isinstance(exc, SourceError):
                    error = _printable(str(exc), 500) or type(exc).__name__
                    details = {"error": error[:300]}
                elif isinstance(exc, sqlite3.Error):
                    error = "The record of what was fetched can't be read or written; see the log"
                    details = _where(exc)
                else:
                    error = f"Unexpected error ({type(exc).__name__}); see the log"
                    details = _where(exc)
                if self._logged.get(account.id) != error:  # once, not with every round
                    self._logged[account.id] = error
                    log.warning("ingress fetch failed", extra={"account": account.name, "kind": account.kind, "paused": bool(paused), **details})
                self.state.stopped(account.id, error, paused)
            else:
                self._failures.pop(account.id, None)
                if self._logged.pop(account.id, None):
                    log.info("ingress fetch works again", extra={"account": account.name})
                if delivered:
                    log.info("ingress fetch finished", extra={"account": account.name, "documents": delivered})
        except Exception as exc:  # noqa: BLE001 - the state can't be written either
            log.error("ingress status not recorded", extra={"account": account.name, **_where(exc)})
        finally:
            with self._lock:
                self._running.discard(account.id)
            if self._revisions.get(account.id) in (None, revision):
                self._due[account.id] = time.monotonic() + delay
            self.wake()

    def _connect(self, account: Account) -> Source:
        # The account as its secrets are stored: a renewed one only replaces what it was made from.
        seen = copy.deepcopy(account)

        def save_secret(name: str, value: str) -> None:
            account.secrets[name] = value
            try:
                if self.store.set_secret(account.id, name, value, seen):
                    seen.secrets[name] = value
            except (Refused, SourceError) as exc:
                # The token in hand works on; the stored one is tried next time.
                log.warning("renewed token not stored", extra={"account": account.name, "error": str(exc)[:200]})

        return sources.connect(account, save_secret)

    @contextmanager
    def _source(self, account: Account) -> Iterator[Source]:
        with _foreseen():
            source = self._connect(account)
        try:
            yield source
        finally:
            try:
                source.close()
            except Exception as exc:  # noqa: BLE001 - it is done with anyway
                log.debug("source not closed", extra=_where(exc))

    def _fetch(self, account: Account, revision: str) -> int:
        """One fetch; returns how many documents were delivered."""
        epoch = self.state.epoch
        self._finish_pending(account)
        since = datetime.fromisoformat(account.since)
        progress = self.state.begin(
            account.id, since, json.dumps(sources.identity(account), sort_keys=True), json.dumps(sorted(account.folders))
        )

        def check() -> None:
            if self.stop.is_set() or self.state.epoch != epoch or self.store.revision(account.id) != revision:
                raise _Interrupted

        run = _Run(self, account, progress.start, progress.baseline, check)
        with self._source(account) as source:
            try:
                complete = run.all_of(source)
            except _LimitReached:
                complete = False
                log.info("ingress limit reached, the rest follows with the next fetch", extra={"account": account.name, "limit": account.limit})
        self.state.succeeded(account.id, complete)
        return run.delivered

    def _finish_pending(self, account: Account) -> None:
        """Complete the deliveries a crash or a full disk cut off."""
        for pending in self.state.pending(account.id):
            current = [pending]

            def journal(tmp: Path, path: Path) -> None:
                current[0] = Pending(tmp, path, *_rest(pending))
                self.state.journal(current[0])

            try:
                path = finish(pending.tmp, pending.path, journal)
            except OSError as exc:
                raise SourceError(f"The inbox of {pending.target} can't be written: {exc.strerror}") from exc
            self.state.arrived(current[0])
            log.info("cut off delivery completed", extra={"account": account.name, "file": path.name, "profile": pending.target})

    def put(self, account: Account, key: str, part: str, target: str, name: str, data: bytes) -> bool:
        """Deliver one document exactly once; False when the input got the same content before."""
        if target not in active_targets(self.settings):
            raise SourceError(f"The input {target} is switched off; choose another target")
        digest = hashlib.sha256(data).hexdigest()
        current: list[Pending] = []

        def journal(tmp: Path, path: Path) -> None:
            current[:] = [Pending(tmp, path, account.id, key, part, target, digest)]
            self.state.journal(current[0])

        with self._delivering[target]:
            if self.state.has_content(target, digest):
                self.state.part_done(account.id, key, part)
                return False
            try:
                path = deliver(self.settings, target, name, data, journal)
            except OSError as exc:
                raise SourceError(f"The inbox of {target} can't be written: {exc.strerror}") from exc
            self.state.arrived(current[0])
        log.info("document fetched", extra={"account": account.name, "file": path.name, "profile": target, "bytes": len(data)})
        return True

    # ---- for the web interface -------------------------------------------

    def test(self, raw: dict) -> list[str]:
        """Log in with the account as entered, saved or not; its folders. Refused or a SourceError says what is wrong."""
        account = self.store.candidate(raw, self.settings)
        try:
            with self._source(account) as source, _foreseen():
                return list(source.folders())
        except SourceError:
            raise
        except Exception as exc:  # noqa: BLE001 - for the page
            log.error("ingress test failed", extra={"kind": account.kind, **_where(exc)})
            raise SourceError(f"Unexpected error ({type(exc).__name__}); see the log") from exc

    def preview(self, raw: dict, limit: int = 50) -> list[dict]:
        """What the account as entered would fetch and where it would go: one row per PDF, newest first.

        Reads listings and headers only. Goes back PREVIEW_DAYS at least, so
        an account that starts now shows something; `before_start` marks what
        it wouldn't fetch. Ends after PREVIEW_SECONDS with what it has by then.
        """
        account = self.store.candidate(raw, self.settings)
        try:
            with self._source(account) as source, _foreseen():
                return self._preview(account, source, limit)
        except (SourceError, StateLost):
            raise
        except Exception as exc:  # noqa: BLE001 - for the page
            log.error("ingress preview failed", extra={"kind": account.kind, **_where(exc)})
            raise SourceError(f"Unexpected error ({type(exc).__name__}); see the log") from exc

    def _preview(self, account: Account, source: Source, limit: int) -> list[dict]:
        deadline = time.monotonic() + PREVIEW_SECONDS
        start = datetime.fromisoformat(account.since)
        since = min(start, _now() - timedelta(days=PREVIEW_DAYS))
        # Only the newest are kept in memory, in whatever order they come.
        dated: list[tuple[datetime, int, Ref]] = []
        undated: deque[Ref] = deque(maxlen=PREVIEW_ITEMS)
        for number, ref in enumerate(source.refs(since)):
            if ref.date is None:
                undated.append(ref)
            elif _aware(ref.date) >= since:
                (heapq.heappushpop if len(dated) >= PREVIEW_ITEMS else heapq.heappush)(dated, (_aware(ref.date), number, ref))
            if time.monotonic() > deadline:
                break
        rows: list[dict] = []
        # Without a date the order of the listing is all there is; most put the newest last.
        for ref in [*(ref for _, _, ref in sorted(dated, reverse=True)), *reversed(undated)]:
            if rows and (len(rows) >= limit or time.monotonic() > deadline):
                break
            try:
                item = source.load(ref)
            except (ItemError, ArithmeticError, LookupError, TypeError, ValueError) as exc:
                reason = str(exc) if isinstance(exc, ItemError) else type(exc).__name__
                rows.append(self._row(ref.date or _now(), "", "", ref, "", None, SKIP, f"can't be read: {reason}", False, start))
                continue
            date = _aware(item.date)
            if date < since:
                continue
            fetched = bool(account.id) and self.state.delivered(account.id, _key(ref.key), item.message_id)
            wanted = [(a, a.name, a.size) for a in item.attachments if is_pdf(a)]
            if account.whole_mail and item.body:
                wanted.append((None, mail_name(item), None))
            for attachment, name, size in wanted:
                decision = decide(account, item, attachment)
                reason = decision.reason if attachment else f"text of the mail, {decision.reason}"
                rows.append(self._row(date, item.sender, item.subject, ref, name, size, decision.target, reason, fetched, start))
        rows.sort(key=lambda row: row["date"], reverse=True)
        return rows[:limit]

    @staticmethod
    def _row(date: datetime, sender: str, subject: str, ref: Ref, file: str, size: int | None, target: str, reason: str, fetched: bool, start: datetime) -> dict:
        return {
            "date": _in_zone(date, timezone.utc).isoformat(timespec="seconds"),
            "sender": _printable(sender, 300),
            "subject": _printable(subject, 300),
            "folder": _printable(ref.folder, 500),
            "file": _printable(file, 300),
            "size": size,
            "target": target,
            "reason": _printable(reason, 300),
            "already_fetched": fetched,
            "before_start": _aware(date) < start,
        }

    def status(self) -> list[dict]:
        """Every account for the status page; `state` is off, paused, fetching, error, waiting (never fetched yet) or ok."""
        rows = []
        for account, revision in self.store.entries():
            row = self.state.status(account.id)
            paused = row.pop("paused") == revision
            running = account.id in self._running
            if not account.enabled:
                state = "off"
            elif paused:
                state = "paused"
            elif running:
                state = "fetching"
            elif row["error"]:
                state = "error"
            else:
                state = "ok" if row["last_success"] else "waiting"
            next_fetch = None
            if account.enabled and not paused and not running and account.id in self._due:
                at = max(self._due[account.id], self._refused_until.get(account.id, 0))
                next_fetch = (_now() + timedelta(seconds=max(0.0, at - time.monotonic()))).isoformat(timespec="seconds")
            rows.append({"id": account.id, "name": account.name, "kind": account.kind, "state": state, "next_fetch": next_fetch, **row})
        return rows


def _place(ref: Ref) -> str:
    """The item together with its folder: a rule may skip it in one and take it in another."""
    return _key(f"{ref.key}\0{ref.folder}")


def _rest(pending: Pending) -> tuple[str, str, str, str, str]:
    return pending.account, pending.key, pending.part, pending.target, pending.sha256


class _Run:
    """One pass over what an account's source lists."""

    def __init__(self, fetcher: Fetcher, account: Account, start: datetime, baseline: bool, check: Callable[[], None]) -> None:
        self.fetcher = fetcher
        self.state = fetcher.state
        self.account = account
        self.start = start
        self.baseline = baseline
        self.check = check  # raises _Interrupted
        self.taken = 0  # what counts for the account's limit
        self.delivered = 0
        self._strange = False  # this item failed with an error nobody foresaw
        self._strange_in_a_row = 0

    def all_of(self, source: Source) -> bool:
        """Work through the listing; True when everything in it is settled."""
        complete = True
        failed = set()  # one try per fetch
        with _foreseen():
            for ref in source.refs(self.start):
                self.check()
                key = _key(ref.key)
                if key in failed or (ref.date and _aware(ref.date) < self.start) or self.state.known(self.account.id, key, _place(ref)):
                    continue
                if not self._try(source, ref, key):
                    failed.add(key)
                    complete = False
        return complete

    def _try(self, source: Source, ref: Ref, key: str) -> bool:
        """Settle one item; False when it has to be tried again."""
        item: Item | None = None
        self._strange = False
        try:
            item = self._guarded(lambda: source.load(ref))
            errors = self._settle(item, key)
        except ItemError as exc:
            errors = [("", str(exc))]
        except (SourceError, StateLost, sqlite3.Error, _Interrupted, _LimitReached):
            raise
        except Exception as exc:  # noqa: BLE001 - what the item holds broke something here
            errors = [("", str(self._unforeseen(exc)))]
        if not errors:
            self._strange_in_a_row = 0
            return True
        settled = self._failed(item, ref, key, *errors[0])
        self._strange_in_a_row = self._strange_in_a_row + 1 if self._strange else 0
        if self._strange_in_a_row >= MAX_UNEXPECTED:
            raise SourceError("Unexpected errors with several items in a row; see the log")
        return settled

    def _failed(self, item: Item | None, ref: Ref, key: str, name: str, reason: str) -> bool:
        """Count the try; True when it was the last and the item is given up."""
        if self.state.failed(self.account.id, key) < MAX_TRIES:
            return False
        delivered = bool(self.state.parts(self.account.id, key))
        name = _printable(name or (item.subject if item else "") or ref.folder, 200)
        reason = _printable(reason, 300)
        self.state.settle(self.account.id, key, DONE if delivered else FAILED, item.message_id if item else "", name, reason)
        log.warning("ingress item given up", extra={"account": self.account.name, "tries": MAX_TRIES, "error": reason})
        return True

    def _unforeseen(self, exc: Exception) -> ItemError:
        self._strange = True
        log.error("ingress item failed", extra={"account": self.account.name, **_where(exc)})
        return ItemError(f"Can't be read ({type(exc).__name__})")

    def _guarded(self, call: Callable):
        """`call` into a source or the mail's rendering; an error nobody foresaw counts against this item only."""
        try:
            with _foreseen():
                return call()
        except SourceError:
            raise
        except Exception as exc:  # noqa: BLE001 - one strange mail must not block the account
            raise self._unforeseen(exc) from exc

    def _settle(self, item: Item, key: str) -> list[tuple[str, str]]:
        """Deliver an item's documents and record it; returns (name, error) for each that has to be tried again."""
        account = self.account
        if item.ref.date is None and not self.baseline and _aware(item.date) < self.start:
            self.state.settle(account.id, key, OLD)
            return []
        if self.state.delivered(account.id, key, item.message_id):
            self.state.settle(account.id, key, DONE, item.message_id)
            return []
        done = self.state.parts(account.id, key)
        errors: list[tuple[str, str]] = []
        notes: list[tuple[str, str]] = []
        for part, name, target, read in self._wanted(item):
            if part in done:
                continue
            self.check()
            if self.taken >= account.limit:
                raise _LimitReached
            try:
                data = self._guarded(read)
                if len(data) > MAX_FILE_BYTES:
                    raise NotPdf(f"larger than {MAX_FILE_BYTES // 2**20} MB")
                self.check()  # reading can take minutes
                self.delivered += self.fetcher.put(account, key, part, target, name, data)
                self.taken += 1
                done.add(part)
            except ItemError as exc:
                errors.append((name, str(exc)))
            except NotPdf as exc:
                notes.append((name, str(exc)))
        notes += [(a.name, f"larger than {MAX_FILE_BYTES // 2**20} MB") for a in item.attachments if self._too_large(a) and decide(account, item, a).target != SKIP]
        if not errors:
            if not notes and not done and self._lacks_pdf(item):
                notes = [(item.subject, NO_PDF)]
            name, note = notes[0] if notes else ("", "")
            self.state.settle(account.id, key, DONE if done else SKIPPED, item.message_id, _printable(name, 200), note, _place(item.ref))
        return errors

    def _lacks_pdf(self, item: Item) -> bool:
        """Whether to say that a mail held no PDF: only in picked folders, since in an inbox most mails have none."""
        return bool(self.account.folders) and not any(map(is_pdf, item.attachments)) and decide(self.account, item, None).target != SKIP

    @staticmethod
    def _too_large(attachment) -> bool:
        return is_pdf(attachment) and (attachment.size or 0) > MAX_FILE_BYTES

    def _wanted(self, item: Item) -> Iterator[tuple[str, str, str, Callable[[], bytes]]]:
        """The item's documents to deliver: (part, name, target, how to read it)."""
        for attachment in item.attachments:
            if is_pdf(attachment) and not self._too_large(attachment):
                target = decide(self.account, item, attachment).target
                if target != SKIP:
                    yield _key(f"file:{attachment.key}"), attachment.name, target, attachment.read
        if self.account.whole_mail and item.body:
            target = decide(self.account, item, None).target
            if target != SKIP:
                yield MAIL_TEXT, mail_name(item), target, lambda: self._mail_pdf(item)

    @staticmethod
    def _mail_pdf(item: Item) -> bytes:
        from ..mailpdf import mail_to_pdf  # loads WeasyPrint; only for accounts that want it

        return mail_to_pdf(item, item.body())
