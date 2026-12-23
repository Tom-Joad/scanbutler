"""Paperless: an upload whose answer is lost, answers that aren't Paperless's, and duplicate messages."""

from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from scanbutler import fill
from scanbutler.config import Settings
from scanbutler.paperless import PaperlessUnavailable, duplicate_of
from scanbutler.pipeline import LEDGER, UPLOAD
from scanbutler.watcher import InboxWatcher

from .conftest import make_pdf
from .test_fill import ANSWER, TEXT, FillBackend, FillPaperless, objects
from .test_paperless import FakePaperless, client_with, paperless_settings, watcher_for  # noqa: F401 - a fixture

DUPLICATE = "Not consuming a.pdf: It is a duplicate of Letter (#42)."


@pytest.fixture(autouse=True)
def fresh_cache():
    fill._CATALOGS.clear()
    fill._FILL_CLIENTS.clear()


def lose_the_answer(client, error=None):
    """The first upload arrives, but its answer doesn't."""
    upload = client.upload

    def lost_once(*args):
        task = upload(*args)
        if len(client.uploads) == 1:
            client.outcome, client.result = "FAILURE", DUPLICATE
            raise error or PaperlessUnavailable("ReadTimeout: timed out", maybe_received=True)
        return task

    client.upload = lost_once


def filled(settings, monkeypatch, added):
    monkeypatch.setenv("PAPERLESS_TEXT_SOURCE", "mistral")
    monkeypatch.setenv("PAPERLESS_FILL", "title,created,tags,correspondent,document_type")
    settings = Settings.from_env()
    client = FillPaperless(
        tags=objects("Rechnung", "Strom", start=10),
        correspondents=objects("Stadtwerke Beispielstadt", start=20),
        document_types=objects("Rechnung", start=30),
        document={"title": "a", "tags": [], "custom_fields": [], "added": added},
    )
    lose_the_answer(client)
    profile = settings.profile("paperless")
    profile.inbox.mkdir(parents=True)
    make_pdf(profile.inbox / "a.pdf", 1)
    watcher = InboxWatcher(settings, profile, FillBackend([TEXT], ANSWER), threading.Event(), paperless=client)
    watcher.poll_once()
    assert (profile.inbox / "a.pdf").exists() and client.patches == []
    watcher._retry_after = 0
    watcher.poll_once()
    assert client.bodies[0] == client.bodies[1]
    assert (profile.archive / "a.pdf").exists()
    assert not profile.duplicates.exists() and not any(profile.failed.iterdir() if profile.failed.exists() else ())
    ledger = json.loads((settings.work_dir / profile.name / LEDGER).read_text(encoding="utf-8"))
    assert [entry["document"] for entry in ledger.values()] == [42]
    assert not list(settings.work_dir.rglob(UPLOAD))
    return client


def test_an_upload_whose_answer_was_lost_gets_its_text_and_fields(paperless_settings, monkeypatch):  # noqa: F811
    client = filled(paperless_settings, monkeypatch, datetime.now(timezone.utc).isoformat())
    [(document, fields)] = client.patches
    assert document == 42
    assert fields["content"] == TEXT and fields["title"] == ANSWER["title"]


@pytest.mark.parametrize("added", [(datetime.now(timezone.utc) - timedelta(days=3)).isoformat(), None, "yesterday"], ids=["earlier", "none", "no-date"])
def test_a_document_that_was_there_before_the_lost_upload_is_left_alone(paperless_settings, monkeypatch, added):  # noqa: F811
    # The first upload may have been turned away as a duplicate itself: that
    # document may hold what its owner entered.
    client = filled(paperless_settings, monkeypatch, added)
    assert client.patches == [] and client.contents == []


def test_a_crash_while_uploading_is_recovered(paperless_settings):  # noqa: F811
    client = FakePaperless()
    lose_the_answer(client, KeyboardInterrupt())
    watcher, profile, _ = watcher_for(paperless_settings, client)
    client.document = lambda document_id: {"id": document_id, "added": datetime.now(timezone.utc).isoformat()}
    make_pdf(profile.inbox / "a.pdf", 1)
    with pytest.raises(KeyboardInterrupt):
        watcher.poll_once()

    watcher, *_ = watcher_for(paperless_settings, client)
    watcher.poll_once()
    assert (profile.archive / "a.pdf").exists() and not profile.duplicates.exists()


def test_an_upload_that_never_arrived_leaves_no_marker(paperless_settings):  # noqa: F811
    client = FakePaperless(unavailable=True)
    watcher, profile, _ = watcher_for(paperless_settings, client)
    make_pdf(profile.inbox / "a.pdf", 1)
    watcher.poll_once()
    assert not list(paperless_settings.work_dir.rglob(UPLOAD))
    # So a duplicate is one: nobody uploaded it from here.
    client.unavailable = False
    client.outcome, client.result = "FAILURE", DUPLICATE
    watcher._retry_after = 0
    watcher.poll_once()
    assert (profile.duplicates / "a.pdf").exists()


def test_which_failed_uploads_may_have_arrived(tmp_path):
    pdf = tmp_path / "a.pdf"
    make_pdf(pdf, 1)

    def outcome(answer):
        def handler(request):
            if isinstance(answer, Exception):
                raise answer
            return answer

        with pytest.raises(PaperlessUnavailable) as caught:
            client_with(handler).upload(pdf, "a.pdf", [])
        return caught.value.maybe_received

    assert outcome(httpx.ReadTimeout("timed out")) and outcome(httpx.Response(504)) and outcome(httpx.RemoteProtocolError("gone"))
    assert not outcome(httpx.ConnectError("refused")) and not outcome(httpx.ConnectTimeout("no route"))
    assert not outcome(httpx.Response(401))


# --- a login page or redirect in front of Paperless --------------------------

FOREIGN = [
    httpx.Response(302, headers={"location": "https://login.example.com/"}),
    httpx.Response(301, headers={"location": "https://paperless.test/"}),
    httpx.Response(200, html="<html><title>Log in</title></html>"),
]


@pytest.mark.parametrize("answer", FOREIGN, ids=["login", "https", "html"])
def test_a_page_in_front_of_paperless_keeps_the_file_waiting(paperless_settings, answer):  # noqa: F811
    client = client_with(lambda request: answer)
    watcher, profile, _ = watcher_for(paperless_settings, client)
    make_pdf(profile.inbox / "a.pdf", 1)

    watcher.poll_once()

    assert (profile.inbox / "a.pdf").exists()
    assert not profile.failed.exists() or not any(profile.failed.iterdir())
    assert watcher._retry_after


@pytest.mark.parametrize(
    ("answer", "ask"),
    [*[(FOREIGN[2], a) for a in (lambda c: c.document(1), lambda c: c.task("t"), lambda c: c.tags(), lambda c: c.create("tags", "x"))],
     *[(f, lambda c: c.document(1)) for f in FOREIGN[:2]]],
)
def test_every_answer_that_is_not_paperless_s_is_an_outage(answer, ask):
    with pytest.raises(PaperlessUnavailable) as caught:
        ask(client_with(lambda request: answer))
    assert "login.example.com" not in str(caught.value)


def test_a_redirected_change_is_not_taken_as_made():
    with pytest.raises(PaperlessUnavailable):
        client_with(lambda request: FOREIGN[0]).set_content(1, "text")


# --- duplicate messages ------------------------------------------------------


@pytest.mark.parametrize("name", ["duplicate scan.pdf", "Duplicate.pdf", "contract (duplicate) (#5).pdf"])
def test_a_file_name_with_duplicate_in_it_is_no_duplicate(paperless_settings, name):  # noqa: F811
    client = FakePaperless(outcome="FAILURE", result=f"{name}: Not consuming {name}: file type not supported")
    watcher, profile, _ = watcher_for(paperless_settings, client)
    make_pdf(profile.inbox / name, 1)

    watcher.poll_once()

    assert "not supported" in (profile.failed / f"{name}.error.txt").read_text(encoding="utf-8")
    assert not profile.duplicates.exists()


def test_a_real_duplicate_of_such_a_file_is_still_one():
    name = "duplicate (#5).pdf"
    assert duplicate_of(f"{name}: Not consuming {name}: It is a duplicate of duplicate (#5) (#12).", name) == 12
    assert duplicate_of("Not consuming duplicate.pdf: It is a duplicate of Bill (#7) (#12). Note: in the trash.", "duplicate.pdf") == 12
    assert duplicate_of("Duplicate file", "duplicate.pdf") is None
