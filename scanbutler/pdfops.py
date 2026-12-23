"""PDF manipulation: text layer via ocrmypdf, page extraction via pikepdf."""

from __future__ import annotations

import logging
import os
import re
import shlex
import signal
import subprocess
import threading
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

import pikepdf
import pypdfium2 as pdfium
from PIL import ImageFilter

from . import embedded, fileio, images

log = logging.getLogger(__name__)

# The page is rendered at this resolution to look for ink.
INK_DPI = 100
# Grey levels below the paper colour from which a pixel counts as ink. Pale
# print (a worn ribbon, a faint copy) is only this much darker than paper.
PALE_CONTRAST = 20
# Small dark marks (a page number, a signature, a stamp) are looked for in
# cells of this many pixels; a cell counts when this share of it is at least
# MARK_CONTRAST darker than paper. A speck of dust fills less of a cell.
MARK_CONTRAST = 40
MARK_CELL = 8
MARK_SHARE = 0.10
# A page whose median grey is darker than this has no paper to measure
# against (an X-ray, a dark photo, a black cover sheet): it is measured
# against white paper instead, and counts as full of ink, not as empty.
DARK_MEDIAN = 128
_WORD = re.compile(r"[^\W\d_]{4,}")

# PDFium is not thread-safe, not even across separate documents: two threads
# in it at once can crash the whole process. Scans of several profiles, and
# several scans of one profile, are processed in parallel, so every use of
# pdfium in this module holds this lock.
_PDFIUM = threading.Lock()


def page_count(path: Path | BinaryIO) -> int:
    with pikepdf.open(path) as pdf:
        return len(pdf.pages)


def page_texts(path: Path) -> list[str]:
    """The text layer of every page, in reading order as stored in the PDF."""
    with _PDFIUM:
        doc = pdfium.PdfDocument(str(path))
        try:
            texts = []
            for page in doc:
                textpage = page.get_textpage()
                texts.append(textpage.get_text_range())
                textpage.close()
            return texts
        finally:
            doc.close()


@dataclass(frozen=True)
class Ink:
    """What a page shows of content: the evidence for calling it empty or not."""

    # Share of the page area (0..1) that is visibly darker than the paper.
    pale: float
    # Cells of the page that hold small dark marks.
    marks: int
    # Words the page's text layer has; 0 if unknown.
    words: int = 0

    def empty(self, max_pale: float) -> bool:
        """True only if nothing speaks for content: a page in doubt is not empty."""
        return self.pale < max_pale and not self.marks and not self.words


def count_words(text: str) -> int:
    """Words of at least four letters. Text recognition on empty paper yields stray characters, not these."""
    return len(_WORD.findall(text))


def _paper(histogram: list[int]) -> int:
    """The page's own background grey: its median, or white for a mostly dark page."""
    total, running = sum(histogram), 0
    for value, count in enumerate(histogram):
        running += count
        if running * 2 >= total:
            return 255 if value < DARK_MEDIAN else value
    return 255


def _measure(image) -> Ink:
    width, height = image.size
    # Area: a 5% margin is ignored (scanner edges), and a median filter at
    # half size removes dust and thin fold lines.
    area = image.crop((width // 20, height // 20, width - width // 20, height - height // 20))
    histogram = area.reduce(2).filter(ImageFilter.MedianFilter(3)).histogram()
    pale = sum(histogram[: max(0, _paper(histogram) - PALE_CONTRAST)]) / sum(histogram)
    # Marks: page numbers and footnotes sit close to the edge and are too
    # thin for the filter above, so this looks at full size with a 2% margin.
    fine = image.crop((width // 50, height // 50, width - width // 50, height - height // 50))
    threshold = _paper(fine.histogram()) - MARK_CONTRAST
    dark = fine.point(lambda value: 255 if value < threshold else 0)
    # Counted on two grids, half a cell apart: a digit that straddles the
    # cells of one grid sits inside a cell of the other.
    shifted = dark.crop((MARK_CELL // 2, MARK_CELL // 2, *dark.size))
    marks = max(sum(grid.reduce(MARK_CELL).histogram()[round(255 * MARK_SHARE) :]) for grid in (dark, shifted))
    return Ink(pale=pale, marks=marks)


def measure_ink(path: Path) -> list[Ink]:
    """The ink on every page of `path`, measured on the page image.

    The thresholds follow each page's own background, so tinted paper and
    pale forms are measured fairly. This is independent of OCR, which matters
    because OCR models can hallucinate text on blank pages.
    """
    result = []
    with _PDFIUM:
        doc = pdfium.PdfDocument(str(path))
        try:
            for page in doc:
                # Measured page by page: the images of a big stack would not fit in memory.
                result.append(_measure(page.render(scale=INK_DPI / 72, grayscale=True).to_pil().convert("L")))
        finally:
            doc.close()
    return result


def page_jpegs(pdf_bytes: bytes, dpi: int, max_side: int) -> list[bytes]:
    """Every page of a PDF as a JPEG, for a model that reads images, not PDFs.

    Rendered at `dpi`, but never larger than `max_side` pixels on the long
    side: vision models scale larger images down anyway. Only the rendering
    holds the pdfium lock; the JPEGs are encoded after it.
    """
    with _PDFIUM:
        doc = pdfium.PdfDocument(pdf_bytes)
        try:
            pages = []
            for page in doc:
                scale = min(dpi / 72, max_side / max(page.get_size()))
                pages.append(page.render(scale=scale).to_pil().convert("RGB"))  # a copy, off the bitmap
        finally:
            doc.close()
    return [images.to_jpeg(image, max_side) for image in pages]


# ocrmypdf modes, best first. A pure scan gets the full treatment: any old
# text layer is discarded, pages are straightened, the image Tesseract sees
# is cleaned (the output image stays as scanned) and upsampled to 300 dpi.
# A PDF that already has text (born digital, like an online bank statement,
# or scanned with the scanner's own OCR) uses --redo-ocr instead: it replaces
# invisible OCR text but keeps real digital text. --force-ocr would turn such
# a page into a picture of itself, many times the size. --redo-ocr can't be
# combined with --deskew, and it skips --clean: unpaper is meant for scans,
# and ocrmypdf rasterizes at the resolution of the sharpest image on a page,
# so one high-resolution logo made unpaper work at ~1550 dpi until the
# kernel killed it.
SCAN_MODE = ("scan", ["--force-ocr", "--rotate-pages", "--deskew", "--clean", "--oversample", "300"])
REDO_MODE = ("redo", ["--redo-ocr", "--rotate-pages", "--oversample", "300"])
# Only OCR pages without any text, with no image processing. For a tagged
# (structured, born-digital) PDF this keeps the file as it is.
PLAIN_MODE = ("plain", ["--skip-text"])


@dataclass(frozen=True)
class OcrLimits:
    """Upper bounds so one odd page can't exhaust the server.

    ocrmypdf rasterizes a page at the resolution of its sharpest image. A
    colour logo stored at ~1550 dpi turns an A4 page into a 230-megapixel
    bitmap, which killed unpaper in a 2 GB container. --redo-ocr together with
    max_ocr_mpixels handled the same page and still found its text.
    """

    # Tesseract sees at most this many megapixels per page; larger images are
    # downsampled for OCR only. Peak memory is about jobs x 16 B x this value.
    max_ocr_mpixels: int = 50
    # Seconds Tesseract may spend on one page before giving up on it.
    page_timeout: int = 300
    # Minutes one ocrmypdf run may take before the next mode is tried.
    file_timeout_minutes: int = 120
    # In the last-resort mode, pages above this are kept without new OCR.
    skip_big_mpixels: int = 200
    # Images sharper than this are downsampled before OCR (0 = never). Text
    # needs no more; it keeps a page's raster, and so the memory, bounded:
    # A4 at 600 dpi is ~35 megapixels instead of ~230 at 1550 dpi.
    max_image_dpi: int = 600

    def args(self, mode: str) -> list[str]:
        extra = ["--max-ocr-image-mpixels", str(self.max_ocr_mpixels), "--tesseract-timeout", str(self.page_timeout)]
        if mode == "plain":
            extra += ["--skip-big", str(self.skip_big_mpixels)]
        return extra


class JobBudget:
    """OCR jobs shared by all inputs, with priority runs served first.

    Each ocrmypdf run starts several jobs, one page each. A run asks for one
    job per page and gets as many as are free, at least one; with none free it
    waits. Priority runs (scanner, Paperless) go ahead of every waiting stack
    run. A running ocrmypdf can't give jobs back, so stacks are OCR'd in short
    chunks (see make_searchable) and a scan never waits long. The budget
    follows the container's memory, so less memory means waiting, never
    running out.
    """

    def __init__(self, total: int) -> None:
        self.total = max(1, total)
        self._free = self.total
        self._priority_waiting = 0
        self._cond = threading.Condition()

    @contextmanager
    def reserve(self, want: int, priority: bool = False):
        want = max(1, min(want, self.total))

        def ready() -> bool:
            return self._free > 0 and (priority or self._priority_waiting == 0)

        with self._cond:
            if not ready():
                log.info("waiting for ocr jobs", extra={"want": want, "free": self._free, "priority": priority})
            if priority:
                self._priority_waiting += 1
            try:
                self._cond.wait_for(ready)
            finally:
                if priority:
                    self._priority_waiting -= 1
                    self._cond.notify_all()  # stacks may go once no priority run waits
            granted = min(want, self._free)
            self._free -= granted
        try:
            yield granted
        finally:
            with self._cond:
                self._free += granted
                self._cond.notify_all()


# Set once at startup (see __main__); unlimited unless configured.
JOBS = JobBudget(1 << 16)


def configure_jobs(total: int) -> None:
    global JOBS
    JOBS = JobBudget(total)


def max_image_dpi(path: Path) -> float:
    """The highest image resolution on any page, as ocrmypdf will rasterize it."""
    from ocrmypdf.pdfinfo import PdfInfo  # heavy import, only needed here

    best = 0.0
    for page in PdfInfo(path).pages:
        if page.dpi:
            best = max(best, page.dpi.x, page.dpi.y)
    return best


def downsample_images(src: Path, dst: Path, dpi: int, timeout: float | None = None) -> None:
    """Rewrite `src` with every image above `dpi` downsampled to `dpi` (Ghostscript).

    Text and vector graphics stay as they are. Downsampled images are stored
    as high-quality JPEG (colour, grey) or CCITT (black and white).
    """
    cmd = [
        "gs", "-q", "-dNOPAUSE", "-dBATCH", "-dSAFER",
        "-sDEVICE=pdfwrite", "-dCompatibilityLevel=1.7",
        "-dDownsampleColorImages=true", "-dDownsampleGrayImages=true", "-dDownsampleMonoImages=true",
        f"-dColorImageResolution={dpi}", f"-dGrayImageResolution={dpi}", f"-dMonoImageResolution={dpi}",
        "-dColorImageDownsampleThreshold=1.0", "-dGrayImageDownsampleThreshold=1.0",
        "-dMonoImageDownsampleThreshold=1.0",
        "-dColorImageDownsampleType=/Bicubic", "-dGrayImageDownsampleType=/Bicubic",
        "-dAutoFilterColorImages=false", "-dAutoFilterGrayImages=false",
        "-dColorImageFilter=/DCTEncode", "-dGrayImageFilter=/DCTEncode", "-dJPEGQ=92",
        f"-sOutputFile={dst}",
        str(src),
    ]
    try:
        # In its own group, like ocrmypdf: a restart of the service ends it too.
        result = run_group(cmd, timeout)
    except subprocess.TimeoutExpired:
        dst.unlink(missing_ok=True)
        raise RuntimeError(f"Ghostscript did not finish downsampling images within {timeout:.0f} s") from None
    if result.returncode != 0:
        dst.unlink(missing_ok=True)
        raise RuntimeError(f"Ghostscript could not downsample images: {result.stderr.strip()[-500:]}")


def ocr_modes(has_text: bool, tagged: bool = False) -> list[tuple[str, list[str]]]:
    if tagged:
        # Office documents, bank statements and the like: the text is the
        # original, and re-OCR would discard the PDF's structure tree.
        return [PLAIN_MODE]
    return [REDO_MODE, PLAIN_MODE] if has_text else [SCAN_MODE, REDO_MODE, PLAIN_MODE]


def is_tagged(path: Path) -> bool:
    """Whether the PDF carries a logical structure tree (a "Tagged PDF")."""
    with pikepdf.open(path) as pdf:
        mark_info = pdf.Root.get("/MarkInfo")
        marked = bool(mark_info.get("/Marked", False)) if isinstance(mark_info, pikepdf.Dictionary) else False
        return "/StructTreeRoot" in pdf.Root or marked


def is_signed(path: Path) -> bool:
    """Whether the PDF carries a digital signature, by the same test ocrmypdf uses.

    ocrmypdf refuses such a file (DigitalSignatureError): any change to it,
    a text layer included, would break the signature.
    """
    with pikepdf.open(path) as pdf:
        acroform = pdf.Root.get("/AcroForm")
        if not isinstance(acroform, pikepdf.Dictionary):
            return False
        try:
            return bool(int(acroform.get("/SigFlags", 0)) & 1)
        except (TypeError, ValueError):
            return False


def _ocrmypdf_error(returncode: int, stderr: str) -> str:
    """The lines of ocrmypdf's output that say what went wrong."""
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    telling = [
        line
        for line in lines
        if any(word in line.lower() for word in ("error", "exception", "failed", "errno", "not ", "cannot", "unable"))
    ]
    detail = " | ".join((telling or lines)[-6:])
    if returncode == 2 and "InputFileError" in stderr:
        # ocrmypdf prints nothing more than the exception's name here.
        detail += " (the PDF could not be read: damaged, or not completely written)"
    return f"exit code {returncode}: {detail[-1200:]}"


def looks_complete(path: Path) -> bool:
    """Whether a PDF has been written to the end: its last bytes hold %%EOF.

    A scanner that pauses while writing leaves a file that stays the same
    size for a while but is cut off.
    """
    try:
        with path.open("rb") as handle:
            handle.seek(0, 2)
            handle.seek(max(0, handle.tell() - 2048))
            return b"%%EOF" in handle.read()
    except OSError:
        return False


def make_searchable(
    src: Path,
    dst: Path,
    languages: str,
    extra_args: str,
    limits: OcrLimits = OcrLimits(),
    *,
    priority: bool = False,
    chunk_pages: int = 0,
    env: dict[str, str] | None = None,
) -> None:
    """Add an invisible Tesseract text layer so every output PDF is searchable.

    Mistral OCR returns text without word positions, so it cannot place a text
    layer itself; Tesseract only has to be good enough for full-text search.
    If the best mode for the file fails, simpler ones are tried before giving up.

    With `chunk_pages`, a longer file is OCR'd in pieces of that many pages,
    each with its own share of the job budget, so priority runs can get in
    between. Finished pieces survive a restart.
    """
    try:
        pages = page_count(src)
        has_text = any(text.strip() for text in page_texts(src))
        tagged = has_text and is_tagged(src)
        signed = is_signed(src)
    except Exception:  # noqa: BLE001 - an unreadable file fails in ocrmypdf with a clearer message
        pages, has_text, tagged, signed = 1, False, False, False
    if signed and "--invalidate-digital-signatures" not in shlex.split(extra_args):
        # Passed on byte for byte, so the signature stays valid. Such files
        # are born digital and normally carry their text already; Paperless
        # also leaves them as they are and uses their own text.
        log.info("text layer skipped", extra={"file": src.name, "reason": "digitally signed", "has_text": has_text})
        fileio.copy(src, dst)
        return
    # Files inside the PDF (the XML of an e-invoice) don't survive every step
    # below. They are put back before `dst` appears: a `dst` counts as finished.
    keep_files = embedded.has_files(src)
    made = dst.with_name(dst.name + ".made.pdf") if keep_files else dst
    # Tagged PDFs only get the quick plain mode, and a piece would lose the tags.
    if chunk_pages and pages > chunk_pages and not tagged:
        _searchable_in_chunks(src, made, languages, extra_args, limits, pages, chunk_pages)
    else:
        _searchable(src, src.name, made, languages, extra_args, limits, priority, pages, has_text, tagged, env)
    if keep_files:
        embedded.restore(src, made, dst, pdfa=_makes_pdfa(extra_args))


def _makes_pdfa(extra_args: str) -> bool:
    """Whether OCRMYPDF_EXTRA_ARGS has ocrmypdf write PDF/A; by default it doesn't."""
    return re.search(r"--output-type[ =]+pdfa", " ".join(shlex.split(extra_args))) is not None


def _searchable_in_chunks(
    src: Path, dst: Path, languages: str, extra_args: str, limits: OcrLimits, pages: int, chunk_pages: int
) -> None:
    log.info("text layer in chunks", extra={"file": src.name, "pages": pages, "chunk_pages": chunk_pages})
    parts = []
    with pikepdf.open(src) as pdf:
        for start in range(0, pages, chunk_pages):
            end = min(start + chunk_pages, pages)
            part = dst.with_name(f"{dst.name}.part{start // chunk_pages:04d}.pdf")
            parts.append(part)
            if part.exists():  # done before a restart
                continue
            piece = part.with_name(part.name + ".src.pdf")
            try:
                out = pikepdf.new()
                out.pages.extend(pdf.pages[start:end])
                out.save(piece)
                has_text = any(text.strip() for text in page_texts(piece))
                name = f"{src.name} [pages {start + 1}-{end}]"
                _searchable(piece, name, part, languages, extra_args, limits, False, end - start, has_text, False)
            finally:
                piece.unlink(missing_ok=True)
    tmp = dst.with_name(dst.name + ".tmp.pdf")
    with ExitStack() as stack:
        out = pikepdf.new()
        for part in parts:
            out.pages.extend(stack.enter_context(pikepdf.open(part)).pages)
        out.save(tmp)
    tmp.replace(dst)
    for part in parts:
        part.unlink(missing_ok=True)


# ocrmypdf's exit code when it wrote the output, but its own check of the
# output found streams it can't decode.
INVALID_OUTPUT = 4
_UNDECODABLE = re.compile(r"could not be decoded: (.+)")


def _stream_problems(path: Path) -> set[str]:
    """Why streams of `path` can't be decoded, by ocrmypdf's own check."""
    from ocrmypdf._stream_check import check_streams  # the check behind exit code 4

    with pikepdf.open(path) as pdf:
        return {m.group(1).strip() for line in check_streams(pdf) if (m := _UNDECODABLE.search(line))}


def inherited_problems(stderr: str, src: Path) -> list[str] | None:
    """The output check's complaints, if the input already had every one of them.

    A scan may hold images that are valid PDF but that pikepdf refuses, e.g.
    CCITT fax images without /DecodeParms (the spec has defaults for them).
    ocrmypdf then writes a complete output and still exits with 4. Such an
    output is no worse than the input. None if anything else went wrong, or
    if the output has a problem the input doesn't.
    """
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    reasons = {m.group(1).strip() for line in lines if (m := _UNDECODABLE.search(line))}
    others = [line for line in lines if "error" in line.lower() and not _UNDECODABLE.search(line)]
    if not reasons or others:
        return None
    try:
        known = _stream_problems(src)
    except Exception:  # noqa: BLE001 - can't compare, so don't accept
        return None
    return sorted(reasons) if reasons <= known else None


def _searchable(
    src: Path,
    name_for_log: str,
    dst: Path,
    languages: str,
    extra_args: str,
    limits: OcrLimits,
    priority: bool,
    pages: int,
    has_text: bool,
    tagged: bool,
    env: dict[str, str] | None = None,
) -> None:
    tmp = dst.with_name(dst.name + ".tmp.pdf")
    log.info("text layer started", extra={"file": name_for_log, "has_text": has_text, "tagged": tagged})

    # Tagged PDFs are not re-OCR'd at all, so they don't need this.
    ocr_input, prepared = src, dst.with_name(dst.name + ".prepared.pdf")
    if limits.max_image_dpi and not tagged:
        try:
            dpi = max_image_dpi(src)
        except Exception:  # noqa: BLE001 - leave odd files to ocrmypdf's own error handling
            dpi = 0.0
        if dpi > limits.max_image_dpi * 1.05:
            downsample_images(src, prepared, limits.max_image_dpi, limits.file_timeout_minutes * 60)
            ocr_input = prepared
            log.info(
                "images downsampled",
                extra={"file": name_for_log, "from_dpi": round(dpi), "to_dpi": limits.max_image_dpi},
            )
    try:
        with JOBS.reserve(pages, priority) as granted:
            _run_modes(name_for_log, ocr_input, dst, tmp, languages, granted, extra_args, limits, has_text, tagged, env)
    finally:
        prepared.unlink(missing_ok=True)


def _run_modes(
    name_for_log: str,
    src: Path,
    dst: Path,
    tmp: Path,
    languages: str,
    jobs: int,
    extra_args: str,
    limits: OcrLimits,
    has_text: bool,
    tagged: bool,
    env: dict[str, str] | None = None,
) -> None:
    errors = []
    for name, options in ocr_modes(has_text, tagged):
        cmd = [
            "ocrmypdf",
            *options,
            *limits.args(name),
            "--output-type", "pdf",
            "--language", languages,
            "--jobs", str(jobs),
            "--no-progress-bar",
            *shlex.split(extra_args),
            str(src),
            str(tmp),
        ]
        try:
            result = run_group(cmd, limits.file_timeout_minutes * 60, env)
        except subprocess.TimeoutExpired:
            result = subprocess.CompletedProcess(
                cmd, -1, "", f"error: not finished after {limits.file_timeout_minutes} minutes, stopped"
            )
        if result.returncode == 0:
            tmp.replace(dst)
            log.info("text layer done", extra={"file": name_for_log, "mode": name, "fallback": bool(errors)})
            return
        if result.returncode == INVALID_OUTPUT and tmp.exists():
            inherited = inherited_problems(result.stderr, src)
            if inherited is not None:
                tmp.replace(dst)
                log.warning(
                    "text layer done",
                    extra={"file": name_for_log, "mode": name, "fallback": bool(errors), "input_streams_unreadable": inherited},
                )
                return
        tmp.unlink(missing_ok=True)
        error = _ocrmypdf_error(result.returncode, result.stderr)
        errors.append(f"{name}: {error}")
        log.warning("text layer mode failed", extra={"file": name_for_log, "mode": name, "error": error})
    raise RuntimeError("ocrmypdf failed in every mode. " + " || ".join(errors))


_GROUPS: set[int] = set()
_GROUPS_LOCK = threading.Lock()
_ending = threading.Event()  # set by kill_groups(): nothing new starts


def run_group(cmd: list[str], timeout: float | None, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    """Run `cmd` in its own process group; on a timeout, kill the whole group.

    subprocess.run(timeout=...) kills only the process it started. ocrmypdf's
    workers and the programs they run (tesseract, unpaper, Ghostscript) would
    carry on with their memory while the next mode starts with the same job
    budget.
    """
    with _GROUPS_LOCK:
        if _ending.is_set():
            raise RuntimeError("the service is stopping")
        process = subprocess.Popen(
            # errors="replace": a warning may quote bytes from the PDF (a font
            # or file name in Latin-1), which must not fail a file that OCR'd fine.
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace", env=env, start_new_session=True
        )
        _GROUPS.add(process.pid)
    with process:
        try:
            out, err = process.communicate(timeout=timeout)
        except BaseException:
            _kill_group(process.pid)
            process.communicate()  # reap it; the pipes close once the group is gone
            raise
        finally:
            with _GROUPS_LOCK:
                _GROUPS.discard(process.pid)
        return subprocess.CompletedProcess(cmd, process.returncode, out, err)


def _kill_group(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def kill_groups() -> None:
    """Kill every process group run_group() still runs: the service is ending.

    Its own process group isn't theirs, so they would outlive it; after a
    restart inside the container (a save on the settings page) the new
    service would work on the same file next to them.
    """
    with _GROUPS_LOCK:
        _ending.set()
        groups = list(_GROUPS)
    for pid in groups:
        _kill_group(pid)


def drop_pages(src: Path, page_indices: set[int], dst: Path) -> None:
    """`src` without the given 0-based pages, at `dst`; everything else about the file stays."""
    tmp = dst.with_name(dst.name + ".tmp")
    with pikepdf.open(src) as pdf:
        for index in sorted(page_indices, reverse=True):
            del pdf.pages[index]
        pdf.save(tmp)
    tmp.replace(dst)


def write_document(src: Path, page_indices: list[int], dst: Path, title: str, subject: str, *, whole: bool = False) -> None:
    """Copy the given 0-based pages of `src` into a new PDF at `dst`.

    `whole`: these pages are all of the document, so the files inside `src`
    (the XML of an e-invoice) belong to it as well.
    """
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".tmp")
    with pikepdf.open(src) as pdf:
        out = pikepdf.new()
        for index in page_indices:
            out.pages.append(pdf.pages[index])
        if whole:
            embedded.carry(pdf, out)
        with out.open_metadata(set_pikepdf_as_editor=False) as meta:
            meta["dc:title"] = title
            if subject:
                meta["dc:description"] = subject
        out.docinfo["/Title"] = title
        if subject:
            out.docinfo["/Subject"] = subject
        out.save(tmp)
    tmp.replace(dst)
