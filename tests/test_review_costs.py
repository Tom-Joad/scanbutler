"""Paid answers that were thrown away or asked for twice: batches and the fill run."""

from __future__ import annotations

import json

import httpx
import pytest

from scanbutler import backfill, fill
from scanbutler.backfill import Selection
from scanbutler.fill import RunChoice
from scanbutler.mistral import MistralClient
from scanbutler.ocr import BATCH_STATE
from scanbutler.paperless import PaperlessUnavailable
from scanbutler.provider import ApiError

from .conftest import FakeBackend
from .fake_claude import FakeClaude, client
from .test_backfill import PROGRESS, env, fill_in, fresh_cache, stock  # noqa: F401 - fixtures
from .test_fill import ANSWER
from .test_ocr_batch import TEXTS, ocr
from .test_paperless import client_with

BOTH = Selection(ids=((1, 2),))


def outage_after(paperless, writes):
    """Paperless goes away once `writes` documents are written."""
    update = paperless.update_document

    def update_document(document_id, fields):
        if len(paperless.patches) >= writes and not paperless.up:
            raise PaperlessUnavailable("ConnectError: connection refused")
        update(document_id, fields)

    paperless.up = False
    paperless.update_document = update_document
    paperless.reachable = lambda: paperless.up


@pytest.mark.parametrize("writes", [0, 1])
def test_paid_answers_wait_for_paperless(env, counted, writes):  # noqa: F811
    settings = env()
    paperless, fake = stock(), FakeClaude()
    fake.chat_answer = ANSWER
    outage_after(paperless, writes)
    choice = RunChoice(progress_tag=PROGRESS)

    with pytest.raises(PaperlessUnavailable, match="batch"):
        fill_in(settings, paperless, fake, choice, BOTH)

    assert fake.deleted == []  # its answers can be fetched again
    state = backfill.pending(backfill.state_path(settings.work_dir, "paperless"))
    assert state["documents"] == [1, 2][writes:]
    before = counted()

    paperless.up = True
    assert fill_in(settings, paperless, fake, choice, BOTH) == {"filled": 2 - writes}
    assert len(fake.batches) == 1 and fake.deleted == ["msgbatch_0"]  # nothing paid for twice
    assert [d for d, _ in paperless.patches] == [1, 2]
    assert counted() == before  # nor counted twice


def test_one_document_paperless_fails_on_doesnt_hold_up_the_run(env):  # noqa: F811
    settings = env()
    paperless, fake = stock(), FakeClaude()
    fake.chat_answer = ANSWER
    update = paperless.update_document

    def update_document(document_id, fields):
        if document_id == 1:
            raise PaperlessUnavailable("HTTP 500: server error")
        update(document_id, fields)

    paperless.update_document = update_document
    assert fill_in(settings, paperless, fake, RunChoice(progress_tag=PROGRESS), BOTH) == {"not written": 1, "filled": 1}
    assert fake.deleted == ["msgbatch_0"]


def test_a_moment_s_outage_costs_no_answer(env):  # noqa: F811
    settings = env()
    paperless, fake = stock(), FakeClaude()
    fake.chat_answer = ANSWER
    paperless.first_patch_error = PaperlessUnavailable("ReadTimeout")
    assert fill_in(settings, paperless, fake, RunChoice(progress_tag=PROGRESS), BOTH) == {"filled": 2}


def test_reachable_tells_an_outage_from_a_refusal():
    def answers(what):
        def handler(request):
            if isinstance(what, Exception):
                raise what
            return httpx.Response(what, json={})

        return client_with(handler).reachable()

    assert answers(200) and answers(403) and answers(404)
    assert not answers(502) and not answers(401) and not answers(httpx.ConnectError("refused"))


@pytest.mark.parametrize("near", ["scanbutler backfill", "Scanbutler-Backfills", "scanbutler_backfill"])
def test_a_tag_of_a_similar_name_is_not_the_progress_tag(env, near):  # noqa: F811
    settings = env()
    paperless, fake = stock(), FakeClaude()
    fake.chat_answer = ANSWER
    paperless.lists["tags"].append({"id": 90, "name": near})
    choice = RunChoice(progress_tag=PROGRESS)

    assert fill_in(settings, paperless, fake, choice, BOTH) == {"filled": 2}
    assert all(90 not in doc["tags"] for doc in paperless.docs.values())
    fill._CATALOGS.clear()
    assert fill_in(settings, paperless, fake, choice, BOTH) == {}  # done: not paid for again
    assert len(fake.batches) == 1


def test_the_progress_tag_in_other_letters_is_the_same(env):  # noqa: F811
    settings = env()
    paperless, fake = stock(), FakeClaude()
    fake.chat_answer = ANSWER
    paperless.lists["tags"].append({"id": 90, "name": PROGRESS.upper()})
    fill_in(settings, paperless, fake, RunChoice(progress_tag=PROGRESS), BOTH)
    assert 90 in paperless.docs[1]["tags"] and ("tags", PROGRESS) not in paperless.created


# --- batches -----------------------------------------------------------------


class GoneBackend(FakeBackend):
    """The provider no longer has the job, or only its results."""

    def __init__(self, texts, at="wait_batch", status=404):
        super().__init__(texts)
        self.at, self.status = at, status

    def _gone(self, what):
        if self.at == what:
            raise ApiError("/batch/jobs/job: HTTP 404: not found", "mistral", self.status)

    def wait_batch(self, *args):
        self._gone("wait_batch")
        return super().wait_batch(*args)

    def batch_results(self, job):
        self._gone("batch_results")
        return super().batch_results(job)


@pytest.mark.parametrize("at", ["wait_batch", "batch_results"])
def test_a_batch_that_is_gone_falls_back_to_direct_ocr(tmp_path, at):
    backend = GoneBackend(TEXTS, at)
    assert [p.markdown for p in ocr(tmp_path, backend)] == TEXTS
    assert backend.ocr_calls == 3
    assert "in-job-0" in backend.deleted  # the uploaded scans don't stay behind
    assert not (tmp_path / "ocr" / BATCH_STATE).exists()


def test_another_refusal_of_a_batch_still_fails(tmp_path):
    with pytest.raises(ApiError):
        ocr(tmp_path, GoneBackend(TEXTS, status=400))
    assert (tmp_path / "ocr" / BATCH_STATE).exists()


SEPARATORS = "one\u2028two\u2029three\x85four\x0bfive\x1csix"


def test_line_separators_in_a_text_dont_break_claude_s_results():
    fake = FakeClaude()
    message = {"type": "message", "content": [{"type": "text", "text": SEPARATORS}], "usage": {}}
    line = json.dumps({"custom_id": "a", "result": {"type": "succeeded", "message": message}}, ensure_ascii=False)
    c = client(fake)
    c._http = httpx.Client(base_url="https://api.test/v1", transport=httpx.MockTransport(lambda r: httpx.Response(200, content=f"{line}\r\n{line}\n".encode())))
    assert c.batch_results({"id": "b", "results_url": "x"})["a"]["content"][0]["text"] == SEPARATORS


def test_line_separators_in_a_text_dont_break_mistral_s_results():
    line = json.dumps({"custom_id": "a", "response": {"status_code": 200, "body": {"pages": [{"markdown": SEPARATORS}]}}}, ensure_ascii=False)
    c = MistralClient("key", "https://api.test/v1", "ocr", "llm")
    c._http = httpx.Client(base_url="https://api.test/v1", transport=httpx.MockTransport(lambda r: httpx.Response(200, content=f"{line}\n".encode())))
    assert c.batch_results({"output_file": "f"})["a"]["pages"][0]["markdown"] == SEPARATORS
