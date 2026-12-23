"""One scanned stack in, a folder of named, searchable documents out.

Every expensive step leaves its result in the stack's work directory (OCR
answers, the searchable PDF, the plan), so a crashed or repeated run picks up
where it stopped instead of paying again.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path, PurePosixPath

from . import boundaries, einvoice, embedded, fileio, fill, metadata, pdfops, priority, retention
from .config import Profile, Settings
from .fileio import write_json
from .naming import MAX_NAME_BYTES, build_stem, sanitize, shorten, unique_path
from .llm_cache import CachedChat
from .ocr import BatchOptions, Page, run_ocr
from .pdfops import Ink
from .paperless import (
    DuplicateFile,
    PaperlessError,
    PaperlessUnavailable,
    TaskUnknown,
    duplicate_of,
    task_document_id,
    task_message,
    task_status,
)
from .plan import Plan, PlannedDocument, format_pages, parse_pages
from .provider import pick

log = logging.getLogger(__name__)

SEARCHABLE = "searchable.pdf"
PLAN = "plan.json"
REVIEW = "review.md"
INK = "ink.json"
DECISIONS = "decisions.json"
LLM_CACHE = "llm"
_IMAGE_REF = re.compile(r"!\[[^\]]*\]\([^)]*\)")
TRIMMED = "upload.pdf"
UPLOAD = "paperless_task.json"
# sha256 of every original handed to Paperless -> document id and date.
LEDGER = "uploaded.json"
# Stacks get their text layer in pieces of this many pages, so a scan waits
# for one piece at most before its own OCR starts.
CHUNK_PAGES = 20
_OUTPUT_LOCK = threading.Lock()
_LEDGER_LOCK = threading.Lock()
_UPLOADING: set[str] = set()


@dataclass
class Segment:
    pages: list[Page]
    start: boundaries.Decision
    weakest_join: boundaries.Decision | None


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def work_dir_for(settings: Settings, profile: Profile, folder: PurePosixPath, src: Path, digest: str) -> Path:
    # The hash suffix keeps two different scans with the same file name apart.
    suffix = f"-{digest[:8]}"
    return settings.work_dir / profile.name / folder / f"{shorten(src.stem, MAX_NAME_BYTES - len(suffix))}{suffix}"


def group_segments(pages: list[Page], decisions: list[boundaries.Decision]) -> list[Segment]:
    segments: list[Segment] = []
    for page, decision in zip(pages, decisions):
        if decision.starts_new or not segments:
            segments.append(Segment([page], decision, None))
            continue
        segment = segments[-1]
        segment.pages.append(page)
        if segment.weakest_join is None or decision.confidence < segment.weakest_join.confidence:
            segment.weakest_join = decision
    return segments


NEARLY_EMPTY_CHARS = 60


def _review_reason(segment: Segment, threshold: float, is_blank=lambda page: False) -> str:
    reasons = []
    # Blank pages kept in the document (DROP_BLANK_PAGES=false) are no
    # content: a leading one must not hide a "page 2 of 3" or an empty page.
    content = [p for p in segment.pages if not is_blank(p)] or segment.pages
    first = content[0]
    marker = boundaries.page_marker(first)
    if marker and marker[0] > 1:
        reasons.append(f"starts with page {marker[0]} of {marker[1]}; earlier pages missing or misplaced")
    if len(content) == 1 and first.text_chars() < NEARLY_EMPTY_CHARS:
        reasons.append(f"single, nearly empty page {first.number}")
    if segment.start.confidence < threshold:
        reasons.append(
            f"uncertain split before page {segment.start.page_index + 1} "
            f"({segment.start.confidence:.2f}: {segment.start.reason})"
        )
    join = segment.weakest_join
    if join is not None and join.confidence < threshold:
        reasons.append(f"uncertain continuation at page {join.page_index + 1} ({join.confidence:.2f}: {join.reason})")
    return "; ".join(reasons)


def build_plan(
    pages: list[Page],
    settings: Settings,
    backend,
    source: str,
    digest: str,
    folder: PurePosixPath,
    decisions_path: Path | None = None,
    split: bool = True,
    invoice: einvoice.Invoice | None = None,
) -> Plan:
    def is_blank(page: Page) -> bool:
        return page.is_blank(settings.blank_max_chars, settings.blank_max_ink)

    blank = [p for p in pages if is_blank(p)]
    content = [p for p in pages if not is_blank(p)]
    if not content:
        raise RuntimeError("every page of the stack is blank")
    log.info("blank pages detected", extra={"blank": len(blank), "content": len(content)})

    if split:
        decisions = boundaries.detect_boundaries(
            content, backend, settings.boundary_window, settings.boundary_step, settings.llm_concurrency
        )
    else:
        # A scanner file is one document by definition; no model is asked.
        decisions = [
            boundaries.Decision(p.index, i == 0, 1.0, "single document per file") for i, p in enumerate(content)
        ]
    if decisions_path is not None:
        # Per-page verdicts with reasons: the first thing to read when a split is wrong.
        write_json(
            decisions_path,
            [
                {"page": d.page_index + 1, "starts_new": d.starts_new, "confidence": d.confidence, "reason": d.reason}
                for d in decisions
            ],
            ensure_ascii=False,
            indent=1,
        )
    segments = group_segments(content, decisions)

    if not settings.drop_blank_pages:
        # Keep each blank page with the document it was scanned after.
        for page in blank:
            owner = next((s for s in reversed(segments) if s.pages[0].index < page.index), segments[0])
            owner.pages.append(page)
            owner.pages.sort(key=lambda p: p.index)

    log.info("naming documents", extra={"documents": len(segments)})
    if invoice is not None and len(segments) == 1:
        # The sender's own data is exact and free; no model is asked.
        described = [_invoice_metadata(invoice, content, settings)]
    else:
        with ThreadPoolExecutor(max_workers=settings.llm_concurrency) as pool:
            described = list(
                pool.map(
                    priority.keep(lambda s: metadata.describe(
                        [p for p in s.pages if not is_blank(p)] or s.pages,
                        backend,
                        settings.title_language,
                        settings.metadata_max_chars,
                    )),
                    segments,
                )
            )

    documents = []
    for segment, meta in zip(segments, described):
        reason = _review_reason(segment, settings.review_confidence, is_blank)
        if not meta.title:
            reason = "; ".join(filter(None, [reason, "no title found"]))
        confidence = min(
            segment.start.confidence,
            segment.weakest_join.confidence if segment.weakest_join else 1.0,
        )
        documents.append(
            PlannedDocument(
                pages=format_pages([p.index for p in segment.pages]),
                title=meta.title,
                date=meta.date,
                issuer=meta.issuer,
                summary=meta.summary,
                confidence=round(confidence, 2),
                needs_review=bool(reason),
                review_reason=reason,
            )
        )

    return Plan(
        source=source,
        source_sha256=digest,
        page_count=len(pages),
        folder=str(folder),
        documents=documents,
        dropped_pages=format_pages([p.index for p in blank]) if settings.drop_blank_pages else "",
    )


def _invoice_metadata(invoice: einvoice.Invoice, pages: list[Page], settings: Settings) -> metadata.Metadata:
    title = einvoice.title(invoice, settings.title_language, metadata.document_text(pages, settings.metadata_max_chars))
    # A long seller is shortened in the title.
    summary = title if invoice.seller in title else f"{title}, {invoice.seller}"
    return metadata.Metadata(title=title, date=invoice.date, issuer=invoice.seller, summary=summary)


def keep_name_plan(
    pages: list[Page], settings: Settings, source: str, digest: str, folder: PurePosixPath, stem: str
) -> Plan:
    """One document under the input's own name; no model is asked.

    Blank pages are dropped as with naming on (DROP_BLANK_PAGES), detected
    by their ink, since the Tesseract text says nothing about photos.
    """
    blank = [p for p in pages if p.is_blank(settings.blank_max_chars, settings.blank_max_ink)]
    blank_indices = {p.index for p in blank}
    keep = [p for p in pages if p.index not in blank_indices] if settings.drop_blank_pages else pages
    if not keep:
        raise RuntimeError("every page of the scan is blank")
    log.info("blank pages detected", extra={"blank": len(blank), "content": len(pages) - len(blank)})
    return Plan(
        source=source,
        source_sha256=digest,
        page_count=len(pages),
        folder=str(folder),
        documents=[PlannedDocument(pages=format_pages([p.index for p in keep]), title=stem, date=None)],
        dropped_pages=format_pages([p.index for p in blank]) if settings.drop_blank_pages else "",
        keep_name=True,
    )


def _retitle(plan: Plan, work: Path, settings: Settings, backend) -> None:
    """Re-generate title/date for documents whose title was cleared by hand."""
    missing = [doc for doc in plan.documents if not doc.title.strip()]
    if not missing:
        return
    if plan.keep_name:
        raise RuntimeError("this file keeps its name (SCANNER_NAMING=off); set the title in plan.json by hand")
    invoice = einvoice.find(work / SEARCHABLE) if not settings.profile(plan.profile).split else None
    if invoice is not None and len(plan.documents) == 1:
        meta = _invoice_metadata(invoice, _tesseract_pages(work), settings)
        [doc] = missing
        doc.title, doc.date, doc.issuer, doc.summary = meta.title, meta.date, meta.issuer, meta.summary
        return
    if backend is None:
        raise RuntimeError("documents without a title need a provider's API, but no API key is configured")
    # The provider's page text is cached already, so this costs no OCR calls.
    pages = read_text(work / SEARCHABLE, work, settings, backend, plan.text_source)
    chat = CachedChat(pick(backend, settings.llm_provider), work / LLM_CACHE)
    for doc in missing:
        selected = [pages[i] for i in parse_pages(doc.pages, plan.page_count)]
        meta = metadata.describe(selected, chat, settings.title_language, settings.metadata_max_chars)
        doc.title, doc.date, doc.issuer, doc.summary = meta.title, meta.date, meta.issuer, meta.summary


def _is_whole(plan: Plan, page_lists: list[list[int]]) -> bool:
    """Whether the plan's one document is the entire input, blank pages aside.

    Only then the files inside the input go with it: nothing says which of
    several documents an invoice's XML belongs to.
    """
    if len(page_lists) != 1:
        return False
    try:
        dropped = parse_pages(plan.dropped_pages, plan.page_count) if plan.dropped_pages.strip() else []
    except ValueError:  # edited by hand
        dropped = []
    return set(page_lists[0]) | set(dropped) == set(range(plan.page_count))


def write_outputs(plan: Plan, work: Path, settings: Settings) -> list[Path]:
    # Several scans may finish at once; two "Invoice 2026-10-01" must not
    # both pick the same free name.
    with _OUTPUT_LOCK:
        return _write_outputs(plan, work, settings)


def _write_outputs(plan: Plan, work: Path, settings: Settings) -> list[Path]:
    output = settings.profile(plan.profile).output
    out_dir = output / plan.folder
    out_root = output.resolve()
    # plan.json is edited by hand; never let its folder point outside the output tree.
    if not out_dir.resolve().is_relative_to(out_root):
        raise ValueError(f"plan folder {plan.folder!r} points outside {output}")

    # Validate everything before touching a single file.
    page_lists = [parse_pages(doc.pages, plan.page_count) for doc in plan.documents]
    whole = _is_whole(plan, page_lists)
    if not whole and embedded.has_files(work / SEARCHABLE):
        log.warning("embedded files left out", extra={"source": plan.source, "documents": len(plan.documents)})

    # A rebuild replaces what the previous run of this plan wrote, but only
    # files that still are what it wrote: unique_path hands out free names, so
    # another stack may since have written a different document under a name
    # this plan once used (and its own file been moved away meanwhile).
    for number, name in enumerate(plan.written_files):
        old = (output / name).resolve()
        if not old.is_relative_to(out_root) or not old.is_file():
            continue
        expected = plan.written_sha256[number] if number < len(plan.written_sha256) else None
        if expected is None:
            log.warning("old plan without file hash: file left in place", extra={"file": name})
        elif sha256(old) != expected:
            log.warning("file changed since it was written, left in place", extra={"file": name})
        else:
            old.unlink()
    plan.written_files = []
    plan.written_sha256 = []
    plan.save(work / PLAN)

    written: list[Path] = []
    for doc, indices in zip(plan.documents, page_lists):
        if plan.keep_name:
            # The input's own name, but plan.json is edited by hand: a "/"
            # or ".." there must not lead outside the output folder.
            stem = sanitize(doc.title) or "Document"
        else:
            stem = build_stem(settings.filename_pattern, doc.title, doc.date, settings.no_date_label)
        target = unique_path(out_dir, stem, taken=set(written))
        pdfops.write_document(work / SEARCHABLE, indices, target, doc.title or stem, doc.summary, whole=whole)
        written.append(target)
        plan.written_files.append(target.relative_to(output).as_posix())
        plan.written_sha256.append(sha256(target))
        # Saved per file so a crash mid-way still knows what to clean up.
        plan.save(work / PLAN)

    write_review(plan, work)
    return written


def write_review(plan: Plan, work: Path) -> None:
    flagged = sum(doc.needs_review for doc in plan.documents)
    lines = [
        f"# Review: {plan.source}",
        "",
        f"{plan.page_count} pages, {len(plan.documents)} documents, {flagged} flagged for review.",
    ]
    if plan.dropped_pages:
        lines.append(f"Blank pages dropped: {plan.dropped_pages}")
    lines += [
        "",
        "| # | Pages | File | Confidence | Review |",
        "|---|---|---|---|---|",
    ]
    for number, (doc, name) in enumerate(zip(plan.documents, plan.written_files), start=1):
        flag = f"⚠ {doc.review_reason}" if doc.needs_review else ""
        lines.append(f"| {number} | {doc.pages} | {PurePosixPath(name).name} | {doc.confidence:.2f} | {flag} |")
    lines += [
        "",
        "## Correcting a split",
        "",
        f"1. Edit `{PLAN}` in this folder: change `pages` of the affected documents,",
        "   split or merge entries. Clear `title` to have title and date re-generated.",
        "2. Run `documentbutler rebuild \"<this folder>\"` inside the container.",
        "   The files listed in `written_files` are replaced; nothing is OCR'd again.",
        "",
    ]
    (work / REVIEW).write_text("\n".join(lines), encoding="utf-8")


def _tesseract_pages(work: Path) -> list[Page]:
    # Free and immediate, but plain text: no tables, no separate running
    # header/footer. Page markers are still found at the page edges.
    texts = pdfops.page_texts(work / SEARCHABLE)
    # Tesseract can't tell a photo or an X-ray from an empty page; both
    # yield no text. has_images=True leaves the blank decision to the
    # page's ink coverage alone, so image-only pages are never dropped.
    return [Page(index=i, markdown=text, header="", footer="", has_images=True) for i, text in enumerate(texts)]


def read_text(src: Path, work: Path, settings: Settings, backend, text_source: str) -> list[Page]:
    """Per-page text for splitting and naming, from the configured source."""
    if text_source == "tesseract":
        return _tesseract_pages(work)
    batch = (
        BatchOptions(settings.batch_poll_seconds, settings.batch_max_wait_hours * 3600)
        if settings.ocr_mode == "batch"
        else None
    )
    # Each provider caches in its own folder ("ocr" is Mistral's, as before):
    # a changed TEXT_SOURCE must not read the other one's chunks or batch jobs.
    cache = work / ("ocr" if text_source == "mistral" else f"ocr-{text_source}")
    pages = run_ocr(src, cache, pick(backend, text_source), settings.ocr_chunk_pages, settings.ocr_concurrency, batch)
    if any(page.unread for page in pages):
        # Claude refused or cut off these pages: the text layer (Tesseract's,
        # or the scan's own with OCRMYPDF_ENABLED=false) is better than none,
        # and failing the whole file would lose the rest.
        fallback = _tesseract_pages(work)
        pages = [fallback[page.index] if page.unread else page for page in pages]
    return pages


def process_stack(src: Path, folder: PurePosixPath, settings: Settings, backend, profile: Profile) -> Path:
    """Run the whole pipeline for one input file. Returns its work directory."""
    digest = sha256(src)
    work = work_dir_for(settings, profile, folder, src, digest)
    with retention.in_use(work):
        return _process_stack(src, folder, settings, backend, profile, digest, work)


def _process_stack(
    src: Path, folder: PurePosixPath, settings: Settings, backend, profile: Profile, digest: str, work: Path
) -> Path:
    work.mkdir(parents=True, exist_ok=True)
    source = (folder / src.name).as_posix()
    log.info("stack started", extra={"profile": profile.name, "source": source, "work_dir": str(work)})

    # The text layer comes first: with text_source "tesseract" it is also
    # where the text for splitting and naming is read from.
    searchable = work / SEARCHABLE
    if not searchable.exists():
        if settings.ocrmypdf_enabled:
            pdfops.make_searchable(
                src,
                searchable,
                settings.ocrmypdf_languages,
                settings.ocrmypdf_extra_args,
                settings.ocr_limits,
                priority=profile.priority,
                chunk_pages=0 if profile.priority else CHUNK_PAGES,
            )
        else:
            fileio.copy(src, searchable)

    pages = read_text(src, work, settings, backend, profile.text_source)
    if pdfops.page_count(searchable) != len(pages):
        raise RuntimeError("searchable PDF and OCR result disagree on the page count")

    ink = _ink(src, searchable, work)
    if len(ink) != len(pages):
        raise RuntimeError("ink measurement and OCR result disagree on the page count")
    pages = [replace(page, ink=value) for page, value in zip(pages, ink)]

    plan_path = work / PLAN
    if plan_path.exists():
        plan = Plan.load(plan_path)
        log.info("existing plan reused", extra={"source": source})
    elif not profile.naming:
        plan = keep_name_plan(pages, settings, source, digest, folder, src.stem)
        plan.profile = profile.name
        plan.text_source = profile.text_source
        plan.save(plan_path)
    else:
        invoice = None if profile.split else einvoice.find(src)
        # An e-invoice brings its own name, so its input needs no chat model.
        chat = CachedChat(pick(backend, profile.chat), work / LLM_CACHE) if invoice is None else None
        plan = build_plan(
            pages, settings, chat, source, digest, folder, work / DECISIONS, split=profile.split, invoice=invoice
        )
        plan.profile = profile.name
        plan.text_source = profile.text_source
        plan.save(plan_path)

    written = write_outputs(plan, work, settings)
    log.info(
        "stack done",
        extra={
            "profile": profile.name,
            "source": source,
            "documents": len(written),
            "needs_review": sum(d.needs_review for d in plan.documents),
            "review_file": str(work / REVIEW),
        },
    )
    return work


def rebuild(work: Path, settings: Settings, backend) -> list[Path]:
    """Re-cut a stack from its (hand-edited) plan without any new OCR."""
    plan_path = work / PLAN
    if not plan_path.exists():
        raise FileNotFoundError(f"no {PLAN} in {work}")
    plan = Plan.load(plan_path)
    _retitle(plan, work, settings, backend)
    written = write_outputs(plan, work, settings)
    log.info("stack rebuilt", extra={"source": plan.source, "documents": len(written)})
    return written


def paperless_content(pages: list[Page]) -> str:
    """The provider's pages as one text for Paperless: Markdown, tables kept, images left out."""
    blocks = []
    for page in pages:
        parts = [page.header, _IMAGE_REF.sub("", page.markdown), page.footer]
        text = "\n\n".join(part.strip() for part in parts if part and part.strip())
        if text:
            blocks.append(text)
    return "\n\n".join(blocks)


def process_for_paperless(
    src: Path, folder: PurePosixPath, settings: Settings, client, profile: Profile, backend=None
) -> int | None:
    """Add the Tesseract text layer and hand the file to Paperless-ngx.

    With text_source "mistral" or "claude", the provider reads the file
    before the upload, and its text replaces the document's content in
    Paperless right after the document is created: tables and layout survive
    far better than in Tesseract's plain text. The PDF's own text layer stays
    Tesseract's, because only that one has word positions.

    Returns the new Paperless document id. The task id is stored right after
    the upload, so a restart waits for that task instead of uploading the
    file a second time.
    """
    digest = sha256(src)
    ledger = settings.work_dir / profile.name / LEDGER
    source = (folder / src.name).as_posix()
    with _LEDGER_LOCK:
        uploaded = _read_ledger(ledger)
        if digest in uploaded and uploaded[digest].get("pending_archive") and uploaded[digest].get("file") == source:
            # Uploaded, then the process died before the original was moved
            # to archive/. This is that same file, not a second copy.
            raise UploadRecovered(digest, uploaded[digest]["document"])
        if digest in uploaded:
            # Paperless's own duplicate check compares the uploaded file, and
            # ocrmypdf writes a slightly different PDF every run, so it can't
            # catch a scan that is dropped in twice. This check compares originals.
            raise DuplicateFile(
                f"this exact file was already uploaded as Paperless document {uploaded[digest]['document']} "
                f"on {uploaded[digest]['date']}; remove its entry from {LEDGER} to upload it again",
                document=uploaded[digest]["document"],
                checked_before_upload=True,
            )
        if digest in _UPLOADING:
            raise AlreadyInProgress("an identical file is being uploaded right now")
        _UPLOADING.add(digest)
    try:
        with retention.in_use(work_dir_for(settings, profile, folder, src, digest)):
            return _upload(src, folder, settings, client, profile, backend, digest, ledger)
    finally:
        with _LEDGER_LOCK:
            _UPLOADING.discard(digest)


class UploadRecovered(Exception):
    """The file was uploaded before a crash but never archived: the watcher archives it now."""

    def __init__(self, digest: str, document: int | None) -> None:
        super().__init__(f"already uploaded as Paperless document {document}; only archiving was missing")
        self.digest = digest
        self.document = document


def mark_archived(settings: Settings, profile: Profile, digest: str) -> None:
    """The original is in archive/: from now on an identical file is a duplicate."""
    ledger = settings.work_dir / profile.name / LEDGER
    with _LEDGER_LOCK:
        uploaded = _read_ledger(ledger)
        entry = uploaded.get(digest)
        if entry and entry.pop("pending_archive", False):
            write_json(ledger, uploaded, ensure_ascii=False, indent=1)


class AlreadyInProgress(Exception):
    """An identical file is being worked on; this one waits for the next round."""


def _ink(src: Path, searchable: Path, work: Path) -> list[Ink]:
    """What every page shows of content, measured once and kept in the work directory.

    The ink is measured on the scan itself. The words come from the text
    layer, Tesseract's for a scan: unlike a language model it doesn't invent
    sentences on empty paper, and it reads small print the ink measurement
    takes for dust.
    """
    ink = _read_ink(work / INK)
    if ink is None:
        texts = pdfops.page_texts(searchable)
        measured = pdfops.measure_ink(src)
        if len(measured) != len(texts):
            raise RuntimeError("scan and searchable PDF disagree on the page count")
        ink = [replace(page, words=pdfops.count_words(text)) for page, text in zip(measured, texts)]
        write_json(work / INK, [asdict(page) for page in ink])
    return ink


def _read_ink(path: Path) -> list[Ink] | None:
    """The saved ink measurement, or None if there is none or it can't be read: it is cheap to redo.

    A file of an older version holds one number per page; it is measured again.
    """
    try:
        return [Ink(**page) for page in json.loads(path.read_text(encoding="utf-8"))]
    except (OSError, ValueError, TypeError):
        return None


def _read_ledger(ledger: Path) -> dict:
    return json.loads(ledger.read_text(encoding="utf-8")) if ledger.exists() else {}


def _upload(src, folder, settings, client, profile, backend, digest: str, ledger: Path) -> int | None:
    source = (folder / src.name).as_posix()
    work = work_dir_for(settings, profile, folder, src, digest)
    work.mkdir(parents=True, exist_ok=True)
    log.info("paperless started", extra={"source": source})

    searchable = work / SEARCHABLE
    if not searchable.exists():
        if settings.ocrmypdf_enabled:
            pdfops.make_searchable(
                src,
                searchable,
                settings.ocrmypdf_languages,
                settings.ocrmypdf_extra_args,
                settings.ocr_limits,
                priority=profile.priority,
                chunk_pages=0 if profile.priority else CHUNK_PAGES,
            )
        else:
            fileio.copy(src, searchable)

    # Blank pages go by their ink alone: there is no text rule to fall back
    # on, so BLANK_MAX_INK_PERCENT=0 leaves every page in. Checked before
    # the provider is paid for a scan of nothing.
    blank: set[int] = set()
    if settings.drop_blank_pages and settings.blank_max_ink > 0:
        if pdfops.is_signed(searchable):
            # Uploaded byte for byte: removing a page would break the
            # signature, and such files are born digital, not scans.
            log.info("blank pages kept", extra={"source": source, "reason": "digitally signed"})
        else:
            ink = _ink(src, searchable, work)
            blank = {index for index, page in enumerate(ink) if page.empty(settings.blank_max_ink)}
            if blank and len(blank) == len(ink):
                raise RuntimeError("every page of the scan is blank")
            # No review file here: the log is where the left-out pages are named.
            log.info(
                "blank pages detected",
                extra={
                    "blank": len(blank),
                    "content": len(ink) - len(blank),
                    "dropped_pages": format_pages(list(blank)),
                },
            )

    content = None
    pages = None
    if profile.text_source != "tesseract":
        # Fetched before the upload, so the content can be replaced within
        # seconds of the document appearing: before a tagger watching
        # Paperless is likely to read it.
        pages = read_text(src, work, settings, backend, profile.text_source)
        content = paperless_content([page for page in pages if page.index not in blank])

    filler = proposal = None
    if profile.fill:
        # Asked before the upload as well: a paused or unreachable provider
        # keeps the file in the inbox. The answer is cached, so a retry
        # doesn't pay again, unless the lists of names changed meanwhile.
        filler = fill.Filler(settings, profile, client)
        text_pages = [page for page in (pages or _tesseract_pages(work)) if page.index not in blank]
        proposal, reason = filler.analyse(text_pages, CachedChat(pick(backend, profile.chat), work / LLM_CACHE))
        if proposal is None:
            log.info("paperless fields left unfilled", extra={"source": source, "reason": reason})

    state = work / UPLOAD
    wait_seconds = settings.paperless_max_wait_minutes * 60
    task = task_id = None
    lost = False  # uploaded before, but Paperless has no record of that upload
    # When the first upload without an answer was sent, if there was one.
    unanswered: str | None = None
    if state.exists():
        task_id, lost, unanswered = _stored_task(state, source)
        if task_id is not None:
            log.info("paperless upload resumed", extra={"source": source, "task": task_id})
            try:
                task = client.wait(task_id, 5, wait_seconds)
            except TaskUnknown:
                # A restored or reset Paperless database: waiting would never end.
                log.warning("paperless task unknown, uploading again", extra={"source": source, "task": task_id})
                task_id = None
                lost = True
        if task_id is None:
            # The same bytes again: if the first upload did become a document,
            # Paperless rejects this one as a duplicate of it (see below).
            # Kept on disk until the outcome is known: a try that ends before
            # it must still treat a duplicate as the lost upload's document.
            write_json(state, _lost(unanswered))
    if task_id is None:
        upload = searchable
        if blank:
            upload = work / TRIMMED
            # Trimmed again, the file would differ from the first upload and
            # slip past Paperless's duplicate check.
            if not (lost and upload.exists()):
                pdfops.drop_pages(searchable, blank, upload)
        # Recorded before sending: Paperless may take the file and the answer
        # still get lost (a timeout, a crash). The next try then finds the
        # document as a duplicate and must know it for this file's own.
        write_json(state, _lost(unanswered or _utc_now()))
        try:
            task_id = client.upload(upload, src.name, list(profile.paperless.tags))
        except (PaperlessError, PaperlessUnavailable) as exc:
            if not getattr(exc, "maybe_received", False):
                # Never arrived, or turned away: as if it hadn't been sent.
                if lost:
                    write_json(state, _lost(unanswered))
                else:
                    state.unlink(missing_ok=True)
            raise
        write_json(state, {**_lost(unanswered), "task_id": task_id, "lost": lost})
        log.info("paperless uploaded", extra={"source": source, "task": task_id})
        task = client.wait(task_id, 5, wait_seconds)

    if task is None:
        # Still queued in Paperless. Leave everything in place; the next try
        # resumes waiting for the same task.
        raise PaperlessUnavailable(f"consumption of task {task_id} not finished yet")
    if task_status(task) != "SUCCESS":
        # A later retry (e.g. after deleting a duplicate) must upload again,
        # still knowing that an earlier upload may have become a document.
        if lost:
            write_json(state, _lost(unanswered))
        else:
            state.unlink(missing_ok=True)
        message = task_message(task)
        existing = duplicate_of(message, src.name)
        if existing is not False:
            if lost:
                # The first upload's document: it was consumed before
                # Paperless forgot the task. Archived like an upload recovered
                # after a restart; its content and fields stay as they are,
                # unless this file's own upload made it a moment ago and
                # nobody was there to fill them in.
                if existing is not None and unanswered and _added_since(client, existing, unanswered):
                    _complete(client, existing, filler, proposal, content)
                _record_upload(ledger, digest, existing, source)
                shutil.rmtree(work, ignore_errors=True)
                raise UploadRecovered(digest, existing)
            raise DuplicateFile(
                "Paperless rejected it as a duplicate", document=existing, checked_before_upload=False
            )
        raise PaperlessError(f"Paperless did not consume the file: {message}")

    document = task_document_id(task)
    log.info("paperless document created", extra={"source": source, "document": document})
    if document is not None:
        _complete(client, document, filler, proposal, content)
    _record_upload(ledger, digest, document, source)
    # Nothing left to review: the work copy would only duplicate the document.
    shutil.rmtree(work, ignore_errors=True)
    return document


def _complete(client, document: int, filler, proposal, content: str | None) -> None:
    """Give the new document the provider's text and the fields the model proposed."""
    # Filling as the input's own user: the content goes in the same PATCH.
    merged = filler is not None and filler.shares_client and content is not None
    if content is not None and not merged:
        _replace_content(client, document, content)
    if filler is not None:
        if filler.apply(document, proposal, content if merged else None):
            log.info("paperless content replaced", extra={"document": document, "chars": len(content)})
        elif merged:
            # The fields failed and took the content with them: on its own, then.
            _replace_content(client, document, content)


# How far Paperless's clock may be behind this one's.
CLOCK_SKEW = timedelta(minutes=2)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _added_since(client, document: int, sent: str) -> bool:
    """Whether the document came into Paperless after `sent`; False if that can't be told.

    One that was there before is somebody else's: what its owner entered stays.
    """
    try:
        added = datetime.fromisoformat(client.document(document)["added"])
        return added.astimezone(timezone.utc) >= datetime.fromisoformat(sent) - CLOCK_SKEW
    except (PaperlessError, KeyError, TypeError, ValueError):
        return False


def _lost(unanswered: str | None) -> dict:
    """The task file of an upload without a known task; `unanswered`: when it was sent, if its answer never came."""
    return {"lost": True, **({"unanswered": unanswered} if unanswered else {})}


def _record_upload(ledger: Path, digest: str, document: int | None, source: str) -> None:
    with _LEDGER_LOCK:  # re-read: other uploads may have finished meanwhile
        uploaded = _read_ledger(ledger)
        # pending_archive: until the watcher has moved the original to
        # archive/, this entry is not yet a "duplicate" (see mark_archived).
        uploaded[digest] = {"document": document, "file": source, "date": date.today().isoformat(), "pending_archive": True}
        write_json(ledger, uploaded, ensure_ascii=False, indent=1)


def _stored_task(state: Path, source: str) -> tuple[str | None, bool, str | None]:
    """The task id saved after an upload, whether an earlier upload was lost, and since when one is unanswered.

    `{"lost": true}` alone: Paperless had forgotten an upload, and the one
    sent again has no task yet. With "unanswered", the answer to an upload
    never came. Files of older versions hold only "task_id".
    An unreadable file counts as a lost upload without a task: sent again.
    """
    try:
        stored = json.loads(state.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        stored = None
    if isinstance(stored, dict):
        task_id, lost = stored.get("task_id"), stored.get("lost") is True
        unanswered = stored.get("unanswered") if isinstance(stored.get("unanswered"), str) else None
        if isinstance(task_id, str) and task_id:
            return task_id, lost, unanswered
        if lost:
            return None, True, unanswered
    log.warning("paperless task file unreadable, uploading again", extra={"source": source})
    return None, True, None


def _replace_content(client, document: int, content: str) -> None:
    try:
        client.set_content(document, content)
        log.info("paperless content replaced", extra={"document": document, "chars": len(content)})
    except (PaperlessError, PaperlessUnavailable) as exc:
        # The document exists either way; uploading again would only
        # create a duplicate. Keep Tesseract's content and say so.
        log.warning("paperless content not replaced", extra={"document": document, "error": str(exc)[:300]})
