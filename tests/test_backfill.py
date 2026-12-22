"""Filling in documents already in Paperless: `scanbutler fill --apply` and `--retag`."""

from __future__ import annotations

import json

import httpx
import pytest

from scanbutler import backfill, fill
from scanbutler.backfill import Run, Selection, parse_ids
from scanbutler.config import Settings
from scanbutler.fill import Filler, RunChoice
from scanbutler.paperless import PaperlessUnavailable
from scanbutler.provider import ApiError, ApiUnavailable

from .fake_claude import FakeClaude, client
from .test_fill import ANSWER, TEXT, FillPaperless, _Closing, objects

PROGRESS = "scanbutler-backfill"


class StockPaperless(FillPaperless):
    """A Paperless with documents to list, read, change and retag."""

    def __init__(self, docs, **kwargs):
        super().__init__(
            tags=objects("Rechnung", "Strom", "Versicherung", "ai-processed", start=10),
            correspondents=objects("Stadtwerke Beispielstadt", "Müller", start=20),
            document_types=objects("Rechnung", "Vertrag", start=30),
            **kwargs,
        )
        self.docs = {doc["id"]: {"custom_fields": [], "tags": [], **doc} for doc in docs}
        self.listed: list[dict] = []
        self.handed = 0
        self.retagged: list[tuple[list[int], list[int], list[int]]] = []

    def reachable(self):
        return True

    def documents(self, params=None):
        params = params or {}
        self.listed.append(dict(params))
        docs = sorted(self.docs.values(), key=lambda d: d["id"])
        if "tags__id__all" in params:
            docs = [d for d in docs if params["tags__id__all"] in d["tags"]]
        return [dict(d) for d in docs]

    def documents_iter(self, params=None):
        # Lazy like the real one: `handed` counts what the caller took.
        params = params or {}
        wanted = {int(i) for i in params["id__in"].split(",")} if "id__in" in params else None
        for doc in self.documents({k: v for k, v in params.items() if k != "id__in"}):
            if wanted is None or doc["id"] in wanted:
                self.handed += 1
                yield doc

    def document(self, document_id):
        return dict(self.docs[document_id])

    def update_document(self, document_id, fields):
        super().update_document(document_id, fields)
        self.docs[document_id].update(fields)

    def modify_tags(self, document_ids, add, remove):
        self.retagged.append((list(document_ids), list(add), list(remove)))
        for doc_id in document_ids:
            tags = [t for t in self.docs[doc_id]["tags"] if t not in remove]
            self.docs[doc_id]["tags"] = list(dict.fromkeys([*tags, *add]))


@pytest.fixture
def env(settings, monkeypatch):
    def make(**more):
        base = {
            "PAPERLESS_URL": "http://paperless.test:8000",
            "PAPERLESS_TOKEN": "input-token",
            "PAPERLESS_TEXT_SOURCE": "mistral",
            "PAPERLESS_FILL": "title,created,tags,correspondent,document_type",
        }
        for key, value in {**base, **more}.items():
            monkeypatch.setenv(key, value)
        return Settings.from_env()

    return make


@pytest.fixture(autouse=True)
def fresh_cache():
    fill._CATALOGS.clear()
    fill._FILL_CLIENTS.clear()
    yield
    fill._CATALOGS.clear()
    fill._FILL_CLIENTS.clear()


def stock():
    return StockPaperless(
        [
            # Still named after its file and without a correspondent: all of it is empty.
            {"id": 1, "title": "scan_0001", "original_file_name": "scan_0001.pdf", "content": TEXT, "tags": [12],
             "created": "2026-03-04", "added": "2026-03-05"},
            # Named and filed by hand already.
            {"id": 2, "title": "Mein Titel", "original_file_name": "x.pdf", "content": TEXT, "tags": [],
             "correspondent": 21, "created": "2025-01-01", "added": "2025-01-02"},
            # Nothing to read.
            {"id": 3, "title": "foto", "original_file_name": "foto.pdf", "content": "", "tags": [],
             "created": "2024-01-01", "added": "2024-01-02"},
        ]
    )


def make_run(settings, paperless, fake, choice):
    filler = Filler(settings, settings.profile("paperless"), paperless)
    return Run(filler, client(fake), choice, backfill.state_path(settings.work_dir, "paperless"))


def fill_in(settings, paperless, fake, choice, selection):
    run = make_run(settings, paperless, fake, choice)
    return run.run(backfill.select(run.filler, run.filler.catalog(), selection, choice), 0, 60)


def test_only_empty_fills_what_is_missing_and_marks_progress(env):
    settings = env()
    paperless, fake = stock(), FakeClaude()
    fake.chat_answer = ANSWER
    counts = fill_in(settings, paperless, fake, RunChoice(only_empty=True, progress_tag=PROGRESS), Selection(ids=((1, 10),)))

    assert counts == {"filled": 2, "unfilled": 1}
    [batch] = fake.batches.values()
    assert [r["custom_id"] for r in batch["requests"]] == ["doc-1", "doc-2"]  # 3 has no text: no request
    assert batch["requests"][0]["params"]["system"][0]["cache_control"]["ttl"] == "1h"
    patches = dict(paperless.patches)
    progress = next(o["id"] for o in paperless.lists["tags"] if o["name"] == PROGRESS)
    unfilled = next(o["id"] for o in paperless.lists["tags"] if o["name"] == "scanbutler-unfilled")
    # 1: everything empty is filled; the date is always taken as set.
    assert patches[1]["title"] == "Stromrechnung März" and patches[1]["correspondent"] == 20
    assert patches[1]["document_type"] == 30 and "created" not in patches[1]
    assert paperless.docs[1]["tags"] == [12, 10, 11, progress]  # the progress tag, not the marker
    # 2: the hand-made title and correspondent stay.
    assert "title" not in patches[2] and "correspondent" not in patches[2]
    assert patches[2]["document_type"] == 30
    assert 3 not in patches and paperless.docs[3]["tags"] == [unfilled]
    assert fake.deleted == ["msgbatch_0"]
    assert not backfill.state_path(settings.work_dir, "paperless").exists()

    # Another run: done and unfilled documents are left out, nothing is paid for.
    assert fill_in(settings, paperless, fake, RunChoice(only_empty=True, progress_tag=PROGRESS), Selection(ids=((1, 10),))) == {}
    assert paperless.listed[-1]["tags__id__none"]
    assert len(fake.batches) == 1


def test_overwrite_with_a_field_choice_replaces_only_that_field(env):
    settings = env()
    paperless, fake = stock(), FakeClaude()
    fake.chat_answer = ANSWER

    fill_in(settings, paperless, fake, RunChoice(fields=frozenset({"title"}), progress_tag=PROGRESS), Selection(ids=((2, 2),)))

    [(document, fields)] = paperless.patches
    assert document == 2 and fields["title"] == "Stromrechnung März"
    assert set(fields) == {"title"}


def test_an_unanswered_document_is_left_for_the_next_run(env):
    settings = env()
    paperless, fake = stock(), FakeClaude()
    fake.chat_answer = ANSWER
    fake.errored = {"doc-1"}

    counts = fill_in(settings, paperless, fake, RunChoice(progress_tag=PROGRESS), Selection(ids=((1, 2),)))

    assert counts == {"filled": 1, "not answered": 1}
    assert [d for d, _ in paperless.patches] == [2]
    fake.errored = set()
    assert fill_in(settings, paperless, fake, RunChoice(progress_tag=PROGRESS), Selection(ids=((1, 2),))) == {"filled": 1}


def test_a_failed_write_is_counted_and_left_untagged(env):
    settings = env()
    paperless, fake = stock(), FakeClaude()
    fake.chat_answer = ANSWER
    paperless.patch_error = PaperlessUnavailable("HTTP 503")

    counts = fill_in(settings, paperless, fake, RunChoice(progress_tag=PROGRESS), Selection(ids=((1, 2),)))

    assert counts == {"not written": 2}
    assert paperless.docs[1]["tags"] == [12] and paperless.docs[2]["tags"] == []


def test_a_stopped_run_picks_up_its_batch_with_its_own_choice(env):
    settings = env()
    paperless, fake = stock(), FakeClaude()
    fake.chat_answer = ANSWER
    first = make_run(settings, paperless, fake, RunChoice(fields=frozenset({"title"}), progress_tag=PROGRESS))
    state = first._submit([paperless.document(2)], first.filler.catalog())  # stopped before the results
    assert json.loads(backfill.state_path(settings.work_dir, "paperless").read_text())["batch"] == state["batch"]

    # Started again with other choices: the stopped batch is finished as it
    # was sent, the rest with the new choice.
    counts = fill_in(settings, paperless, fake, RunChoice(only_empty=True, progress_tag="other"), Selection(ids=((1, 2),)))

    assert counts == {"filled": 2}
    assert len(fake.batches) == 2
    patches = dict(paperless.patches)
    assert set(patches[2]) == {"title"}
    assert {"title", "correspondent", "document_type"} <= set(patches[1]) and "created" not in patches[1]
    other = next(o["id"] for o in paperless.lists["tags"] if o["name"] == "other")
    assert other in paperless.docs[1]["tags"] and other not in paperless.docs[2]["tags"]
    assert not backfill.state_path(settings.work_dir, "paperless").exists()


def test_abandon_cancels_the_batch_and_forgets_it(env):
    settings = env()
    paperless, fake = stock(), FakeClaude()
    run = make_run(settings, paperless, fake, RunChoice(progress_tag=PROGRESS))
    run._submit([paperless.document(1)], run.filler.catalog())

    assert run.abandon() is True
    assert "POST /messages/batches/msgbatch_0/cancel" in fake.calls
    assert fake.deleted == ["msgbatch_0"]
    assert run.pending() is None and run.abandon() is False


class CancellingClaude(FakeClaude):
    """Anthropic refuses to delete a batch while it is still cancelling."""

    def __init__(self):
        super().__init__()
        self.cancelling: set[str] = set()

    def __call__(self, request):
        batch_id = request.url.path.rsplit("/", 1)[-1]
        if request.method == "DELETE" and batch_id in self.cancelling:
            self.calls.append(f"DELETE {request.url.path}")
            return httpx.Response(400, json={"type": "error", "error": {"type": "invalid_request_error", "message": "cancelling"}})
        response = super().__call__(request)
        if request.url.path.endswith("/cancel"):
            self.cancelling.add(request.url.path.split("/")[-2])
        return response


def test_an_abandoned_batch_is_deleted_once_it_has_stopped_cancelling(env):
    settings = env()
    paperless, fake = stock(), CancellingClaude()
    run = make_run(settings, paperless, fake, RunChoice(progress_tag=PROGRESS))
    run._submit([paperless.document(1)], run.filler.catalog())
    waiting = backfill.delete_path(run.state_path)

    assert run.abandon() is True
    assert run.pending() is None and fake.deleted == []
    assert list(json.loads(waiting.read_text())) == ["msgbatch_0"]

    # Still cancelling at the next run: kept.
    run.run([], 0, 60)
    assert list(json.loads(waiting.read_text())) == ["msgbatch_0"]
    # Done cancelling: deleted, and the list is gone.
    fake.cancelling.clear()
    run.run([], 0, 60)
    assert fake.deleted == ["msgbatch_0"] and not waiting.exists()


def test_a_batch_anthropic_no_longer_has_is_forgotten(env):
    settings = env()
    run = make_run(settings, stock(), FakeClaude(), RunChoice(progress_tag=PROGRESS))
    waiting = backfill.delete_path(run.state_path)
    waiting.parent.mkdir(parents=True, exist_ok=True)
    waiting.write_text(json.dumps({"msgbatch_gone": "2026-12-01T00:00:00Z"}))

    assert run.abandon() is False
    assert not waiting.exists()


def test_a_batch_whose_id_cannot_be_kept_is_cancelled_and_deleted(env, monkeypatch):
    settings = env()
    paperless, fake = stock(), FakeClaude()
    run = make_run(settings, paperless, fake, RunChoice(progress_tag=PROGRESS))
    saves = []

    def save(state):
        saves.append(state)
        if state["batch"]:
            raise OSError(28, "No space left on device")
        run.state_path.parent.mkdir(parents=True, exist_ok=True)
        backfill.write_json(run.state_path, state)

    monkeypatch.setattr(run, "_save", save)
    with pytest.raises(OSError):
        run._submit([paperless.document(1)], run.filler.catalog())

    assert saves[0]["batch"] is None and saves[0]["documents"] == [1]  # kept before sending
    assert "POST /messages/batches/msgbatch_0/cancel" in fake.calls
    assert fake.deleted == ["msgbatch_0"]
    assert not run.state_path.exists() and run.pending() is None


def test_a_run_that_ended_while_sending_is_reported_by_the_next(env, monkeypatch, caplog):
    settings = env()
    paperless, fake = stock(), FakeClaude()
    run = make_run(settings, paperless, fake, RunChoice(progress_tag=PROGRESS))

    def lost(*args, **kwargs):
        raise ApiUnavailable("transport error after sending")  # it may have reached Anthropic

    monkeypatch.setattr(run.claude, "submit_batch", lost)
    with pytest.raises(ApiUnavailable):
        run._submit([paperless.document(1)], run.filler.catalog())
    # Not a stopped batch the page could offer, and not an unreadable state.
    with caplog.at_level("WARNING"):
        assert backfill.pending(run.state_path) is None
    assert "unreadable" not in caplog.text

    monkeypatch.undo()
    with caplog.at_level("WARNING"):
        make_run(settings, paperless, fake, RunChoice(progress_tag=PROGRESS)).run([], 0, 60)
    assert "sent without its id being kept" in caplog.text
    assert not run.state_path.exists()


def _batch_creation_answers(run, fake, monkeypatch, answer):
    """Batch creation answers with `answer` (a response, or an exception to raise) every time."""
    monkeypatch.setattr("scanbutler.provider.ApiClient._back_off", lambda *a, **k: None)

    def handler(request: httpx.Request) -> httpx.Response:
        if f"{request.method} {request.url.path}" == "POST /v1/messages/batches":
            if isinstance(answer, Exception):
                raise answer
            return answer
        return fake(request)

    run.claude._http = httpx.Client(base_url="https://api.test/v1", transport=httpx.MockTransport(handler))


def _error(code: int, kind: str = "api_error", message: str = "upstream") -> httpx.Response:
    return httpx.Response(code, json={"type": "error", "error": {"type": kind, "message": message}})


@pytest.mark.parametrize(
    "answer",
    [
        _error(400, "invalid_request_error", "bad request"),
        _error(400, "invalid_request_error", "Your credit balance is too low"),  # spending limit
        _error(429, "rate_limit_error"),  # still limited after every attempt
        _error(529, "overloaded_error"),
        httpx.ConnectError("refused"),  # never sent
    ],
    ids=["400", "limit", "429", "529", "connect"],
)
def test_a_batch_anthropic_turned_away_leaves_nothing_behind(env, monkeypatch, answer):
    settings = env()
    paperless, fake = stock(), FakeClaude()
    run = make_run(settings, paperless, fake, RunChoice(progress_tag=PROGRESS))
    _batch_creation_answers(run, fake, monkeypatch, answer)

    with pytest.raises(ApiError):
        run._submit([paperless.document(1)], run.filler.catalog())
    assert not run.state_path.exists()
    assert not fake.batches


@pytest.mark.parametrize(
    "answer",
    [_error(500), _error(502), _error(503), _error(504), httpx.ReadTimeout("no answer")],
    ids=["500", "502", "503", "504", "read-timeout"],
)
def test_a_batch_that_may_have_been_made_keeps_its_marker(env, monkeypatch, answer):
    settings = env()
    paperless, fake = stock(), FakeClaude()
    run = make_run(settings, paperless, fake, RunChoice(progress_tag=PROGRESS))
    _batch_creation_answers(run, fake, monkeypatch, answer)

    with pytest.raises(ApiUnavailable):
        run._submit([paperless.document(1)], run.filler.catalog())
    # A gateway may have answered after Anthropic made the batch: the next run says so.
    assert "submitting" in json.loads(run.state_path.read_text())


def test_selection_by_tag_dates_and_limit(env):
    settings = env()
    paperless = stock()
    filler = Filler(settings, settings.profile("paperless"), paperless)
    catalog = filler.catalog()
    choice = RunChoice(progress_tag=PROGRESS)

    assert [d["id"] for d in backfill.select(filler, catalog, Selection(tag="versicherung"), choice)] == [1]
    assert paperless.listed[-1]["tags__id__all"] == 12
    assert [d["id"] for d in backfill.select(filler, catalog, Selection(created_from="2025-01-01"), choice)] == [1, 2]
    assert [d["id"] for d in backfill.select(filler, catalog, Selection(added_to="2025-12-31"), choice)] == [2, 3]
    assert [d["id"] for d in backfill.select(filler, catalog, Selection(ids=((1, 3),), limit=2), choice)] == [1, 2]
    with pytest.raises(ValueError, match="no tag named"):
        backfill.select(filler, catalog, Selection(tag="Nichtda"), choice)


def test_selection_goes_to_paperless_as_filters(env):
    settings = env()
    paperless = stock()
    filler = Filler(settings, settings.profile("paperless"), paperless)
    catalog = filler.catalog()
    choice = RunChoice(progress_tag=PROGRESS)

    selection = Selection(ids=((3, 3), (1, 2)), created_from="2025-01-01", created_to="2025-12-31",
                          added_from="2025-01-01", added_to="2025-01-31")
    assert [d["id"] for d in backfill.select(filler, catalog, selection, choice)] == [2]
    params = paperless.listed[-1]
    assert params["ordering"] == "id"
    assert params["created__gte"] == "2025-01-01" and params["created__lt"] == "2026-01-01"  # the last day included
    assert params["added__date__gte"] == "2025-01-01" and params["added__date__lte"] == "2025-01-31"


def test_selection_sends_short_id_lists_and_stops_at_the_limit(env):
    settings = env()
    paperless = StockPaperless([{"id": i, "title": "t", "content": TEXT, "created": "2026-01-01", "added": "2026-01-02"}
                                for i in range(1, 301)])
    filler = Filler(settings, settings.profile("paperless"), paperless)
    catalog = filler.catalog()
    choice = RunChoice(progress_tag=PROGRESS)

    assert [d["id"] for d in backfill.select(filler, catalog, Selection(ids=((250, 252), (5, 5))), choice)] == [5, 250, 251, 252]
    assert paperless.handed == 4  # only those were listed

    # A range too wide for an id list: paged through, but no further than needed.
    paperless.handed = 0
    assert [d["id"] for d in backfill.select(filler, catalog, Selection(ids=((1, 100_000),), limit=10), choice)] == list(range(1, 11))
    assert paperless.handed == 10
    paperless.handed = 0
    assert len(backfill.select(filler, catalog, Selection(ids=((1, 6000),)), choice)) == 300
    paperless.docs[7000] = {"id": 7000, "title": "t", "content": TEXT, "tags": [], "custom_fields": []}
    paperless.handed = 0
    assert len(backfill.select(filler, catalog, Selection(ids=((1, 6000),)), choice)) == 300
    assert paperless.handed == 301  # 7000 ends the listing

    # A preview takes its sample without reading on.
    paperless.handed = 0
    assert backfill.sample(filler, catalog, Selection(tag="", created_from="2020-01-01"), choice) == list(range(1, 11))
    assert paperless.handed == 10


def test_id_ranges():
    assert parse_ids("1-500, 612") == ((1, 500), (612, 612))
    assert parse_ids("0-200") == ((1, 200),)
    assert parse_ids("1–500") == ((1, 500),)  # an en dash
    for bad in ("", "5-1", "0", "a-b"):
        with pytest.raises(ValueError):
            parse_ids(bad)
    for bad in ("abc", "-5", "1-2-3", "1-", "²"):
        with pytest.raises(ValueError, match=r"^not an id range: "):
            parse_ids(bad)


def test_the_estimate_counts_tokens_and_prices_known_models(env):
    settings = env()
    paperless = stock()
    filler = Filler(settings, settings.profile("paperless"), paperless)
    catalog = filler.catalog()
    docs = paperless.documents()

    known = backfill.estimate(filler, catalog, docs, "claude-haiku-5-5")
    assert known["documents"] == 3 and known["batches"] == 1
    assert known["input_tokens"] > 0 and known["cache_write_tokens"] > 0
    # Three documents cost a fraction of a cent, which must not show as 0.0.
    assert 0 < known["cost_usd"] < 0.01
    assert "cost_usd" not in backfill.estimate(filler, catalog, docs, "some-other-model")


def test_retag_swaps_the_progress_tag(env):
    settings = env()
    paperless = stock()
    paperless.lists["tags"].append({"id": 40, "name": PROGRESS})
    paperless.docs[1]["tags"] = [12, 40]
    paperless.docs[2]["tags"] = [40]
    filler = Filler(settings, settings.profile("paperless"), paperless)

    assert backfill.retag(filler, filler.catalog(), PROGRESS, "AI-processed") == 2

    assert paperless.retagged == [([1, 2], [13], [40])]
    assert paperless.docs[1]["tags"] == [12, 13] and paperless.docs[2]["tags"] == [13]
    with pytest.raises(ValueError):
        backfill.retag(filler, filler.catalog(), "nichtda", "x")
    with pytest.raises(ValueError, match="same"):
        backfill.retag(filler, filler.catalog(), "Strom", "strom")


def test_retag_creates_the_new_tag_as_named(env):
    settings = env()
    paperless = stock()
    paperless.lists["tags"] += [{"id": 40, "name": PROGRESS}, {"id": 41, "name": "AI processed"}]
    paperless.docs[1]["tags"] = [40]
    filler = Filler(settings, settings.profile("paperless"), paperless)

    backfill.retag(filler, filler.catalog(), PROGRESS, "ai-verarbeitet")

    assert paperless.created == [("tags", "ai-verarbeitet")]


# --- the command ------------------------------------------------------------------


def cli(env, monkeypatch, paperless, fake, *args, **more):
    env(PAPERLESS_FILL_TOKEN="fill-token", **more)
    monkeypatch.setattr(fill, "make_client", lambda url, token: paperless)
    monkeypatch.setattr("scanbutler.backfill.client_for", lambda target: StockPaperless([]))
    monkeypatch.setattr("scanbutler.backfill.keycheck.clients", lambda settings: _Closing(client(fake)))
    from scanbutler.__main__ import main

    return main(["fill", *args])


@pytest.mark.parametrize(
    "args, message",
    [
        (["--apply", "--all"], "only empty fields or to overwrite"),
        (["--apply", "--only-empty"], "which documents"),
        (["--apply", "--only-empty", "5"], "plain ids"),
        (["--apply", "--overwrite", "--all", "--fields", "language"], "PAPERLESS_FILL"),
        (["--apply", "--overwrite", "--created-from", "13.12.2026"], "13.12.2026"),
        (["--dry-run"], "needs documents"),
        (["--apply", "--overwrite", "--all", "--limit", "0"], "limit"),
    ],
)
def test_the_command_refuses_unclear_runs(env, monkeypatch, capsys, args, message):
    assert cli(env, monkeypatch, stock(), FakeClaude(), *args) == 2
    assert message in capsys.readouterr().err


def test_apply_without_yes_only_estimates(env, monkeypatch, capsys):
    paperless, fake = stock(), FakeClaude()

    assert cli(env, monkeypatch, paperless, fake, "--apply", "--only-empty", "--all") == 0

    out, err = capsys.readouterr()
    estimate = json.loads(out)["estimate"]
    assert estimate["documents"] == 3 and estimate["model"]
    assert "--yes" in err
    assert not fake.batches and not paperless.patches


def test_apply_with_yes_fills_and_prints_the_counts(env, monkeypatch, capsys):
    paperless, fake = stock(), FakeClaude()
    fake.chat_answer = ANSWER

    assert cli(env, monkeypatch, paperless, fake, "--apply", "--overwrite", "--ids", "1-2", "--yes") == 0

    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert lines[-1] == {"filled": 2}
    assert len(paperless.patches) == 2


def test_dry_run_of_a_selection_previews_the_run(env, monkeypatch, capsys):
    paperless, fake = stock(), FakeClaude()
    fake.chat_answer = ANSWER

    assert cli(env, monkeypatch, paperless, fake, "--dry-run", "--ids", "1-3", "--only-empty", "--limit", "2") == 0

    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [line["document"] for line in lines] == [1, 2]
    assert lines[1]["result"]["title"] == "Mein Titel"  # left as it is
    assert f"{PROGRESS} (new)" in lines[0]["result"]["tags"]
    assert not paperless.patches and not fake.batches


def test_retag_command(env, monkeypatch, capsys):
    paperless = stock()
    paperless.lists["tags"].append({"id": 40, "name": PROGRESS})
    paperless.docs[1]["tags"] = [40]

    assert cli(env, monkeypatch, paperless, FakeClaude(), "--retag", PROGRESS, "ai-processed") == 0

    assert json.loads(capsys.readouterr().out) == {"documents": 1}
    assert paperless.docs[1]["tags"] == [13]


# --- stopping and the lock ----------------------------------------------------


def test_a_stopped_run_sends_no_batch(env):
    settings = env()
    paperless, fake = stock(), FakeClaude()
    run = make_run(settings, paperless, fake, RunChoice(only_empty=True, progress_tag=PROGRESS))
    run.stop()
    assert run.run(backfill.select(run.filler, run.filler.catalog(), Selection(ids=((1, 10),)), run.choice), 0, 60) == {}
    assert not fake.batches and not paperless.patches


def test_one_run_per_input_at_a_time(env):
    settings = env()
    paperless, fake = stock(), FakeClaude()
    first = make_run(settings, paperless, fake, RunChoice(only_empty=True, progress_tag=PROGRESS))
    second = make_run(settings, paperless, fake, RunChoice(only_empty=True, progress_tag=PROGRESS))
    with first.locked():
        with pytest.raises(RuntimeError, match="another fill run"):
            second.run([], 0, 60)
        with pytest.raises(RuntimeError, match="another fill run"):
            second.abandon()
    assert second.run([], 0, 60) == {}


# --- the web page ---------------------------------------------------------------

WEB_PASSWORD = "correct horse battery"


@pytest.fixture
def web(env, monkeypatch):
    """The web interface with a fill input, Claude and Paperless stood in for; anna is the admin."""
    from fastapi.testclient import TestClient

    from scanbutler import accounts as accounts_module
    from scanbutler import api, web as web_module
    from scanbutler.accounts import Accounts

    monkeypatch.setattr(accounts_module, "_N", 2**8)
    b64 = accounts_module._b64
    monkeypatch.setattr(accounts_module, "_DUMMY_HASH", f"scrypt${2**8}$8$1${b64(bytes(16))}${b64(bytes(32))}")
    settings = env(PAPERLESS_FILL_TOKEN="fill-token", WEB_UI_ENABLED="true", BATCH_POLL_SECONDS="1")
    paperless, fake = stock(), FakeClaude()
    fake.chat_answer = ANSWER
    monkeypatch.setattr(fill, "make_client", lambda url, token: paperless)
    monkeypatch.setattr("scanbutler.backfill.client_for", lambda target: StockPaperless([]))
    monkeypatch.setattr("scanbutler.backfill.keycheck.clients", lambda settings: _Closing(client(fake)))
    accounts = Accounts(settings.work_dir / "web")
    ui = web_module.WebUI(settings, accounts, web_module.StatusSource())
    browser = TestClient(api.create_app(settings, web=ui), headers={"X-Scanbutler": "1"})
    accounts.add_user("anna", WEB_PASSWORD)
    accounts.add_user("ben", WEB_PASSWORD)
    browser.post("/api/session", json={"username": "anna", "password": WEB_PASSWORD})
    return browser, ui, paperless, fake


def wait_until_done(browser):
    import time

    for _ in range(100):
        state = browser.get("/api/fill").json()
        if state["running"] is None:
            return state
        time.sleep(0.05)
    raise AssertionError("the run didn't end")


def test_only_the_admin_fills(web):
    browser, _, _, _ = web
    state = browser.get("/api/fill").json()
    assert state["enabled"] and state["profiles"] == [{"name": "paperless", "stopped": None, "running_elsewhere": False}]
    assert state["progress_tag"] == PROGRESS and "title" in state["fields"]
    assert 'id="fill-form"' in browser.get("/fill").text

    browser.delete("/api/session")
    browser.post("/api/session", json={"username": "ben", "password": WEB_PASSWORD})
    assert browser.get("/api/fill").status_code == 403
    assert browser.post("/api/fill/estimate", json={"profile": "paperless", "all": True}).status_code == 403
    assert browser.get("/fill", follow_redirects=False).status_code == 303
    assert 'href="/fill"' not in browser.get("/").text


def test_the_page_estimates_and_previews_without_writing(web):
    browser, _, paperless, fake = web
    estimate = browser.post("/api/fill/estimate", json={"profile": "paperless", "ids": "1-2"}).json()
    assert estimate["documents"] == 2 and estimate["batches"] == 1

    preview = browser.post("/api/fill/preview", json={"profile": "paperless", "ids": "1-3", "limit": 2, "mode": "only_empty"}).json()
    assert [r["document"] for r in preview["results"]] == [1, 2]
    assert preview["results"][1]["result"]["title"] == "Mein Titel"  # kept: only empty fields
    assert not paperless.patches and not fake.batches

    # A preview needs the choice between keeping and overwriting.
    assert browser.post("/api/fill/preview", json={"profile": "paperless", "ids": "1-3"}).status_code == 400
    # No selection, a bad one, an unknown input.
    assert browser.post("/api/fill/estimate", json={"profile": "paperless"}).status_code == 400
    assert browser.post("/api/fill/estimate", json={"profile": "paperless", "created_from": "13.12.2026"}).status_code == 400
    assert browser.post("/api/fill/estimate", json={"profile": "paperless", "ids": "5-1"}).status_code == 400
    assert browser.post("/api/fill/estimate", json={"profile": "nope", "all": True}).status_code == 400


def test_the_page_starts_a_run_after_the_password(web):
    browser, _, paperless, fake = web
    run = {"profile": "paperless", "ids": "1-2", "mode": "overwrite"}
    assert browser.post("/api/fill/start", json={**run, "password": "wrong"}).status_code == 400
    assert browser.post("/api/fill/start", json={"profile": "paperless", "ids": "1-2", "password": WEB_PASSWORD}).status_code == 400  # no mode
    assert not fake.batches

    started = browser.post("/api/fill/start", json={**run, "password": WEB_PASSWORD})
    assert started.status_code == 200
    state = wait_until_done(browser)
    assert state["last"]["counts"] == {"filled": 2} and not state["last"].get("error")
    assert {document for document, _ in paperless.patches} == {1, 2}

    # Swap the progress tag afterwards.
    swapped = browser.post("/api/fill/retag", json={"profile": "paperless", "old": PROGRESS, "new": "ai-processed", "password": WEB_PASSWORD})
    assert swapped.json() == {"documents": 2}


def test_the_page_finishes_or_abandons_a_stopped_batch(web):
    browser, ui, paperless, fake = web
    # A batch sent before a restart, not written yet.
    filler = Filler(ui.settings, ui.settings.profile("paperless"), paperless)
    stopped = Run(filler, client(fake), RunChoice(only_empty=True, progress_tag=PROGRESS), backfill.state_path(ui.settings.work_dir, "paperless"))
    stopped._submit([paperless.document(1)], filler.catalog())
    assert browser.get("/api/fill").json()["profiles"][0]["stopped"]["documents"] == 1

    assert browser.post("/api/fill/resume", json={"profile": "paperless", "password": WEB_PASSWORD}).status_code == 200
    state = wait_until_done(browser)
    assert state["last"]["counts"] == {"filled": 1}
    assert state["profiles"][0]["stopped"] is None

    stopped._submit([paperless.document(2)], filler.catalog())
    answer = browser.post("/api/fill/abandon", json={"profile": "paperless", "password": WEB_PASSWORD}).json()
    assert answer["abandoned"] is True and answer["profiles"][0]["stopped"] is None


def test_a_run_from_the_command_line_is_not_a_stopped_batch(web):
    browser, ui, paperless, fake = web
    filler = Filler(ui.settings, ui.settings.profile("paperless"), paperless)
    other = Run(filler, client(fake), RunChoice(only_empty=True, progress_tag=PROGRESS), backfill.state_path(ui.settings.work_dir, "paperless"))
    with other.locked():
        other._submit([paperless.document(1)], filler.catalog())
        [profile] = browser.get("/api/fill").json()["profiles"]
        assert profile == {"name": "paperless", "stopped": None, "running_elsewhere": True}
    assert browser.get("/api/fill").json()["profiles"][0]["stopped"]["documents"] == 1


def test_counts_are_read_while_the_run_adds_to_them(env):
    run = make_run(env(), stock(), FakeClaude(), RunChoice(progress_tag=PROGRESS))
    run.count("filled")
    run.count("filled")
    assert run.counted() == {"filled": 2}


def test_the_page_doesnt_fill_with_a_provider_held_at_start(web):
    from scanbutler.notify import QueueReporter
    from scanbutler.pause import PauseGates

    browser, ui, paperless, fake = web
    gates = PauseGates.per_provider(1800)
    chat = ui.settings.profile("paperless").chat
    reason = f"{chat}: the API key was refused (HTTP 401) at start; set a new key under Settings"
    gates.get(chat).hold(reason)
    ui.status.reporter = QueueReporter("", (), gate=gates)
    run = {"profile": "paperless", "ids": "1-2", "mode": "overwrite"}
    for path, body in (
        ("/api/fill/preview", run),
        ("/api/fill/start", {**run, "password": WEB_PASSWORD}),
        ("/api/fill/resume", {"profile": "paperless", "password": WEB_PASSWORD}),
    ):
        answer = browser.post(path, json=body)
        assert answer.status_code == 409 and reason in answer.json()["detail"], path
    assert not fake.batches and not paperless.patches and browser.get("/api/fill").json()["running"] is None
    # The estimate only counts what Paperless has; abandoning needs no new answers.
    estimate = browser.post("/api/fill/estimate", json=run)
    assert estimate.status_code == 200 and estimate.json()["documents"] == 2
    abandoned = browser.post("/api/fill/abandon", json={"profile": "paperless", "password": WEB_PASSWORD})
    assert abandoned.status_code == 200 and abandoned.json()["abandoned"] is False
    # Swapping a tag asks only Paperless (this one fails there: no document has the tag).
    swapped = browser.post("/api/fill/retag", json={"profile": "paperless", "old": PROGRESS, "new": "ai-processed", "password": WEB_PASSWORD})
    assert reason not in swapped.text
