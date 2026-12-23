"""Poll each profile's inbox and process every PDF once it has stopped growing.

Every profile gets its own worker thread: a document from the scanner must
not wait half an hour behind a 500-page stack. The scanner and Paperless
inputs also work on several files at once; the shared OCR job budget keeps
that within the container's memory. The Mistral client is shared, so all
workers stay within the same request-rate limit.
"""

from __future__ import annotations

import logging
import os
import shutil
import signal
import threading
import time
import traceback
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from . import logging_setup, priority, retention
from .config import Profile, Settings
from .ingress.fetcher import Fetcher
from .pdfops import looks_complete
from .naming import MAX_NAME_BYTES, readable, shorten, unique_path
from .notify import QueueReporter
from .pause import PauseGates, limit_error_in, unavailable_error_in
from .paperless import DuplicateFile, PaperlessClient, PaperlessUnavailable, client_for
from .pipeline import AlreadyInProgress, UploadRecovered, mark_archived, process_for_paperless, process_stack, sha256
from .sharing import Sharer

log = logging.getLogger(__name__)

HEARTBEAT = Path("/tmp/scanbutler.heartbeat")
PAPERLESS_RETRY_SECONDS = 300
PROVIDER_RETRY_SECONDS = 300
# On shutdown, how long the workers get to notice the stop before the
# provider clients are closed under them.
SHUTDOWN_GRACE_SECONDS = 15
HEARTBEAT_SECONDS = 30
FOLDER_RETRY_SECONDS = 60
# A PDF without its end, or an empty one, is taken as still being written;
# only after this long without change is it processed anyway (and then fails
# with a clear error). A file still waiting after this long is named in the
# log once, with the reason.
INCOMPLETE_GRACE_SECONDS = 600
# How often the move of a finished file that couldn't be moved is tried again.
MOVE_RETRY_SECONDS = 600
ERROR_NOTE = ".error.txt"


class EmptyFile(ValueError):
    """A file of 0 bytes: nothing to process, retrying won't help."""


class CannotMove(OSError):
    """A finished file can't leave the inbox; it is still there, whole."""


@dataclass
class Unmoved:
    """A finished file that couldn't leave the inbox: only its move is left to do."""

    signature: tuple[int, int] | None
    finish: Callable[[], None]
    retry_at: float


class InboxWatcher:
    def __init__(
        self,
        settings: Settings,
        profile: Profile,
        backend,
        stop: threading.Event,
        reporter: QueueReporter | None = None,
        gate: PauseGates | None = None,
        paperless=None,
    ) -> None:
        self.settings = settings
        self.profile = profile
        self.backend = backend
        self.stop = stop
        self.reporter = reporter
        self.all_gates = gate or PauseGates.per_provider(settings.pause_retry_minutes * 60)
        # The gates of the providers this input calls; none for a plain upload.
        self.gates = self.all_gates.of(profile.providers)
        self.paperless = paperless
        # While Paperless is unreachable, files wait in the inbox until then.
        self._retry_after = 0.0
        # path -> (size, mtime_ns, monotonic time the file last changed)
        self._seen: dict[Path, tuple[int, int, float]] = {}
        self._incomplete_logged: set[tuple[Path, int]] = set()
        # path -> monotonic time it was first seen, however often it changed since
        self._first_seen: dict[Path, float] = {}
        self._waiting_logged: set[Path] = set()
        self._unmoved: dict[Path, Unmoved] = {}

    def _candidates(self) -> list[Path]:
        inbox = self.profile.inbox
        return sorted(
            p
            for p in inbox.rglob("*")
            if p.is_file() and p.suffix.lower() == ".pdf" and not any(part.startswith(".") for part in p.relative_to(inbox).parts)
        )

    def _ready(self, path: Path, now: float) -> bool:
        try:
            stat = path.stat()
        except FileNotFoundError:
            self._seen.pop(path, None)
            return False
        size, mtime = stat.st_size, stat.st_mtime_ns
        if (unmoved := self._unmoved.get(path)) is not None:
            if unmoved.signature == (size, mtime):
                if now >= unmoved.retry_at:
                    self._settle(path, unmoved.signature, unmoved.finish)
                return False
            del self._unmoved[path]  # another scan under the same name
        self._first_seen.setdefault(path, now)
        previous = self._seen.get(path)
        grace = max(INCOMPLETE_GRACE_SECONDS, self.settings.stable_seconds)
        if previous is None or previous[:2] != (size, mtime):
            self._seen[path] = (size, mtime, now)
            if not (self.settings.stable_seconds == 0 and size > 0):
                return self._still_waiting(path, now, size, "still changing" if previous else "just arrived")
            unchanged = 0.0
        else:
            unchanged = now - previous[2]
            if size == 0:
                # Maybe a scanner that creates the file first and fills it
                # later; after the grace period it fails as empty.
                return unchanged >= grace or self._still_waiting(path, now, size, "empty")
            if unchanged < self.settings.stable_seconds:
                return False
        if looks_complete(path):
            return True
        if unchanged >= grace:
            return True  # truly damaged: let it fail with an error file
        if previous is not None and previous[:2] == (size, mtime) and (path, size) not in self._incomplete_logged:
            self._incomplete_logged.add((path, size))
            log.info("file not completely written yet, waiting", extra={"profile": self.profile.name, "file": path.name})
        return self._still_waiting(path, now, size, "incomplete")

    def _still_waiting(self, path: Path, now: float, size: int, reason: str) -> bool:
        """Name a file in the log once when it has waited longer than the grace period."""
        if now - self._first_seen[path] >= INCOMPLETE_GRACE_SECONDS and path not in self._waiting_logged:
            self._waiting_logged.add(path)
            log.warning(
                "file still waiting",
                extra={
                    "profile": self.profile.name,
                    "file": path.name,
                    "bytes": size,
                    "reason": reason,
                    "minutes": round((now - self._first_seen[path]) / 60),
                },
            )
        return False

    def _move(self, src: Path, root: Path, folder: PurePosixPath) -> Path:
        target = None
        try:
            target_dir = root / folder
            target_dir.mkdir(parents=True, exist_ok=True)
            # Room for " (99)" and, in failed/, for the error note's ending.
            stem = shorten(src.stem, MAX_NAME_BYTES - len(f" (99){src.suffix}{ERROR_NOTE}"))
            target = unique_path(target_dir, stem, src.suffix)
            shutil.move(str(src), target)
        except OSError as exc:
            # move() copies what it can't rename. With the original still in
            # the inbox, the copy (maybe cut off) goes: one more would come
            # with every try, until the disk is full.
            if target is not None and src.exists():
                target.unlink(missing_ok=True)
            raise CannotMove(f"{type(exc).__name__}: {exc}") from exc
        return target

    def _settle(self, path: Path, before: tuple[int, int] | None, finish: Callable[[], None]) -> None:
        """Move a finished file out of the inbox with `finish`, unless another one took its name meanwhile.

        One that can't be moved stays, and isn't processed again: only the
        move is tried again, every MOVE_RETRY_SECONDS.
        """
        source = path.relative_to(self.profile.inbox).as_posix()
        if self._signature(path) != before:
            # What is there now was never read: it stays and is processed next.
            self._unmoved.pop(path, None)
            log.warning("file changed while processing, processing it again", extra={"profile": self.profile.name, "source": source})
            return
        try:
            finish()
        except CannotMove as exc:
            if path not in self._unmoved:
                log.error(
                    "file can't be moved out of the inbox",
                    extra={
                        "profile": self.profile.name,
                        "source": source,
                        "error": str(exc)[:300],
                        "hint": "check that PUID/PGID may write to the inbox and to its target, and that the disk isn't full",
                        "retry_minutes": MOVE_RETRY_SECONDS // 60,
                    },
                )
            self._unmoved[path] = Unmoved(before, finish, time.monotonic() + MOVE_RETRY_SECONDS)
        else:
            self._unmoved.pop(path, None)

    def _skip_probe(self) -> None:
        """The file said nothing about the accounts: let another one probe."""
        for gate in self.gates:
            gate.skip_probe()

    def _done(self) -> None:
        """A file finished without a limit error: its providers' accounts work."""
        for gate in self.gates:
            gate.done()

    def _archive(self, path: Path, folder: PurePosixPath, digest: str | None) -> None:
        """Move a processed original to archive/ and, for an upload, close its ledger entry."""
        if self.profile.upload and digest is None:
            digest = sha256(path)  # of the original, before it is moved
        self._move(path, self.profile.archive, folder)
        if self.profile.upload:
            mark_archived(self.settings, self.profile, digest)

    def _fail(self, path: Path, folder: PurePosixPath, note: str) -> None:
        target = self._move(path, self.profile.failed, folder)
        target.with_name(target.name + ERROR_NOTE).write_text(readable(note), encoding="utf-8")

    @staticmethod
    def _signature(path: Path) -> tuple[int, int] | None:
        try:
            stat = path.stat()
        except OSError:
            return None
        return stat.st_size, stat.st_mtime_ns

    def process(self, path: Path) -> None:
        folder = PurePosixPath(path.parent.relative_to(self.profile.inbox).as_posix())
        before = self._signature(path)
        if self.reporter:
            self.reporter.set_processing(self.profile.name, True)
        with logging_setup.working_on((folder / path.name).as_posix()):
            self._process(path, folder, before)

    def _process(self, path: Path, folder: PurePosixPath, before: tuple[int, int] | None) -> None:
        try:
            if before is not None and before[0] == 0:
                raise EmptyFile("empty file (0 bytes): nothing to process")
            with priority.marked(self.profile.priority):
                if self.profile.upload:
                    process_for_paperless(path, folder, self.settings, self.paperless, self.profile, self.backend)
                else:
                    process_stack(path, folder, self.settings, self.backend, self.profile)
        except AlreadyInProgress:
            # Next round it is either a known duplicate or, if the other upload failed, uploaded.
            log.info("identical file in progress, trying later", extra={"source": (folder / path.name).as_posix()})
            return
        except UploadRecovered as exc:
            digest = exc.digest
            self._settle(path, before, lambda: self._archive(path, folder, digest))
            log.info(
                "upload found from before a restart, archived",
                extra={"profile": self.profile.name, "source": (folder / path.name).as_posix(), "document": exc.document},
            )
        except DuplicateFile as exc:
            # Nothing to fix and nothing to read: no error file, no traceback.
            if not exc.checked_before_upload:  # else no provider was asked
                self._done()
            self._settle(path, before, lambda: self._move(path, self.profile.duplicates, folder))
            log.info(
                "duplicate",
                extra={
                    "profile": self.profile.name,
                    "source": (folder / path.name).as_posix(),
                    "document": exc.document,
                    "found_by": "ledger" if exc.checked_before_upload else "paperless",
                },
            )
        except PaperlessUnavailable as exc:
            # Not this file's fault: keep it in the inbox and try again later.
            self._retry_after = time.monotonic() + PAPERLESS_RETRY_SECONDS
            log.warning(
                "paperless unavailable, retrying later",
                extra={"error": str(exc)[:300], "retry_minutes": PAPERLESS_RETRY_SECONDS // 60},
            )
            return
        except Exception as exc:  # noqa: BLE001 - one bad file must not stop the watcher
            if limit := limit_error_in(exc):
                # Not this file's fault: leave it in the inbox and stop
                # sending more until the account accepts work again.
                refused = self.all_gates.get(limit.provider)
                refused.pause(str(limit))
                return
            if outage := unavailable_error_in(exc):
                # The provider or the network is down: not this file's fault.
                # Keep it in the inbox, like for an unreachable Paperless.
                self._retry_after = time.monotonic() + PROVIDER_RETRY_SECONDS
                log.warning(
                    f"{outage.provider} unavailable, retrying later",
                    extra={"error": str(outage)[:300], "retry_minutes": PROVIDER_RETRY_SECONDS // 60},
                )
                return
            if self.stop.is_set():
                # The service is stopping and may have closed the provider
                # clients under this file: whatever failed, it is not broken.
                log.info("interrupted by shutdown, file stays in the inbox", extra={"profile": self.profile.name, "source": (folder / path.name).as_posix()})
                return
            if self._signature(path) != before:
                # Still being written when it was picked up: not a broken file.
                log.warning(
                    "file changed while processing, trying again later",
                    extra={"profile": self.profile.name, "source": (folder / path.name).as_posix(), "error": str(exc)[:300]},
                )
                return
            if not isinstance(exc, EmptyFile):  # an empty file asked no provider
                # (a plain Paperless upload has no gates: it says nothing about an account)
                self._done()
            log.exception("stack failed", extra={"profile": self.profile.name, "source": (folder / path.name).as_posix()})
            note = f"{type(exc).__name__}: {exc}\n\n{traceback.format_exc()}"
            self._settle(path, before, lambda: self._fail(path, folder, note))
        else:
            self._done()
            self._settle(path, before, lambda: self._archive(path, folder, None))
        finally:
            # Whatever the outcome, this file's probe (if it was one) is over.
            # done() and pause() above already said what it showed; for every
            # other outcome the file said nothing about the accounts, so let
            # another file probe.
            self._skip_probe()
            self._seen.pop(path, None)
            if self.reporter:
                self.reporter.set_processing(self.profile.name, False)

    def poll_once(self) -> None:
        now = time.monotonic()
        if now < self._retry_after:
            return
        ready = [path for path in self._candidates() if self._ready(path, now)]
        if self.profile.priority and len(ready) > 1:
            self._process_parallel(ready)
        else:
            for path in ready:
                if self.stop.is_set() or not self._may_start():
                    break
                self.process(path)
                if now < self._retry_after:
                    break
        # Forget files that vanished from the inbox.
        self._seen = {p: v for p, v in self._seen.items() if p.exists()}
        self._first_seen = {p: v for p, v in self._first_seen.items() if p in self._seen}
        self._waiting_logged &= set(self._seen)
        self._unmoved = {p: v for p, v in self._unmoved.items() if p.exists()}

    def _may_start(self) -> bool:
        # Plain Paperless uploads call no provider, so a pause doesn't stop them.
        allowed = [gate.may_process() for gate in self.gates]
        if all(allowed):
            return True
        # A probe granted by one gate is given back while another one waits.
        for gate, granted in zip(self.gates, allowed):
            if granted:
                gate.skip_probe()
        return False

    def _paused(self) -> bool:
        return any(gate.paused for gate in self.gates)

    def _process_parallel(self, ready: list[Path]) -> None:
        """Work on several scans at once; their OCR shares the job budget."""
        if self._paused():
            # One probe on its own first; the rest only once it got through.
            if not self._may_start():
                return
            self.process(ready[0])
            if self._paused() or len(ready) == 1:
                return
            ready = ready[1:]
        submitted = []
        with ThreadPoolExecutor(max_workers=min(len(ready), self.settings.ocrmypdf_jobs)) as pool:
            for path in ready:
                # While paused, may_process lets exactly one probe through.
                if self.stop.is_set() or time.monotonic() < self._retry_after or not self._may_start():
                    break
                submitted.append((path, pool.submit(self.process, path)))
        # What escapes process() (the move to failed/ raising, say) sits in the
        # future; without this it would be dropped with no log line.
        for path, future in submitted:
            if (error := future.exception()) is not None:
                log.error(
                    "inbox poll failed",
                    exc_info=error,
                    extra={"profile": self.profile.name, "source": path.relative_to(self.profile.inbox).as_posix()},
                )

    def _create(self, folders: list[Path]) -> bool:
        try:
            for directory in folders:
                directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            log.error(
                "cannot create the input folders; check that PUID/PGID may write there",
                extra={
                    "profile": self.profile.name,
                    "error": f"{type(exc).__name__}: {exc}",
                    "uid": os.getuid(),
                    "gid": os.getgid(),
                    "retry_s": FOLDER_RETRY_SECONDS,
                },
            )
            return False
        return True

    def run(self) -> None:
        folders = [self.profile.inbox, self.profile.archive, self.profile.failed]
        if not self.profile.upload:
            folders.append(self.profile.output)
        while not self._create(folders):
            if self.stop.wait(FOLDER_RETRY_SECONDS):
                return
        log.info("watching inbox", extra={"profile": self.profile.name, "inbox": str(self.profile.inbox)})
        while not self.stop.is_set():
            try:
                self.poll_once()
            except Exception:  # noqa: BLE001 - e.g. the share went away for a moment
                log.exception("inbox poll failed", extra={"profile": self.profile.name})
            self.stop.wait(self.settings.poll_interval)


def run_all(settings: Settings, backend, held: Mapping[str, str] | None = None) -> None:
    """Watch every enabled profile until SIGTERM/SIGINT.

    `held`: providers whose key or model was refused at start, with the reason
    (keycheck.held); their files wait until the settings page fixes it.
    """
    settings.work_dir.mkdir(parents=True, exist_ok=True)
    stop = threading.Event()

    def request_stop(*_: object) -> None:
        log.info("shutdown requested")
        stop.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)

    gate = PauseGates.per_provider(settings.pause_retry_minutes * 60)
    for provider, reason in (held or {}).items():
        gate.get(provider).hold(reason)
    # Counts the files being worked on, for the webhook and the web interface.
    reporter = QueueReporter(
        settings.queue_webhook_url,
        settings.profiles,
        settings.queue_webhook_check_seconds,
        settings.queue_webhook_heartbeat_seconds,
        gate=gate,
    )
    helpers: list[threading.Thread] = []  # side threads the loop below watches too
    if settings.queue_webhook_url:
        helper = threading.Thread(target=reporter.run, args=(stop,), name="queue-webhook", daemon=True)
        helper.start()
        helpers.append(helper)
        log.info("queue webhook enabled", extra={"heartbeat_s": settings.queue_webhook_heartbeat_seconds})

    if settings.paperless_share_kinds:
        sharer = Sharer(
            PaperlessClient(settings.paperless_url, settings.paperless_token),
            settings.paperless_share_kinds,
            settings.paperless_share_tags_readonly,
            settings.paperless_share_tags_minutes * 60,
        )
        helper = threading.Thread(target=sharer.run, args=(stop,), name="share-objects", daemon=True)
        helper.start()
        helpers.append(helper)
    workers = [
        threading.Thread(
            # Each Paperless input uploads with its own token, as its own user.
            target=InboxWatcher(
                settings, profile, backend, stop, reporter, gate, client_for(profile.paperless) if profile.upload else None
            ).run,
            name=profile.name,
            daemon=True,
        )
        for profile in settings.profiles
    ]
    for worker in workers:
        worker.start()
    # Mail accounts and cloud folders; idle until the first account is set up.
    ingress = Fetcher.create(settings, stop)
    helper = threading.Thread(target=ingress.run, name="ingress", daemon=True)
    helper.start()
    helpers.append(helper)
    services: list[threading.Thread] = []
    if settings.http_enabled:
        from .api import serve

        services = serve(settings, stop, reporter, ingress)

    # Old work folders go at start and then every few hours, in a thread of
    # their own: a cleanup on a slow disk must not hold up the heartbeat.
    # Not watched: a cleanup that ends stops nothing.
    def clean_periodically() -> None:
        while not stop.is_set():
            try:
                retention.clean(settings)
            except Exception:  # noqa: BLE001 - cleanup must never stop the watcher
                log.exception("work folder cleanup failed")
            stop.wait(retention.CHECK_SECONDS)

    threading.Thread(target=clean_periodically, name="cleanup", daemon=True).start()

    # The main thread keeps the healthcheck heartbeat going; a single stack
    # can take an hour, which must not count as hung.
    watched = [*workers, *helpers, *services]

    def ended() -> list[str]:
        # Any thread that ends stops the service (s6 restarts it): until then
        # the heartbeat would say healthy while an inbox, the API, the webhook
        # or the sharing is dead.
        return [thread.name for thread in watched if not thread.is_alive()]

    while not stop.is_set() and not ended():
        HEARTBEAT.touch()
        stop.wait(HEARTBEAT_SECONDS)
    if not stop.is_set():
        log.error("stopped: an input or the API is no longer running", extra={"threads": ended()})
        stop.set()
    # The caller closes the provider clients next; give the workers a moment to
    # leave their current file first (they are daemons, so a long OCR is not waited for).
    deadline = time.monotonic() + SHUTDOWN_GRACE_SECONDS
    for thread in workers:
        thread.join(max(0.0, deadline - time.monotonic()))
    log.info("stopped")
