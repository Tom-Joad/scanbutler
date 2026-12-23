"""Documents sent over HTTP, by the web interface's upload page or an API program.

The file is the raw request body. It is streamed into a folder of its own
below WORK_DIR/tmp, images become a PDF, and only a complete document reaches
the target's inbox: an upload that is cut off leaves nothing behind.
"""

from __future__ import annotations

import asyncio
import errno
import logging
import re
import shutil
import tempfile
from contextlib import ExitStack
from pathlib import Path

import pikepdf
from fastapi import HTTPException, Request
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from .. import images
from ..config import Settings
from .deliver import active_targets, deliver
from .model import TARGETS

log = logging.getLogger(__name__)

LABELS = {"paperless": "Paperless", "paperless-2": "Paperless 2", "scanner": "Scan"}
# Images one combined document may be made of.
MAX_PARTS = 100
# File types by their first bytes; everything else is refused.
_MAGIC = [
    (b"%PDF-", "pdf"),
    (b"\xff\xd8\xff", "jpg"),
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"II*\x00", "tif"),
    (b"MM\x00*", "tif"),
]
_HEIF_BRANDS = (b"heic", b"heix", b"heim", b"heis", b"hevc", b"hevx", b"mif1", b"msf1")
# What a full disk or a used-up quota answers.
_FULL = (errno.ENOSPC, errno.EDQUOT)
_EXTENSION = re.compile(r"\.(pdf|jpe?g|png|tiff?|webp)$", re.IGNORECASE)


def sniff(head: bytes) -> str | None:
    for magic, kind in _MAGIC:
        if head.startswith(magic):
            return kind
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    return None


def kind_of(path: Path) -> str:
    """The received file's type; refused with a 415 when Documentbutler can't read it."""
    with path.open("rb") as handle:
        head = handle.read(16)
    kind = sniff(head)
    if kind is None:
        if head[4:8] == b"ftyp" and head[8:12] in _HEIF_BRANDS:
            raise HTTPException(415, "HEIC photos can't be read; send the photo as JPEG (on an iPhone: Settings, Camera, Formats, Most Compatible)")
        raise HTTPException(415, "send a PDF, JPEG, PNG, TIFF or WebP file")
    return kind


async def receive(request: Request, path: Path, limit_mb: int) -> int:
    """Stream the request body into `path`, refused with a 413 once it is over the limit; returns its size.

    The caller removes `path`, also after an error. Called after the login or
    token was checked: nobody else's body is ever read.
    """
    limit = limit_mb * 2**20
    declared = request.headers.get("content-length")
    if declared is not None:
        if not declared.isdigit():
            raise HTTPException(400, "invalid Content-Length")
        if int(declared) > limit:
            raise HTTPException(413, f"the file is larger than {limit_mb} MB")
    size = 0
    # File work runs in a thread: a slow disk must not hold up the event
    # loop, and with it every other request.
    out = await run_in_threadpool(path.open, "wb")
    try:
        async for chunk in request.stream():
            size += len(chunk)
            if size > limit:
                raise HTTPException(413, f"the file is larger than {limit_mb} MB")
            await run_in_threadpool(out.write, chunk)
    finally:
        await run_in_threadpool(out.close)
    return size


def check_image(path: Path) -> None:
    """Refuse an image that is too big to convert or that Pillow can't open."""
    try:
        images.check(path)
    except images.ImageRefused as exc:
        raise HTTPException(413, str(exc)) from None
    except Exception:  # noqa: BLE001 - not an image Pillow can read
        raise HTTPException(422, "the file is not a readable image") from None


def _split(source: Path, sizes: list[int]) -> list[Path]:
    """The images of a combined upload, which arrive one after the other in one body."""
    if sum(sizes) != source.stat().st_size:
        raise HTTPException(422, "the sizes in 'parts' don't add up to the size of the upload")
    paths = []
    with source.open("rb") as handle:
        for number, size in enumerate(sizes):
            path = source.with_name(f"part-{number}")
            paths.append(path)
            with path.open("wb") as out:
                while size:
                    chunk = handle.read(min(size, 2**20))
                    out.write(chunk)
                    size -= len(chunk)
    return paths


def _image_pdf(source: Path) -> Path:
    check_image(source)
    pdf = source.with_name(source.name + ".pdf")
    try:
        images.to_pdf(source, pdf)
    except Exception as exc:
        if isinstance(exc, OSError) and exc.errno is not None:
            raise  # the disk, not the image; Pillow's own OSErrors carry no number
        raise HTTPException(422, "the image is damaged and can't be converted") from None
    return pdf


def _to_document(source: Path, sizes: list[int]) -> Path:
    """The PDF to deliver: the upload itself, or one made from its image(s)."""
    if not sizes:
        return source if kind_of(source) == "pdf" else _image_pdf(source)
    parts = _split(source, sizes)
    pdfs = []
    for number, part in enumerate(parts, start=1):
        try:
            if kind_of(part) == "pdf":
                raise HTTPException(422, "only images can be combined into one document")
            pdfs.append(_image_pdf(part))
        except HTTPException as exc:
            raise HTTPException(exc.status_code, f"file {number} of {len(parts)}: {exc.detail}") from None
    document = source.with_name("combined.pdf")
    # pikepdf copies pages lazily: every part stays open until the save.
    with ExitStack() as stack, pikepdf.new() as merged:
        for pdf in pdfs:
            merged.pages.extend(stack.enter_context(pikepdf.open(pdf)).pages)
        merged.save(document)
    return document


def document_name(filename: str) -> str:
    """The PDF's name from the uploaded file's: no folders, no image extension. deliver() makes it safe."""
    name = Path(filename.replace("\\", "/")).name.strip()
    return f"{_EXTENSION.sub('', name) or 'Document'}.pdf"


def _part_sizes(parts: str) -> list[int]:
    if not parts:
        return []
    numbers = parts.split(",")
    if len(numbers) > MAX_PARTS:
        raise HTTPException(422, f"at most {MAX_PARTS} images can be combined")
    if not all(re.fullmatch(r"[1-9][0-9]{0,11}", number) for number in numbers):
        raise HTTPException(422, "'parts' takes the images' sizes in bytes, separated by commas")
    return [int(number) for number in numbers]


def check_target(settings: Settings, target: str) -> None:
    """Refuse a target that doesn't exist (422) or is switched off (409)."""
    if target not in TARGETS:
        raise HTTPException(422, f"unknown target; use one of: {', '.join(TARGETS)}")
    if target not in active_targets(settings):
        raise HTTPException(409, f"the input {target} is not switched on")


class Uploads:
    """Takes uploads for one server; converts one image upload at a time, since a big photo needs a lot of memory."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._converting = asyncio.Semaphore(1)

    async def accept(self, request: Request, target: str, filename: str, parts: str = "") -> dict:
        """Receive the body and deliver it; returns the target and the name the document got there."""
        check_target(self.settings, target)
        sizes = _part_sizes(parts)
        folder = None
        try:
            folder = Path(await run_in_threadpool(self._folder))
            source = folder / "upload"
            size = await receive(request, source, self.settings.api_max_upload_mb)
            if not size:
                raise HTTPException(422, "the file is empty")
            async with self._converting:
                document = await run_in_threadpool(_to_document, source, sizes)
            path = await run_in_threadpool(deliver, self.settings, target, document_name(filename), document)
        except ClientDisconnect:
            log.info("upload cut off", extra={"target": target})
            raise HTTPException(400, "the upload was cut off") from None
        except OSError as exc:
            log.error("upload not stored", extra={"target": target, "error": f"{type(exc).__name__}: {exc.strerror}"})
            if exc.errno in _FULL:
                raise HTTPException(507, "not stored: the disk is full") from None
            raise HTTPException(503, "not stored: the folder can't be written; see the log") from None
        finally:
            if folder is not None:
                await run_in_threadpool(shutil.rmtree, folder, ignore_errors=True)
        log.info("upload stored", extra={"target": target, "bytes": size, "images": len(sizes) or None})
        return {"target": target, "name": path.name}

    def _folder(self) -> str:
        # Below WORK_DIR/tmp, where the cleanup removes what a crash leaves.
        root = self.settings.work_dir / "tmp"
        root.mkdir(parents=True, exist_ok=True)
        return tempfile.mkdtemp(prefix="upload-", dir=root)
