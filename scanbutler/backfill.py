"""Filling in documents that are already in Paperless (`scanbutler fill --apply`).

The documents go to Claude as message batches, half the price of direct
requests, in chunks of CHUNK. A document done gets the run's progress tag,
so a later run skips it; one Claude can't fill gets the unfilled tag. The
batch of the chunk in progress is kept in a state file: a run that stops
picks it up again instead of paying twice. `retag` swaps the progress tag
for another one afterwards.

Titles, names and the text stay out of the log: it gets ids and counts.
"""

from __future__ import annotations

import json
import logging
import math
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .claude import ClaudeClient, Unusable, message_json
from .fileio import write_json
from .fill import KINDS, Catalog, Filler, RunChoice, build_request, content_page
from .metadata import document_text
from .paperless import PaperlessError, PaperlessUnavailable

log = logging.getLogger(__name__)

CHUNK = 500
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


def parse_ids(text: str) -> tuple[tuple[int, int], ...]:
    """'1-500,612' as ranges; ValueError for anything else."""
    ranges = []
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        low, _, high = part.partition("-")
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
    wanted = name.strip().casefold()
    return next((o["id"] for o in catalog.objects.get("tags", []) if str(o.get("name", "")).casefold() == wanted), None)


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
    documents = [
        doc
        for doc in filler.client.documents(params)
        if selection.matches(doc) and not skip.intersection(doc.get("tags") or [])
    ]
    return documents[: selection.limit] if selection.limit else documents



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


def state_path(work_dir: Path, profile: str) -> Path:
    """Where a stopped run of this input keeps its batch."""
    return work_dir / f"fill-apply-{profile}.json"


class Run:
    """One `fill --apply`: chunks of documents as Claude batches, resumable."""

    def __init__(self, filler: Filler, claude: ClaudeClient, choice: RunChoice, state_path: Path) -> None:
        self.filler = filler
        self.claude = claude
        self.choice = choice
        self.state_path = state_path
        self.counts: Counter[str] = Counter()

    # --- State -----------------------------------------------------------------

    def pending(self) -> dict | None:
        """The batch a stopped run left, if any."""
        try:
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            # Its documents were never written: the next selection takes them again.
            log.warning("fill batch state unreadable, ignored", extra={"error": str(exc)[:200]})
            return None

    def _save(self, state: dict) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        write_json(self.state_path, state)

    def abandon(self) -> bool:
        """Cancel the batch a stopped run left and forget it; True if there was one."""
        state = self.pending()
        if state is None:
            return False
        try:
            self.claude.cancel_batch(state["batch"])
        except Exception as exc:  # noqa: BLE001 - it may have ended already; forget it either way
            log.warning("fill batch not cancelled", extra={"job": state["batch"], "error": str(exc)[:200]})
        # Its requests hold the documents' text; deleting fails while it is still cancelling.
        self.claude.delete_files([state["batch"]])
        self.state_path.unlink(missing_ok=True)
        log.info("fill batch abandoned", extra={"job": state["batch"], "documents": len(state["documents"])})
        return True

    # --- Running ---------------------------------------------------------------

    def run(self, documents: list[dict], poll_seconds: float, max_wait_seconds: float) -> Counter[str]:
        """Finish a stopped run's batch, then fill `documents` (from `select`) chunk by chunk."""
        done: set[int] = set()
        state = self.pending()
        if state is not None:
            log.info("fill batch resumed", extra={"job": state["batch"], "documents": len(state["documents"])})
            self._finish(state, poll_seconds, max_wait_seconds)
            done.update(state["documents"])
        documents = [doc for doc in documents if doc["id"] not in done]
        for start in range(0, len(documents), CHUNK):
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
        job = self.claude.submit_batch("/v1/messages", self.claude.llm_model, lines)
        state = {
            "batch": job["job"],
            "documents": [int(cid.removeprefix("doc-")) for cid, _ in lines],
            "fields": sorted(self.choice.fields) if self.choice.fields is not None else None,
            "only_empty": self.choice.only_empty,
            "progress_tag": self.choice.progress_tag,
        }
        self._save(state)
        return state

    def _finish(self, state: dict, poll_seconds: float, max_wait_seconds: float) -> None:
        # Written with the choice the batch was sent with, whatever this run was started with.
        fields = state.get("fields")
        choice = RunChoice(
            fields=frozenset(fields) if fields is not None else None,
            only_empty=bool(state.get("only_empty")),
            progress_tag=state["progress_tag"],
        )
        job = self.claude.wait_batch(state["batch"], poll_seconds, max_wait_seconds)
        results = self.claude.batch_results(job, self.claude.llm_model)
        for document_id in state["documents"]:
            message = results.get(f"doc-{document_id}")
            if message is None:
                # Errored, expired or cancelled: untouched, so a later run tries again.
                self.counts["not answered"] += 1
                continue
            try:
                proposal, reason = self.filler.interpret(message_json(message, "chat (paperless_fill)"))
            except Unusable as exc:
                proposal, reason = None, str(exc)[:200]
            self._write(document_id, proposal, reason, choice)
        self.claude.delete_files([state["batch"]])
        self.state_path.unlink(missing_ok=True)
        log.info("fill batch done", extra={"job": state["batch"], **self.counts})

    def _write(self, document_id: int, proposal, reason: str, choice: RunChoice) -> None:
        if proposal is None:
            log.info("paperless fields left unfilled", extra={"document": document_id, "reason": reason})
        try:
            self.filler.write(document_id, proposal, choice=choice)
        except (PaperlessError, PaperlessUnavailable) as exc:
            # Untouched and without a tag: a later run tries it again.
            log.warning("paperless fields not filled", extra={"document": document_id, "error": str(exc)[:300]})
            self.counts["not written"] += 1
            return
        self.counts["filled" if proposal is not None else "unfilled"] += 1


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
