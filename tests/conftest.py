from __future__ import annotations

import io
import json
import logging
import time
from types import SimpleNamespace

import pikepdf
import pytest
from PIL import Image, ImageDraw

from scanbutler import keycheck
from scanbutler.config import Settings


def make_pdf(path, pages: int) -> None:
    pdf = pikepdf.new()
    for i in range(pages):
        pdf.add_blank_page(page_size=(595, 842))
        # Lets the fake OCR know which stack page it is looking at, whatever
        # chunk or call order the page arrives in.
        pdf.pages[i].obj[pikepdf.Name("/TestIndex")] = i
    pdf.save(path)


def broken_copy(src, dst, **_):
    """A shutil.copyfile that dies halfway, like on a full disk."""
    with open(src, "rb") as source, open(dst, "wb") as target:
        target.write(source.read(100))
    raise OSError(28, "No space left on device")


def make_scan(path, *written: bool) -> None:
    """A scanned PDF, one image per page: lines of text where `written`, empty paper otherwise."""
    images = []
    for has_text in written:
        image = Image.new("L", (850, 1100), 250)
        if has_text:
            for row in range(20):
                # Solid bars stand in for lines of text at the coarse 50 dpi render.
                ImageDraw.Draw(image).rectangle((80, 80 + row * 45, 760, 92 + row * 45), fill=0)
        images.append(image)
    images[0].save(path, save_all=True, append_images=images[1:], resolution=100)


class FakeBackend:
    """Stands in for Mistral.

    OCR returns `texts[i]` for stack page i, directly or through a fake batch
    job. Batch requests whose custom_id is in `fail_batch` come back failed.
    A page whose text starts with "LETTER" is a new document; the title is
    the first line of a document's text.
    """

    ocr_model = "fake-ocr"

    def __init__(self, texts: list[str], fail_batch: set[str] | None = None):
        self.texts = texts
        self.fail_batch = fail_batch or set()
        self.ocr_calls = 0
        self.jobs: dict[str, list] = {}
        self.deleted: list[str] = []
        self.chat_calls: list[str] = []

    def ocr_pdf(self, pdf_bytes: bytes) -> list[dict]:
        self.ocr_calls += 1
        return self._ocr(pdf_bytes)

    def _ocr(self, pdf_bytes: bytes) -> list[dict]:
        with pikepdf.open(io.BytesIO(pdf_bytes)) as pdf:
            indices = [int(page.obj["/TestIndex"]) for page in pdf.pages]
        return [
            {"index": i, "markdown": self.texts[n], "header": "", "footer": "", "images": []}
            for i, n in enumerate(indices)
        ]

    def ocr_body(self, pdf_bytes: bytes) -> dict:
        return {"pdf": pdf_bytes}

    @staticmethod
    def ocr_pages(result: dict) -> list[dict]:
        return result["pages"]

    def submit_batch(self, endpoint: str, model: str, lines: list, on_uploaded=None) -> dict:
        job = f"job-{len(self.jobs)}"
        self.jobs[job] = lines
        if on_uploaded:
            on_uploaded(f"in-{job}")
        return {"job": job, "input_file": f"in-{job}"}

    def wait_batch(self, job_id: str, poll_seconds: float, max_wait_seconds: float) -> dict:
        return {"id": job_id, "status": "SUCCESS", "output_file": f"out-{job_id}", "error_file": None}

    def batch_results(self, job: dict) -> dict:
        return {
            cid: {"pages": self._ocr(body["pdf"])}
            for cid, body in self.jobs[job["id"]]
            if cid not in self.fail_batch
        }

    def delete_files(self, file_ids: list) -> None:
        self.deleted.extend(f for f in file_ids if f)

    def chat_json(self, system: str, user: str, schema: dict, name: str) -> dict:
        self.chat_calls.append(name)
        if name == "page_boundaries":
            items = json.loads(user)
            return {
                "pages": [
                    {
                        "page": item["page"],
                        "starts_new_document": item["text"].startswith("LETTER"),
                        "confidence": 0.5 if "unsure" in item["text"] else 0.95,
                        "reason": "fake",
                    }
                    for item in items
                ]
            }
        first_line = user.split("---\n", 1)[1].splitlines()[0]
        title = first_line.removeprefix("LETTER").removesuffix("dated").strip()
        return {"title": title, "date": "2026-09-30" if "dated" in user else None, "issuer": None, "summary": "fake"}


@pytest.fixture
def settings(tmp_path, monkeypatch) -> Settings:
    env = {
        "MISTRAL_API_KEY": "test-key",
        "DATA_DIR": str(tmp_path / "data"),
        # Explicit: inside the image /config exists and would be shared by all tests.
        "WORK_DIR": str(tmp_path / "data" / "work"),
        "OCR_CHUNK_PAGES": "3",
        "OCR_CONCURRENCY": "1",
        "LLM_CONCURRENCY": "1",
        "BOUNDARY_WINDOW": "4",
        "BOUNDARY_STEP": "2",
        "OCRMYPDF_ENABLED": "false",
        "STABLE_SECONDS": "0",
        # Test PDFs are truly blank pages; blankness comes from FakeBackend text.
        "BLANK_MAX_INK_PERCENT": "0",
        # run_all() would start the HTTP server; tests/test_web.py tests it.
        "WEB_UI_ENABLED": "false",
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return Settings.from_env()


@pytest.fixture(autouse=True)
def no_key_check(monkeypatch):
    """`main(["run"])` checks the API keys over the network; tests never reach the real services.

    tests/test_keycheck.py tests the check itself against a fake.
    """
    monkeypatch.setattr(
        "scanbutler.__main__.keycheck", SimpleNamespace(at_start=lambda settings, clients: {}, clients=keycheck.clients)
    )


@pytest.fixture(autouse=True)
def restore_logging():
    """main() and logging_setup.configure() replace the root handlers and level; put them back."""
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    yield
    root.handlers[:] = handlers
    root.setLevel(level)


@pytest.fixture
def time_zone():
    """`time_zone("Europe/Berlin")` switches TZ; the original zone is back after the test.

    monkeypatch alone is not enough: it restores TZ only at its own teardown,
    after a tzset() in the test's finally block has already run.
    """
    with pytest.MonkeyPatch.context() as patch:

        def use(name: str) -> None:
            patch.setenv("TZ", name)
            time.tzset()

        yield use
    time.tzset()


@pytest.fixture(autouse=True)
def no_usage_counting():
    """main() points the usage counts at its WORK_DIR; no test leaves them counting for the next."""
    from scanbutler import usage

    usage.configure(None)
    yield
    usage.configure(None)


@pytest.fixture
def counted(tmp_path):
    """Count usage into a file of this test; returns a function giving this month's counts."""
    from scanbutler import usage

    usage.configure(tmp_path / "usage.json")
    return lambda: usage.report()["month"]


@pytest.fixture(autouse=True)
def ocr_runs_allowed():
    """main(["run"]) refuses new OCR runs as the process ends; in the tests the process goes on."""
    from scanbutler import pdfops

    pdfops._ending.clear()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    """Captured output may hold a file name that is no UTF-8; pytest-xdist can't send that to its main process."""
    report = yield
    report.sections = [(title, text.encode("utf-8", "backslashreplace").decode()) for title, text in report.sections]
    return report
