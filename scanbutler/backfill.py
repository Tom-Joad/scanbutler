"""Filling in documents that are already in Paperless (`documentbutler fill --apply`).

The documents go to Claude as message batches, half the price of direct
requests, in chunks of CHUNK. A document done gets the run's progress tag,
so a later run skips it; one Claude can't fill gets the unfilled tag. The
batch of the chunk in progress is kept in a state file: a run that stops
picks it up again instead of paying twice. `retag` swaps the progress tag
for another one afterwards.

Titles, names and the text stay out of the log: it gets ids and counts.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import math
import threading
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .claude import ClaudeClient, Unusable, message_json
from .fileio import locked, write_json
from . import fill, keycheck
from .config import Profile, Settings
from .fill import KINDS, Catalog, Filler, RunChoice, build_request, content_page
from .metadata import document_text
from .paperless import PaperlessError, PaperlessForbidden, PaperlessUnavailable, client_for
from .provider import Providers, pick

log = logging.getLogger(__name__)

CHUNK = 500
PROGRESS_TAG = "scanbutler-backfill"
# Documents a preview shows when the selection sets no smaller limit.
SAMPLE = 10
# A German or English text has roughly this many characters per token.
CHARS_PER_TOKEN = 3.5
OUTPUT_TOKENS = 150
# Dollars per million tokens at full price, for the estimate only; a batch
# costs half. Other models get a token count without a price.
PRICES = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-opus-5-5": (4.0, 20.0),
}


@dataclass(frozen=True)
class Selection:
    """Which documents a run looks at; every part given has to match."""

    ids: tuple[tuple[int, int], ...] = ()
    tag: str = ""
    created_from: str = ""
    created_to: str = ""
    added_from: str = ""
    added_to: str = ""
    limit: int = 0

    def matches(self, document: dict) -> bool:
        doc_id = document.get("id")
        if self.ids and not any(low <= doc_id <= high for low, high in self.ids):
            return False
        created = str(document.get("created") or "")[:10]
        added = str(document.get("added") or "")[:10]
        return _within(created, self.created_from, self.created_to) and _within(added, self.added_from, self.added_to)

    @property
    def empty(self) -> bool:
        return not (self.ids or self.tag or self.created_from or self.created_to or self.added_from or self.added_to)


def _within(value: str, low: str, high: str) -> bool:
    return (not low or (value and value >= low)) and (not high or (value and value <= high))


def choices(
    settings: Settings,
    *,
    id_ranges: str = "",
    tag: str = "",
    created_from: str = "",
    created_to: str = "",
    added_from: str = "",
    added_to: str = "",
    all_documents: bool = False,
    limit: int | None = None,
    fields: list[str] | None = None,
    only_empty: bool = False,
    overwrite: bool = False,
    progress_tag: str = PROGRESS_TAG,
    apply: bool = False,
    need_documents: bool = False,
) -> tuple[Selection, RunChoice]:
    """The documents and changes asked for, by `fill` or the web page; ValueError names what's wrong."""
    # As YYYY-MM-DD, the form they are compared in; ValueError names a bad date.
    days = {
        name: date.fromisoformat(value.strip()).isoformat() if value and value.strip() else ""
        for name, value in (("created_from", created_from), ("created_to", created_to), ("added_from", added_from), ("added_to", added_to))
    }
    if limit is not None and limit < 1:
        raise ValueError("the limit takes a number from 1")
    selection = Selection(ids=parse_ids(id_ranges) if id_ranges.strip() else (), tag=tag.strip(), limit=limit or 0, **days)
    chosen = None
    if fields is not None:
        chosen = frozenset(name.strip() for name in fields if name.strip())
        if not chosen or not chosen <= set(settings.paperless_fill.fields):
            raise ValueError(f"the fields are those of PAPERLESS_FILL: {', '.join(settings.paperless_fill.fields)}")
    if only_empty and overwrite:
        raise ValueError("only empty fields or overwrite, not both")
    if apply and not (only_empty or overwrite):
        raise ValueError("say whether to fill only empty fields or to overwrite")
    if (apply or need_documents) and selection.empty and not all_documents:
        raise ValueError("say which documents: ids, a tag, a date range or all")
    if not progress_tag.strip():
        raise ValueError("the progress tag can't be empty")
    return selection, RunChoice(fields=chosen, only_empty=only_empty, progress_tag=progress_tag.strip())


def sample(filler: Filler, catalog: Catalog, selection: Selection, choice: RunChoice) -> list[int]:
    """The ids a preview shows: the first documents of the selection, SAMPLE unless its limit is smaller."""
    picked = dataclasses.replace(selection, limit=selection.limit or SAMPLE)
    return [doc["id"] for doc in select(filler, catalog, picked, choice)]


def fill_profiles(settings: Settings) -> list[Profile]:
    """The inputs whose documents go to Paperless, which `fill` can work on."""
    return [profile for profile in settings.profiles if profile.upload]


@contextmanager
def opened(settings: Settings, profile: Profile, shared: bool = False) -> Iterator[tuple[Filler, Providers]]:
    """The filler of `profile` and the provider clients, closed afterwards.

    `shared`: inside the running service, whose fill clients stay open.
    """
    paperless = client_for(profile.paperless)
    clients = keycheck.clients(settings)
    try:
        yield Filler(settings, profile, paperless), clients
    finally:
        clients.close()
        paperless.close()
        if not shared:
            fill.close_clients()


def parse_ids(text: str) -> tuple[tuple[int, int], ...]:
    """'1-500,612' as ranges; ValueError for anything else."""
    ranges = []
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        # An en dash, as typed by some keyboards and word processors, is a hyphen too.
        low, dash, high = part.replace("–", "-").partition("-")
        if not low.strip().isdecimal() or (dash and not high.strip().isdecimal()):
            raise ValueError(f"not an id range: {part}")
        first, last = int(low), int(high or low)
        # Paperless counts from 1; "0-200" still means the first 200.
        first = max(first, 1)
        if last < first:
            raise ValueError(f"not an id range: {part}")
        ranges.append((first, last))
    if not ranges:
        raise ValueError("no ids given")
    return tuple(ranges)


def tag_id(catalog: Catalog, name: str) -> int | None:
    """The id of the tag of exactly that name (case aside); a near spelling doesn't count here."""
    found = catalog.named("tags", name)
    return found["id"] if found else None


def select(filler: Filler, catalog: Catalog, selection: Selection, choice: RunChoice) -> list[dict]:
    """The documents of the selection this run hasn't done yet, oldest id first.

    Documents with the progress tag are done; those with the unfilled tag
    were tried before and are left out too, unless the selection asks for
    that tag itself.
    """
    params: dict[str, Any] = {"ordering": "id"}
    if selection.tag:
        wanted = tag_id(catalog, selection.tag)
        if wanted is None:
            raise ValueError(f"there is no tag named {selection.tag!r}")
        params["tags__id__all"] = wanted
    skip = {
        tid
        for name in (choice.progress_tag, filler.fill.unfilled_tag)
        if name and name.casefold() != selection.tag.strip().casefold() and (tid := tag_id(catalog, name)) is not None
    }
    if skip:
        # Paperless leaves them out already; checked here as well.
        params["tags__id__none"] = ",".join(str(t) for t in sorted(skip))
    params.update(_date_filters(selection))
    documents: list[dict] = []
    for doc in _listed(filler.client, params, selection):
        # The server filters narrow the listing; this check decides.
        if selection.matches(doc) and not skip.intersection(doc.get("tags") or []):
            documents.append(doc)
            if selection.limit and len(documents) >= selection.limit:
                break  # no further pages fetched
    return documents


# Up to this many ids in all go to Paperless as id__in lists (100 per request);
# Paperless has no id range filter, so a wider range pages through from the start.
ID_LIST_MAX = 5000


def _date_filters(selection: Selection) -> dict[str, str]:
    """Paperless filters for the date bounds, never narrower than Selection.matches.

    `created` is a date in Paperless 2.16 and later, a time before: created__gte
    and created__lt the day after match both alike. `added` is a time, compared
    by its day in Paperless's time zone, as the API prints it.
    """
    params = {}
    if selection.created_from:
        params["created__gte"] = selection.created_from
    if selection.created_to and selection.created_to < date.max.isoformat():
        params["created__lt"] = (date.fromisoformat(selection.created_to) + timedelta(days=1)).isoformat()
    if selection.added_from:
        params["added__date__gte"] = selection.added_from
    if selection.added_to:
        params["added__date__lte"] = selection.added_to
    return params


def _listed(client, params: dict[str, Any], selection: Selection) -> Iterator[dict]:
    """The documents Paperless lists for `params` and the id ranges, oldest id first, a page at a time."""
    if selection.ids and sum(high - low + 1 for low, high in selection.ids) <= ID_LIST_MAX:
        ids = sorted({i for low, high in selection.ids for i in range(low, high + 1)})
        for start in range(0, len(ids), 100):
            yield from client.documents_iter({**params, "id__in": ",".join(map(str, ids[start : start + 100]))})
        return
    last = max((high for _, high in selection.ids), default=None)
    for doc in client.documents_iter(params):
        if last is not None and doc["id"] > last:
            return  # ordered by id: none of the rest is in a range
        yield doc



def estimate(filler: Filler, catalog: Catalog, documents: list[dict], model: str) -> dict[str, Any]:
    """Rough tokens and cost of filling `documents` as batches, before anything is sent."""
    system, _ = build_request(filler.fill, catalog)
    system_tokens = math.ceil(len(system) / CHARS_PER_TOKEN)
    text_tokens = sum(math.ceil(len(document_text([content_page(d)], filler.settings.metadata_max_chars)) / CHARS_PER_TOKEN) for d in documents)
    chunks = math.ceil(len(documents) / CHUNK)
    out: dict[str, Any] = {
        "documents": len(documents),
        "batches": chunks,
        "input_tokens": text_tokens,
        # Written once per batch (an hour's cache), read by the others.
        "cache_write_tokens": system_tokens * chunks,
        "cache_read_tokens": system_tokens * max(len(documents) - chunks, 0),
        "output_tokens": OUTPUT_TOKENS * len(documents),
        "model": model,
    }
    if model in PRICES:
        price_in, price_out = PRICES[model]
        full = (
            out["input_tokens"] * price_in
            + out["cache_write_tokens"] * price_in * 2
            + out["cache_read_tokens"] * price_in * 0.1
            + out["output_tokens"] * price_out
        ) / 1_000_000
        # Batch: half price. Four places, so a handful of documents isn't 0.0.
        out["cost_usd"] = round(full / 2, 4)
    return out


@contextmanager
def _locked(path: Path) -> Iterator[None]:
    try:
        with locked(path.with_suffix(".lock"), wait=False):
            yield
    except BlockingIOError:
        raise RuntimeError("another fill run of this input is going on") from None


def lock_held(path: Path) -> bool:
    """Whether a run of the input with this state file is going on, in this process or another."""
    try:
        with _locked(path):
            return False
    except RuntimeError:
        return True
    except OSError:
        return False  # no lock file can be made, so no run holds one


def _is_batch(state: dict) -> bool:
    return isinstance(state.get("batch"), str) and isinstance(state.get("documents"), list)


def _read_state(path: Path) -> dict | None:
    """The state file `path` as written: a batch, or the marker of one being sent (see Run._submit)."""
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(state, dict) and (_is_batch(state) or "submitting" in state):
            return state
        raise ValueError("not a fill batch state")
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        # Its documents were never written: the next selection takes them again.
        log.warning("fill batch state unreadable, ignored", extra={"error": str(exc)[:200]})
        return None


def pending(path: Path) -> dict | None:
    """The batch a stopped run left in the state file `path`, if any."""
    state = _read_state(path)
    # Else a batch being sent, or one whose id was lost (Run.pending).
    return state if state is not None and _is_batch(state) else None


def claude_chat(clients: Providers, profile: Profile) -> ClaudeClient:
    """The input's chat client, which has to be Claude: runs go to Claude as batches."""
    chat = pick(clients, profile.chat)
    if not isinstance(chat, ClaudeClient):
        raise RuntimeError("runs go to Claude as batches, and this input's chat provider is not Claude")
    return chat


def state_path(work_dir: Path, profile: str) -> Path:
    """Where a stopped run of this input keeps its batch."""
    return work_dir / f"fill-apply-{profile}.json"


def delete_path(state_path: Path) -> Path:
    """Where the ids of an input's batches that still have to be deleted at Anthropic are kept."""
    return state_path.with_name(f"{state_path.stem}-delete.json")


# Anthropic drops a batch 29 days after it was made; one not deleted by then is gone anyway.
DELETE_DAYS = 30


class Run:
    """One `fill --apply`: chunks of documents as Claude batches, resumable."""

    def __init__(self, filler: Filler, claude: ClaudeClient, choice: RunChoice, state_path: Path) -> None:
        self.filler = filler
        self.claude = claude
        self.choice = choice
        self.state_path = state_path
        self.counts: Counter[str] = Counter()
        # For the web page: how far the run is.
        self.documents = 0
        self.chunks = 0
        self.chunk = 0
        self.batch = ""
        self._stop = threading.Event()
        # The page reads the counts while the run adds to them.
        self._counting = threading.Lock()

    def count(self, what: str) -> None:
        with self._counting:
            self.counts[what] += 1

    def counted(self) -> dict[str, int]:
        with self._counting:
            return dict(self.counts)

    def locked(self):
        """One run per input at a time, from the command line and the web page alike."""
        return _locked(self.state_path)

    def stop(self) -> None:
        """Cancel the batch in progress and start no other; what it answered is still written."""
        self._stop.set()
        if self.batch:
            try:
                self.claude.cancel_batch(self.batch)
            except Exception as exc:  # noqa: BLE001 - it may have ended already
                log.warning("fill batch not cancelled", extra={"job": self.batch, "error": str(exc)[:200]})

    # --- State -----------------------------------------------------------------

    def pending(self) -> dict | None:
        """The batch a stopped run left, if any. Only under the lock: it
        forgets a batch whose id was never kept, which a run going on keeps
        so while it sends one."""
        state = _read_state(self.state_path)
        if state is None or _is_batch(state):
            return state
        if state.get("batch") is None:
            # Sent, perhaps, but its id is unknown: it can't be fetched,
            # cancelled or deleted from here.
            log.warning(
                "fill batch may have been sent without its id being kept; its documents are sent again",
                extra={"documents": len(state.get("documents") or []), "since": state["submitting"]},
            )
            self.state_path.unlink(missing_ok=True)
        return None

    def _save(self, state: dict) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        write_json(self.state_path, state)

    def abandon(self) -> bool:
        """Cancel the batch a stopped run left and forget it; True if there was one."""
        with self.locked():
            return self._abandon()

    def _abandon(self) -> bool:
        state = self.pending()
        if state is None:
            self._retry_deletes()
            return False
        try:
            self.claude.cancel_batch(state["batch"])
        except Exception as exc:  # noqa: BLE001 - it may have ended already; forget it either way
            log.warning("fill batch not cancelled", extra={"job": state["batch"], "error": str(exc)[:200]})
        # Its requests hold the documents' text; deleting fails while it is still
        # cancelling, so it is kept and tried again later.
        self._delete(state["batch"])
        self.state_path.unlink(missing_ok=True)
        log.info("fill batch abandoned", extra={"job": state["batch"], "documents": len(state["documents"])})
        return True

    # --- Deleting at Anthropic ---------------------------------------------------

    def _deleted(self, batch_id: str) -> bool:
        """Delete the batch at Anthropic; True once it is gone there.

        delete_batch() handles what the API answers (ApiUnavailable included);
        this catches what it lets through, such as a rate file that can't be
        written or a malformed response: tried again later either way.
        """
        try:
            return self.claude.delete_batch(batch_id)
        except Exception as exc:  # noqa: BLE001 - tried again later
            log.warning("could not delete batch at Anthropic", extra={"job": batch_id, "error": str(exc)[:200]})
            return False

    def _delete(self, batch_id: str) -> None:
        """Delete the batch; one that can't be deleted yet is kept to try again."""
        if self._deleted(batch_id):
            return
        path = delete_path(self.state_path)
        waiting = _read_deletes(path)
        waiting.setdefault(batch_id, _now())
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        write_json(path, waiting)

    def _retry_deletes(self) -> None:
        """Try again to delete the batches kept by _delete."""
        path = delete_path(self.state_path)
        waiting = _read_deletes(path)
        if not waiting:
            return
        left = {}
        for batch_id, since in waiting.items():
            if self._deleted(batch_id):
                log.info("fill batch deleted at Anthropic", extra={"job": batch_id})
            elif _days_since(since) < DELETE_DAYS:
                left[batch_id] = since
        if left:
            write_json(path, left)
        else:
            path.unlink(missing_ok=True)

    # --- Running ---------------------------------------------------------------

    def run(self, documents: list[dict], poll_seconds: float, max_wait_seconds: float) -> Counter[str]:
        """Finish a stopped run's batch, then fill `documents` (from `select`) chunk by chunk."""
        with self.locked():
            state = self.pending()
            self._retry_deletes()
            documents = [doc for doc in documents if state is None or doc["id"] not in state["documents"]]
            self.chunks = math.ceil(len(documents) / CHUNK) + (state is not None)
            self.documents = len(documents) + (len(state["documents"]) if state else 0)
            if state is not None:
                log.info("fill batch resumed", extra={"job": state["batch"], "documents": len(state["documents"])})
                self.chunk = 1
                self._finish(state, poll_seconds, max_wait_seconds)
            for start in range(0, len(documents), CHUNK):
                if self._stop.is_set():
                    break
                self.chunk += 1
                state = self._submit(documents[start : start + CHUNK], self.filler.catalog())
                if state is not None:
                    self._finish(state, poll_seconds, max_wait_seconds)
            return self.counts

    def _submit(self, documents: list[dict], catalog: Catalog) -> dict | None:
        lines = []
        for document in documents:
            request, reason = self.filler.prepare([content_page(document)], catalog)
            if request is None:
                self._write(document["id"], None, reason, self.choice)
                continue
            system, text, schema = request
            lines.append((f"doc-{document['id']}", self.claude.chat_params(system, text, schema)))
        if not lines:
            return None
        state: dict[str, Any] = {
            "batch": None,
            "documents": [int(cid.removeprefix("doc-")) for cid, _ in lines],
            "fields": sorted(self.choice.fields) if self.choice.fields is not None else None,
            "only_empty": self.choice.only_empty,
            "progress_tag": self.choice.progress_tag,
        }
        # Kept before sending: a run that ends between sending and keeping
        # the id leaves this behind, and the next run says so. A full disk
        # fails here, before anything is paid for.
        self._save({**state, "submitting": _now()})
        try:
            job = self.claude.submit_batch("/v1/messages", self.claude.llm_model, lines)
        except Exception as exc:
            if getattr(exc, "maybe_processed", True) is False:
                # Never sent, or turned away by Anthropic: no batch was made.
                self.state_path.unlink(missing_ok=True)
            raise
        state["batch"] = job["job"]
        try:
            self._save(state)
        except BaseException:
            # An id that isn't kept would be a paid batch nobody fetches.
            self._drop(state["batch"])
            raise
        self.batch = state["batch"]
        if self._stop.is_set():
            # Stopped while it was being sent.
            self.stop()
        return state

    def _drop(self, batch_id: str) -> None:
        """Cancel and delete a batch whose id couldn't be kept; its documents go again next run."""
        log.warning("fill batch id not kept, cancelling it", extra={"job": batch_id})
        # Best effort each: the error that got here is the one to raise.
        try:
            self.claude.cancel_batch(batch_id)
        except Exception as exc:  # noqa: BLE001
            log.warning("fill batch not cancelled", extra={"job": batch_id, "error": str(exc)[:200]})
        try:
            self._delete(batch_id)
        except Exception as exc:  # noqa: BLE001 - a full disk can't keep it either; the log has the id
            log.warning("fill batch not kept for deleting", extra={"job": batch_id, "error": str(exc)[:200]})
        try:
            self.state_path.unlink(missing_ok=True)
        except OSError:
            pass

    def _finish(self, state: dict, poll_seconds: float, max_wait_seconds: float) -> None:
        # Written with the choice the batch was sent with, whatever this run was started with.
        fields = state.get("fields")
        choice = RunChoice(
            fields=frozenset(fields) if fields is not None else None,
            only_empty=bool(state.get("only_empty")),
            progress_tag=state["progress_tag"],
        )
        self.batch = state["batch"]
        if self._stop.is_set():
            self.stop()
        job = self.claude.wait_batch(state["batch"], poll_seconds, max_wait_seconds)
        results = self.claude.batch_results(job, self.claude.llm_model, count=not state.get("counted"))
        for position, document_id in enumerate(state["documents"]):
            message = results.get(f"doc-{document_id}")
            if message is None:
                # Errored, expired or cancelled: untouched, so a later run tries again.
                self.count("not answered")
                continue
            try:
                proposal, reason = self.filler.interpret(message_json(message, "chat (paperless_fill)"))
            except Unusable as exc:
                proposal, reason = None, str(exc)[:200]
            try:
                self._write(document_id, proposal, reason, choice)
            except PaperlessUnavailable as exc:
                # The answers are paid for and stay at Anthropic: the next run writes the rest.
                left = state["documents"][position:]
                self._save({**state, "documents": left, "counted": True})
                raise PaperlessUnavailable(
                    f"Paperless can't be reached ({exc}); the batch is kept, and the next run writes its {len(left)} documents left"
                ) from exc
        self._delete(state["batch"])
        self.state_path.unlink(missing_ok=True)
        self.batch = ""
        log.info("fill batch done", extra={"job": state["batch"], **self.counts})

    def _write(self, document_id: int, proposal, reason: str, choice: RunChoice) -> None:
        """Write one answer; PaperlessUnavailable when Paperless is down, and not only failing on this document."""
        if proposal is None:
            log.info("paperless fields left unfilled", extra={"document": document_id, "reason": reason})
        for last_try in (False, True):
            try:
                self.filler.write(document_id, proposal, choice=choice)
                break
            except (PaperlessError, PaperlessUnavailable) as exc:
                if isinstance(exc, PaperlessUnavailable) and not isinstance(exc, PaperlessForbidden):
                    if not self.filler.client.reachable():
                        raise
                    if not last_try:
                        continue  # it may have been a moment's outage
                # Untouched and without a tag: a later run tries it again.
                log.warning("paperless fields not filled", extra={"document": document_id, "error": str(exc)[:300]})
                self.count("not written")
                return
        self.count("filled" if proposal is not None else "unfilled")


def retag(filler: Filler, catalog: Catalog, old: str, new: str) -> int:
    """Replace the tag `old` with `new` on every document that has it; the number of documents."""
    if old.strip().casefold() == new.strip().casefold():
        raise ValueError("the two tags are the same")
    old_id = tag_id(catalog, old)
    if old_id is None:
        raise ValueError(f"there is no tag named {old!r}")
    new_id = tag_id(catalog, new)
    if new_id is None:
        # Created as named: a tag of a similar name is not the one asked for.
        new_id = filler.client.create(KINDS["tags"], new.strip())["id"]
    ids = [doc["id"] for doc in filler.client.documents({"tags__id__all": old_id, "truncate_content": "true"})]
    for start in range(0, len(ids), CHUNK):
        filler.client.modify_tags(ids[start : start + CHUNK], add=[new_id], remove=[old_id])
    log.info("paperless tag replaced", extra={"documents": len(ids)})
    return len(ids)


class Jobs:
    """The fill run the web page started: one at a time, in a thread of the service.

    A restart ends the thread; the batch it sent stays in the state file and
    the page offers to finish it, as `fill --apply` would.
    """

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._run: Run | None = None
        self._stopping = threading.Event()
        self._current: dict[str, Any] = {}
        self.last: dict[str, Any] | None = None

    def busy(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def status(self) -> dict[str, Any]:
        running = None
        if self.busy():
            run = self._run
            running = {
                **self._current,
                "stopping": self._stopping.is_set(),
                "documents": run.documents if run else None,
                "chunks": run.chunks if run else None,
                "chunk": run.chunk if run else 0,
                "batch": bool(run and run.batch),
                "counts": run.counted() if run else {},
            }
        return {"running": running, "last": self.last}

    def start(self, profile: Profile, selection: Selection | None, choice: RunChoice) -> None:
        """Fill the selection's documents in the background; None: only finish the stopped batch."""
        with self._lock:
            if self.busy():
                raise RuntimeError("a fill run is going on")
            self._run = None
            self._stopping.clear()
            self._current = {"profile": profile.name, "started": _now(), "resume": selection is None}
            self._thread = threading.Thread(target=self._work, args=(profile, selection, choice), name="fill-run", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stopping.set()
        if self._run is not None:
            self._run.stop()

    def _work(self, profile: Profile, selection: Selection | None, choice: RunChoice) -> None:
        last: dict[str, Any] = {"profile": profile.name, "started": self._current["started"]}
        try:
            with opened(self.settings, profile, shared=True) as (filler, clients):
                run = Run(filler, claude_chat(clients, profile), choice, state_path(self.settings.work_dir, profile.name))
                self._run = run
                if self._stopping.is_set():
                    run.stop()
                documents = [] if selection is None else select(filler, filler.catalog(), selection, choice)
                log.info("fill run started", extra={"profile": profile.name, "documents": len(documents)})
                counts = run.run(documents, self.settings.batch_poll_seconds, self.settings.batch_max_wait_hours * 3600)
                last.update(counts=dict(counts), stopped=self._stopping.is_set())
        except Exception as exc:  # noqa: BLE001 - shown on the page and logged; the service goes on
            log.warning("fill run failed", extra={"profile": profile.name, "error": str(exc)[:300]})
            last["error"] = str(exc)[:300]
            if self._run is not None:
                last["counts"] = self._run.counted()
        last["finished"] = _now()
        self.last = last
        self._run = None  # its filler and lists aren't needed any more


def _read_deletes(path: Path) -> dict[str, str]:
    """Batch id -> when it was first kept, from delete_path; empty if none or unreadable."""
    try:
        waiting = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        log.warning("fill batches to delete unreadable, ignored", extra={"error": str(exc)[:200]})
        return {}
    return {str(k): str(v) for k, v in waiting.items()} if isinstance(waiting, dict) else {}


def _days_since(stamp: str) -> float:
    try:
        then = datetime.fromisoformat(stamp)
    except ValueError:
        return 0.0  # kept, as if new
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - then).total_seconds() / 86400


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
