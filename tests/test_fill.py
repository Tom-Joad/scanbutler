"""Filling in title, date, tags and more for the Paperless inputs (PAPERLESS_FILL)."""

from __future__ import annotations

import json
import logging
import threading
from datetime import date, timedelta

import httpx
import pikepdf
import pytest

from scanbutler import fill
from scanbutler.config import ConfigError, PaperlessFill, Settings
from scanbutler.fill import Catalog, NameIndex, custom_value, name_keys
from scanbutler.paperless import PaperlessError, PaperlessForbidden, PaperlessUnavailable
from scanbutler.provider import ApiError, ApiLimitError, ApiUnavailable, Providers
from scanbutler.watcher import InboxWatcher

from .conftest import FakeBackend, make_pdf
from .test_paperless import FakePaperless, client_with
from .test_text_layer import sign

TEXT = "Stadtwerke Beispielstadt Stromrechnung März 2026 Betrag 84,20 EUR"
ANSWER = {
    "title": "Stromrechnung März",
    "document_date": "2026-03-04",
    "tags": ["Rechnungen", "Strom"],
    "correspondent": "Stadtwerke Beispielstadt GmbH",
    "document_type": "Rechnung",
}


def objects(*names, start=1):
    return [{"id": start + i, "name": name} for i, name in enumerate(names)]


class FillPaperless(FakePaperless):
    """Fake Paperless with the lists, documents and object creation the fill needs."""

    def __init__(self, tags=(), correspondents=(), document_types=(), custom_fields=(), document=None, **kwargs):
        super().__init__(**kwargs)
        self.lists = {"tags": list(tags), "correspondents": list(correspondents), "document_types": list(document_types)}
        self.custom = list(custom_fields)
        self.doc = document if document is not None else {"title": "scan", "tags": [3, 7], "custom_fields": []}
        self.created: list[tuple[str, str]] = []
        self.patches: list[tuple[int, dict]] = []
        self.list_reads = 0
        self.patch_error: Exception | None = None
        self.create_error: Exception | None = None
        self.shared_with: list[tuple] = []
        # The first PATCH fails with this, the next ones go through.
        self.first_patch_error: Exception | None = None
        self.tag_edits: list[tuple[list[int], list[int], list[int]]] = []
        self.tag_edit_error: Exception | None = None

    closed = False

    def close(self):
        self.closed = True

    def objects(self, kind, full_perms=True):
        self.list_reads += 1
        return [dict(o) for o in self.lists[kind]]

    def custom_fields(self):
        return [dict(d) for d in self.custom]

    def create(self, kind, name, share_with=()):
        if self.create_error is not None:
            raise self.create_error
        obj = {"id": 500 + len(self.created), "name": name}
        self.shared_with.append(share_with)
        self.lists[kind].append(obj)
        self.created.append((kind, name))
        return obj

    def document(self, document_id):
        return {"id": document_id, **self.doc}

    def update_document(self, document_id, fields):
        if self.patch_error is not None:
            raise self.patch_error
        if self.first_patch_error is not None:
            error, self.first_patch_error = self.first_patch_error, None
            raise error
        self.patches.append((document_id, fields))
        if "tags" in fields:
            self.doc["tags"] = list(fields["tags"])

    def modify_tags(self, document_ids, add, remove):
        """bulk_edit: adds to the tags the document has now, whatever the fill read before."""
        if self.tag_edit_error is not None:
            raise self.tag_edit_error
        self.tag_edits.append((list(document_ids), list(add), list(remove)))
        tags = [t for t in self.doc["tags"] if t not in remove]
        self.doc["tags"] = list(dict.fromkeys([*tags, *add]))


class FillBackend(FakeBackend):
    """Fake provider: page text from `texts`, the fill answer from `answer` (or `error`)."""

    def __init__(self, texts, answer=None, error=None):
        super().__init__(list(texts))
        self.answer = ANSWER if answer is None else answer
        self.error = error
        self.requests: list[tuple[str, str, dict]] = []

    def chat_json(self, system, user, schema, name):
        assert name == "paperless_fill"
        self.chat_calls.append(name)
        self.requests.append((system, user, schema))
        if self.error is not None:
            raise self.error
        return self.answer


@pytest.fixture(autouse=True)
def fresh_cache():
    fill._CATALOGS.clear()
    fill._FILL_CLIENTS.clear()
    yield
    fill._CATALOGS.clear()
    fill._FILL_CLIENTS.clear()


@pytest.fixture
def env(settings, monkeypatch):
    """Settings with the first Paperless input, the provider's text and the owner's fields; `env(**more)`."""
    base = {
        "PAPERLESS_URL": "http://paperless.test:8000",
        "PAPERLESS_TOKEN": "input-token",
        "PAPERLESS_TAGS": "3, 7",
        "PAPERLESS_TEXT_SOURCE": "mistral",
        "PAPERLESS_FILL": "title,created,tags,correspondent,document_type",
    }

    def make(**more):
        for key, value in {**base, **more}.items():
            monkeypatch.setenv(key, value)
        return Settings.from_env()

    return make


def owner_paperless(extra_tags=(), **kwargs):
    return FillPaperless(
        tags=objects("Rechnung", "Strom", "Versicherung", "ai-processed", start=10) + list(extra_tags),
        correspondents=objects("Stadtwerke Beispielstadt", "Müller", start=20),
        document_types=objects("Rechnung", "Vertrag", start=30),
        **kwargs,
    )


def run(settings, client, backend, name="a.pdf", profile="paperless"):
    profile = settings.profile(profile)
    profile.inbox.mkdir(parents=True, exist_ok=True)
    make_pdf(profile.inbox / name, 1)
    # Another file each time, or the upload ledger takes it for a duplicate.
    with pikepdf.open(profile.inbox / name, allow_overwriting_input=True) as pdf:
        pdf.docinfo["/Title"] = name
        pdf.save(profile.inbox / name)
    InboxWatcher(settings, profile, backend, threading.Event(), paperless=client).poll_once()
    return profile


# --- the name guard -------------------------------------------------------------


@pytest.mark.parametrize(
    "existing, proposed, field_name",
    [
        ("Müller", "Mueller", "correspondent"),
        ("Mueller", "MÜLLER GmbH", "correspondent"),
        ("Société Générale", "Societe Generale S.A.", "correspondent"),
        ("Deutsche Bank", "Deutsche Bank AG", "correspondent"),
        ("Example Verein", "Example Verein e.V.", "correspondent"),
        ("The Example Company", "Example", "correspondent"),
        ("Bank Beispiel", "Beispiel Bank", "correspondent"),
        ("Rechnung", "Rechnungen", "tags"),
        ("Invoice", "invoices", "tags"),
        ("Versicherung", "Versicherungen", "document_type"),
        ("Kfz-Steuer", "KFZ Steuer", "tags"),
        ("ai-processed", "AI Processed", "tags"),
    ],
)
def test_the_guard_finds_spelling_variants(existing, proposed, field_name):
    index = NameIndex([{"id": 1, "name": existing}], field_name)
    assert index.find(proposed) == {"id": 1, "name": existing}


@pytest.mark.parametrize(
    "existing, proposed, field_name",
    [
        ("Deutsche Bank", "Deutsche Bahn", "correspondent"),
        ("Rechnung", "Rechnungswesen", "tags"),
        ("Strom", "Gas", "tags"),
        ("Bank", "Banken Verband", "correspondent"),
    ],
)
def test_the_guard_keeps_different_names_apart(existing, proposed, field_name):
    assert NameIndex([{"id": 1, "name": existing}], field_name).find(proposed) is None


def test_the_closest_spelling_wins():
    index = NameIndex(objects("Rechnungen", "Rechnung"), "tags")
    assert index.find("Rechnung")["id"] == 2
    assert index.find("rechnungen")["id"] == 1
    # Legal forms only go when a word is left.
    assert name_keys("GmbH", "correspondent")[2] == "gmbh"


@pytest.mark.parametrize(
    "existing, proposed",
    [
        ("Example Online", "Example"),
        ("Example", "Example IT Services GmbH"),
        ("Example", "Example Bank"),
        ("ABC Bank Beispielland", "ABC Bank"),
        ("Auto Example GmbH", "AutoExample"),
        ("Example Lab", "Examplelab"),
        ("Musterschule", "Mussterschule Beispielort"),
        ("Muster & Beispiel", "Muster S. & Beispiel S. GbR"),
        ("Beispielwerk Online", "Biespielwerk Online"),
        ("Exampleton", "Exampelton"),
    ],
)
def test_correspondents_are_found_loosely(existing, proposed):
    index = NameIndex([{"id": 1, "name": existing}], "correspondent")
    assert index.lookup(proposed) == ({"id": 1, "name": existing}, False)


@pytest.mark.parametrize(
    "existing, proposed",
    [
        ("Auto Example", "Auto"),
        ("Bank Beispiel", "Bank"),
        ("Deutsche Bank", "Deutsche Bahn"),
        ("Example Online", "Online Example Shop"),
        ("Stadtwerke Nordstadt", "Stadtwerke Suedstadt"),
        ("Bach", "Buch"),
        ("Müller", "Möller"),
        ("Schmidt", "Schmitt"),
        ("Example Online", "Exmaple"),
    ],
)
def test_loose_matching_keeps_different_correspondents_apart(existing, proposed):
    assert NameIndex([{"id": 1, "name": existing}], "correspondent").lookup(proposed) == (None, False)


def test_loose_matching_is_for_correspondents_only():
    assert NameIndex([{"id": 1, "name": "Versicherung Auto"}], "tags").find("Versicherung") is None


def test_a_name_that_fits_two_correspondents_is_ambiguous():
    index = NameIndex(objects("Stadtwerke Nordstadt", "Stadtwerke Suedstadt"), "correspondent")
    assert index.lookup("Stadtwerke") == (None, True)
    # The exact name still wins over the loose fits.
    index.add({"id": 3, "name": "Stadtwerke"})
    assert index.lookup("Stadtwerke")[0]["id"] == 3


def test_the_match_field_names_other_spellings():
    brand = {"id": 1, "name": "Example", "match": '"Example Bank", Example Leasing, EXL', "matching_algorithm": 1}
    other = {"id": 2, "name": "Other", "match": "^Exa.*", "matching_algorithm": 4}
    auto = {"id": 3, "name": "Third", "match": "Old Name", "matching_algorithm": 6}
    index = NameIndex([brand, other, auto], "correspondent")
    for name in ("Example Bank", "Example Leasing GmbH", "EXL", "exl ag"):
        assert index.find(name) == brand
    # A regular expression is no list of names.
    assert index.find("^Exa.*") is None
    # Under auto Paperless ignores the text, and so does the fill.
    assert index.find("Old Name") is None
    assert fill.match_names(brand) == ["Example Bank", "Example Leasing", "EXL"]


def test_the_match_field_comes_before_leading_words():
    index = NameIndex(
        [
            {"id": 1, "name": "Example Leasing Service"},
            {"id": 2, "name": "Example", "match": '"Example Leasing"', "matching_algorithm": 1},
        ],
        "correspondent",
    )
    assert index.find("Example Leasing")["id"] == 2


def test_an_ambiguous_correspondent_is_left_out_not_created(env):
    client = owner_paperless()
    client.lists["correspondents"] += objects("Stadtwerke Nordstadt", start=40)
    run(env(PAPERLESS_FILL_EXISTING_ONLY="none"), client, FillBackend([TEXT], answer=dict(ANSWER, correspondent="Stadtwerke")))
    _, fields = client.patches[0]
    assert "correspondent" not in fields
    assert ("correspondents", "Stadtwerke") not in client.created


def test_a_short_form_takes_the_existing_correspondent(env):
    client = owner_paperless()
    run(env(PAPERLESS_FILL_EXISTING_ONLY="none"), client, FillBackend([TEXT], answer=dict(ANSWER, correspondent="Stadtwerke")))
    assert client.patches[0][1]["correspondent"] == 20
    assert not [c for c in client.created if c[0] == "correspondents"]


# --- config ---------------------------------------------------------------------


def test_fill_is_off_by_default_and_calls_no_model(settings, monkeypatch):
    monkeypatch.setenv("PAPERLESS_URL", "http://paperless.test:8000")
    monkeypatch.setenv("PAPERLESS_TOKEN", "t")
    loaded = Settings.from_env()
    assert not loaded.paperless_fill.enabled
    assert loaded.profile("paperless").calls == ()


def test_fill_config(env, monkeypatch):
    loaded = env(PAPERLESS_TEXT_SOURCE="tesseract", PAPERLESS_2_TOKEN="second")
    fill_config = loaded.paperless_fill
    assert fill_config.fields == ("title", "created", "tags", "correspondent", "document_type")
    assert fill_config.existing_only == ("tags", "document_type")  # correspondents may be created
    assert fill_config.unfilled_tag == "scanbutler-unfilled" and fill_config.marker_tag == ""
    # Both inputs share the one configuration and call the chat model, so they obey its pause.
    for name in ("paperless", "paperless-2"):
        assert loaded.profile(name).fill and loaded.profile(name).providers == ("mistral",)
    assert "secret" not in repr(env(PAPERLESS_FILL_TOKEN="secret"))

    assert env(PAPERLESS_FILL_EXISTING_ONLY="none").paperless_fill.existing_only == ()
    with pytest.raises(ConfigError, match="PAPERLESS_FILL takes"):
        env(PAPERLESS_FILL="title,language")
    monkeypatch.setenv("PAPERLESS_FILL", "title,custom_fields")
    with pytest.raises(ConfigError, match="PAPERLESS_FILL_CUSTOM_FIELDS"):
        Settings.from_env()
    monkeypatch.setenv("PAPERLESS_FILL", "title")
    monkeypatch.setenv("PAPERLESS_FILL_CUSTOM_FIELDS", "Amount")
    with pytest.raises(ConfigError, match="doesn't list custom_fields"):
        Settings.from_env()
    monkeypatch.delenv("PAPERLESS_FILL_CUSTOM_FIELDS")
    monkeypatch.setenv("PAPERLESS_FILL_PROMPT_FILE", "/nowhere/prompt.txt")
    with pytest.raises(ConfigError, match="PAPERLESS_FILL_PROMPT_FILE"):
        Settings.from_env()


def test_fill_needs_a_paperless_input_and_the_chat_key(settings, monkeypatch):
    monkeypatch.setenv("PAPERLESS_FILL", "title")
    with pytest.raises(ConfigError, match="needs a Paperless input"):
        Settings.from_env()
    monkeypatch.setenv("PAPERLESS_URL", "http://paperless.test:8000")
    monkeypatch.setenv("PAPERLESS_TOKEN", "t")
    monkeypatch.setenv("STACKS_ENABLED", "false")
    monkeypatch.setenv("SCANNER_ENABLED", "false")
    monkeypatch.delenv("MISTRAL_API_KEY")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    loaded = Settings.from_env()
    assert loaded.profile("paperless").providers == ("claude",)
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    with pytest.raises(ConfigError, match="ANTHROPIC_API_KEY is not set; needed by: paperless"):
        Settings.from_env()


# --- filling while uploading ----------------------------------------------------


def test_fields_are_filled_after_the_upload_in_one_patch(env, caplog):
    settings = env(PAPERLESS_FILL_MARKER_TAG="ai-processed")
    client = owner_paperless()
    backend = FillBackend([TEXT])
    caplog.set_level(logging.INFO)

    profile = run(settings, client, backend)

    assert client.uploads == [("a.pdf", [3, 7])]
    assert backend.chat_calls == ["paperless_fill"]
    assert len(client.patches) == 1
    document, fields = client.patches[0]
    assert document == 42
    assert fields["title"] == "Stromrechnung März"
    assert fields["created"] == "2026-03-04"
    assert fields["correspondent"] == 20  # "... GmbH" is the existing correspondent
    assert fields["document_type"] == 30
    # PAPERLESS_TAGS stay, "Rechnungen" is the tag "Rechnung", the marker is added;
    # added after the PATCH, without sending the whole list.
    assert "tags" not in fields
    assert client.tag_edits == [([42], [10, 11, 13], [])]
    assert client.doc["tags"] == [3, 7, 10, 11, 13]
    # The same user: the provider's text goes in the same PATCH.
    assert fields["content"] == TEXT and client.contents == []
    assert "language" not in fields
    assert not client.created
    assert (profile.archive / "a.pdf").exists()
    # Ids and counts in the log, never names or titles.
    logged = " ".join(json.dumps(r.__dict__, default=str) for r in caplog.records)
    assert "Stadtwerke" not in logged and "Stromrechnung" not in logged


def test_a_signed_pdf_stays_unchanged_and_is_filled(env):
    # The fields go in through the API: the file, and its signature, stay as they are.
    settings = env(PAPERLESS_FILL_MARKER_TAG="ai-processed", OCRMYPDF_ENABLED="true", BLANK_MAX_INK_PERCENT="0.2")
    client = owner_paperless()
    profile = settings.profile("paperless")
    profile.inbox.mkdir(parents=True, exist_ok=True)
    make_pdf(profile.inbox / "a.pdf", 1)
    sign(profile.inbox / "a.pdf")
    original = (profile.inbox / "a.pdf").read_bytes()

    InboxWatcher(settings, profile, FillBackend([TEXT]), threading.Event(), paperless=client).poll_once()

    assert client.bodies == [original]
    [(document, fields)] = client.patches
    assert document == 42 and fields["title"] == "Stromrechnung März"
    assert client.doc["tags"] == [3, 7, 10, 11, 13]


def test_the_request_frames_the_users_prompt(env, tmp_path):
    settings = env()
    backend = FillBackend([TEXT])
    run(settings, owner_paperless(), backend)
    system, user, schema = backend.requests[0]
    assert system.startswith(fill.DEFAULT_PROMPT.rstrip())
    assert 'Existing tags: ["ai-processed", "Rechnung", "Strom", "Versicherung"]' in system
    assert 'Existing correspondents: ["Müller", "Stadtwerke Beispielstadt"]' in system
    assert "only names from the existing tags" in system
    assert "a new name only when none fits" in system  # correspondents may be new
    assert TEXT in user and TEXT not in system
    assert schema["required"] == ["title", "document_date", "tags", "correspondent", "document_type"]
    assert schema["additionalProperties"] is False

    prompt = tmp_path / "prompt.txt"
    prompt.write_text("Give every document a title in Latin.\n", encoding="utf-8")
    fill._CATALOGS.clear()
    backend = FillBackend([TEXT])
    run(env(PAPERLESS_FILL_PROMPT_FILE=str(prompt), PAPERLESS_FILL="title"), owner_paperless(), backend, "b.pdf")
    system, _, schema = backend.requests[0]
    assert system.startswith("Give every document a title in Latin.")
    assert fill.DEFAULT_PROMPT not in system
    assert list(schema["properties"]) == ["title"]
    assert "Existing tags" not in system  # only the lists that are needed


@pytest.mark.parametrize(
    "fields, expected",
    [
        ("title", {"title"}),
        ("created", {"created"}),
        ("tags", None),
        ("correspondent", {"correspondent"}),
        ("document_type", {"document_type"}),
    ],
)
def test_each_field_is_switched_on_its_own(env, fields, expected, monkeypatch):
    settings = env(PAPERLESS_FILL=fields, PAPERLESS_TEXT_SOURCE="tesseract")
    client = owner_paperless()
    backend = FillBackend([], answer=dict(ANSWER, language="de"))
    # The Tesseract text layer is what the model reads here.
    monkeypatch.setattr("scanbutler.pdfops.page_texts", lambda path: [TEXT])
    run(settings, client, backend)
    # Only tags: nothing to PATCH, the tags are added on their own.
    assert [set(patched) for _, patched in client.patches] == ([expected] if expected else [])
    # The document's own tags stay; chosen ones only with "tags".
    assert client.doc["tags"] == ([3, 7, 10, 11] if fields == "tags" else [3, 7])


def test_restricted_kinds_drop_unknown_names_and_free_ones_are_created(env):
    settings = env(PAPERLESS_FILL_EXISTING_ONLY="tags,document_type")
    client = owner_paperless()
    answer = dict(ANSWER, tags=["Strom", "Brandneu"], correspondent="Neue Firma GmbH", document_type="Kontoauszug")
    run(settings, client, FillBackend([TEXT], answer=answer))
    _, fields = client.patches[0]
    assert client.doc["tags"] == [3, 7, 11]  # "Brandneu" dropped
    assert "document_type" not in fields  # "Kontoauszug" dropped
    assert client.created == [("correspondents", "Neue Firma GmbH")]
    assert fields["correspondent"] == 500

    # The next document matches the new correspondent instead of creating it again.
    answer = dict(answer, correspondent="neue firma")
    run(settings, client, FillBackend([TEXT], answer=answer), "b.pdf")
    assert client.created == [("correspondents", "Neue Firma GmbH")]
    assert client.patches[1][1]["correspondent"] == 500


def test_unrestricted_tags_are_created(env):
    client = owner_paperless()
    run(env(PAPERLESS_FILL_EXISTING_ONLY="none"), client, FillBackend([TEXT], answer=dict(ANSWER, tags=["Brandneu"])))
    assert ("tags", "Brandneu") in client.created


def test_tags_union_keeps_workflow_tags(env):
    client = owner_paperless(document={"tags": [3, 7, 99], "custom_fields": []})
    run(env(), client, FillBackend([TEXT], answer=dict(ANSWER, tags=["Strom", "strom"])))
    assert client.doc["tags"] == [3, 7, 99, 11]


@pytest.mark.parametrize(
    "value, expected",
    [
        ("2026-03-04", "2026-03-04"),
        (" 2026-03-04 ", "2026-03-04"),
        ("2026-02-30", None),
        ("04.03.2026", None),
        ("1850-01-01", None),
        ((date.today() + timedelta(days=30)).isoformat(), None),
        (None, None),
        ("", None),
    ],
)
def test_created_must_be_a_real_past_date(value, expected):
    assert fill.document_date(value) == expected


def test_an_invalid_date_is_left_out(env):
    client = owner_paperless()
    run(env(), client, FillBackend([TEXT], answer=dict(ANSWER, document_date="2026-13-01")))
    assert "created" not in client.patches[0][1]


def test_too_little_text_uploads_with_the_unfilled_tag(env):
    settings = env(PAPERLESS_FILL_MARKER_TAG="ai-processed")
    client = owner_paperless()
    backend = FillBackend(["  x  "])
    profile = run(settings, client, backend)
    assert not backend.chat_calls  # no model asked
    assert client.created == [("tags", "scanbutler-unfilled")]
    _, fields = client.patches[0]
    assert client.doc["tags"] == [3, 7, 13, 500]  # marker and the new unfilled tag
    assert set(fields) == {"content"}
    assert (profile.archive / "a.pdf").exists()


def test_an_unusable_answer_uploads_with_the_unfilled_tag(env):
    client = owner_paperless(extra_tags=objects("scanbutler-unfilled", start=60))
    backend = FillBackend([TEXT], error=ApiError("chat (paperless_fill): stop_reason refusal", "mistral"))
    profile = run(env(), client, backend)
    assert len(client.uploads) == 1
    assert client.doc["tags"] == [3, 7, 60]
    assert (profile.archive / "a.pdf").exists()


def test_an_answer_that_is_not_an_object_counts_as_unusable(env):
    client = owner_paperless()
    run(env(), client, FillBackend([TEXT], answer=["not", "an", "object"]))
    assert client.doc["tags"][-1] == 500 and client.created == [("tags", "scanbutler-unfilled")]


@pytest.mark.parametrize("error", [ApiLimitError("spending limit", "mistral"), ApiUnavailable("HTTP 503", "mistral")])
def test_a_paused_or_unreachable_provider_keeps_the_file_in_the_inbox(env, error):
    client = owner_paperless()
    profile = run(env(), client, FillBackend([TEXT], error=error))
    assert client.uploads == [] and client.patches == []
    assert (profile.inbox / "a.pdf").exists()
    assert not profile.failed.exists() or not any(profile.failed.rglob("*.pdf"))


def test_the_answer_is_cached_so_a_retry_does_not_pay_twice(env):
    settings = env()
    client = owner_paperless(unavailable=True)
    backend = FillBackend([TEXT])
    profile = settings.profile("paperless")
    profile.inbox.mkdir(parents=True, exist_ok=True)
    make_pdf(profile.inbox / "a.pdf", 1)
    watcher = InboxWatcher(settings, profile, backend, threading.Event(), paperless=client)

    watcher.poll_once()  # the upload fails: Paperless away
    assert backend.chat_calls == ["paperless_fill"]
    assert (profile.inbox / "a.pdf").exists()

    client.unavailable = False
    watcher._retry_after = 0
    watcher.poll_once()
    assert backend.chat_calls == ["paperless_fill"]  # answered from the cache
    assert client.patches and (profile.archive / "a.pdf").exists()


def test_a_refused_patch_marks_the_document_unfilled_as_its_own_user(env, monkeypatch):
    settings = env(PAPERLESS_FILL_TOKEN="fill-token", PAPERLESS_FILL_MARKER_TAG="ai-processed")
    filler_client = owner_paperless()
    filler_client.patch_error = PaperlessUnavailable("HTTP 403: token rejected, check PAPERLESS_FILL_TOKEN")
    monkeypatch.setattr(fill, "make_client", lambda url, token: filler_client)
    input_client = FillPaperless()

    profile = run(settings, input_client, FillBackend([TEXT]))

    assert len(input_client.uploads) == 1
    # The unfilled and marker tags, as the input's user.
    assert not input_client.patches
    assert input_client.doc["tags"] == [3, 7, 500, 13]
    assert input_client.contents == [(42, TEXT)]  # set apart, before the fill
    assert (profile.archive / "a.pdf").exists()


def test_a_separate_fill_token_reads_and_writes_while_the_input_token_uploads(env, monkeypatch):
    settings = env(PAPERLESS_FILL_TOKEN="fill-token")
    made = []
    filler_client = owner_paperless()

    def make(url, token):
        made.append((url, token))
        return filler_client

    monkeypatch.setattr(fill, "make_client", make)
    input_client = FillPaperless()

    run(settings, input_client, FillBackend([TEXT]))

    assert made == [("http://paperless.test:8000", "fill-token")]
    assert input_client.uploads and not filler_client.uploads
    assert filler_client.list_reads and not input_client.list_reads
    # Different users: content as the input's user, the fields as the fill user.
    assert input_client.contents == [(42, TEXT)] and not input_client.patches
    assert len(filler_client.patches) == 1 and "content" not in filler_client.patches[0][1]


def test_the_second_input_shares_the_configuration_and_the_lists(env, monkeypatch):
    settings = env(PAPERLESS_2_TOKEN="second", PAPERLESS_2_TEXT_SOURCE="mistral", PAPERLESS_FILL_TOKEN="fill-token")
    filler_client = owner_paperless()
    monkeypatch.setattr(fill, "make_client", lambda url, token: filler_client)
    first, second = FillPaperless(), FillPaperless()

    run(settings, first, FillBackend([TEXT]))
    reads = filler_client.list_reads
    run(settings, second, FillBackend([TEXT]), "b.pdf", profile="paperless-2")

    assert second.uploads == [("b.pdf", [])]
    assert len(filler_client.patches) == 2
    assert filler_client.list_reads == reads  # the lists are reused for a while


def test_without_a_fill_token_each_input_uses_its_own(env):
    settings = env(PAPERLESS_2_TOKEN="second", PAPERLESS_2_TEXT_SOURCE="mistral")
    first, second = owner_paperless(), owner_paperless()
    run(settings, first, FillBackend([TEXT]))
    run(settings, second, FillBackend([TEXT]), "b.pdf", profile="paperless-2")
    assert first.list_reads and second.list_reads
    assert len(first.patches) == len(second.patches) == 1


def test_lists_not_readable_uploads_unfilled(env):
    client = owner_paperless()
    client.objects = lambda kind, **_: (_ for _ in ()).throw(PaperlessError("HTTP 404"))
    profile = run(env(), client, FillBackend([TEXT]))
    assert len(client.uploads) == 1 and (profile.archive / "a.pdf").exists()


# --- custom fields ----------------------------------------------------------------

CUSTOM = [
    {"id": 1, "name": "Amount", "data_type": "monetary", "extra_data": {"default_currency": "EUR"}},
    {"id": 2, "name": "Due", "data_type": "date"},
    {"id": 3, "name": "Paid", "data_type": "boolean"},
    {"id": 4, "name": "Invoice number", "data_type": "string"},
    {"id": 5, "name": "Pages", "data_type": "integer"},
    {"id": 6, "name": "Rate", "data_type": "float"},
    {"id": 7, "name": "Category", "data_type": "select", "extra_data": {"select_options": [{"id": "a1", "label": "Haushalt"}, {"id": "b2", "label": "Auto"}]}},
    {"id": 8, "name": "Related", "data_type": "documentlink"},
    {"id": 9, "name": "Kept", "data_type": "string"},
]


@pytest.mark.parametrize(
    "number, raw, expected",
    [
        (0, "84,20 EUR", "EUR84.20"),
        (0, "€ 1.234,50", "EUR1234.50"),
        (0, "USD12.5", "USD12.50"),
        (0, "12.30", "12.30"),
        (0, "free", None),
        (1, "2026-04-01", "2026-04-01"),
        (1, "1 April", None),
        (2, "ja", True),
        (2, False, False),
        (2, "maybe", None),
        (3, "  R-2026-17 ", "R-2026-17"),
        (4, "3", 3),
        (4, "3.5", None),
        (5, "0,25", 0.25),
        (6, "auto", "b2"),
        (6, "Garten", None),
        (7, "12", None),
    ],
)
def test_custom_values_follow_the_field_type(number, raw, expected):
    assert custom_value(CUSTOM[number], raw) == expected


def test_select_options_of_older_paperless_are_positions():
    definition = {"data_type": "select", "extra_data": {"select_options": ["Haushalt", "Auto"]}}
    assert custom_value(definition, "Auto") == 1


def test_custom_fields_are_filled_and_others_kept(env, caplog):
    caplog.set_level(logging.WARNING)
    settings = env(PAPERLESS_FILL="custom_fields", PAPERLESS_FILL_CUSTOM_FIELDS="Amount,Paid,Related,Missing,Category")
    client = owner_paperless(custom_fields=CUSTOM, document={"tags": [], "custom_fields": [{"field": 9, "value": "keep"}, {"field": 1, "value": None}]})
    answer = {"custom_fields": {"Amount": "84,20 €", "Paid": "nein", "Category": "Haushalt"}, "language": "de"}
    backend = FillBackend([TEXT], answer=answer)

    run(settings, client, backend)

    _, schema = backend.requests[0][0], backend.requests[0][2]
    assert list(schema["properties"]["custom_fields"]["properties"]) == ["Amount", "Paid", "Category"]
    assert "EUR12.50" in backend.requests[0][0]  # the hint per type
    assert client.patches[0][1]["custom_fields"] == [
        {"field": 9, "value": "keep"},
        {"field": 1, "value": "EUR84.20"},
        {"field": 3, "value": False},
        {"field": 7, "value": "a1"},
    ]
    warned = {r.custom_field: r.getMessage() for r in caplog.records if hasattr(r, "custom_field")}
    assert set(warned) == {"Related", "Missing"}


# --- dry run --------------------------------------------------------------------


def test_dry_run_prints_current_and_proposed_and_writes_nothing(env, monkeypatch, capsys):
    env(PAPERLESS_FILL_TOKEN="fill-token", PAPERLESS_FILL_MARKER_TAG="AI-Processed")
    client = owner_paperless(document={"title": "scan", "content": TEXT, "tags": [11], "correspondent": 21, "created": "2026-01-01"})
    monkeypatch.setattr(fill, "make_client", lambda url, token: client)
    input_client = FillPaperless()
    monkeypatch.setattr("scanbutler.backfill.client_for", lambda target: input_client)
    backend = FillBackend([], answer=dict(ANSWER, correspondent="Ganz Neu AG", tags=["Strom", "Unbekannt"]))
    monkeypatch.setattr("scanbutler.backfill.keycheck.clients", lambda settings: _Closing(backend))

    from scanbutler.__main__ import main

    assert main(["fill", "--dry-run", "5", "6"]) == 0
    out, err = capsys.readouterr()
    lines = [json.loads(line) for line in out.splitlines()]
    assert [line["document"] for line in lines] == [5, 6]
    first = lines[0]
    assert first["current"]["title"] == "scan"
    assert first["current"]["tags"] == ["Strom"] and first["current"]["correspondent"] == "Müller"
    assert first["proposed"]["title"] == "Stromrechnung März"
    assert first["proposed"]["correspondent"] == "Ganz Neu AG (new)"
    assert first["proposed"]["tags"] == ["Strom"]
    assert first["proposed"]["left_out"] == {"tags": ["Unbekannt"]}
    # What the document would look like: the proposal over what it has, tags only added to.
    assert first["result"] == {
        "title": "Stromrechnung März",
        "created": "2026-03-04",
        "tags": ["Strom", "ai-processed"],
        "correspondent": "Ganz Neu AG (new)",
        "document_type": "Rechnung",
        "custom_fields": {},
    }
    assert first["current"]["title"] == "scan"
    assert not client.patches and not client.created and not client.uploads
    assert not input_client.patches
    assert client.closed and input_client.closed and not fill._FILL_CLIENTS
    # The log holds the counts, not the names.
    summary = [json.loads(line) for line in err.splitlines() if "dry run" in line]
    assert summary and summary[0]["documents"] == 2
    assert "Stromrechnung" not in err and "Ganz Neu" not in err


def test_dry_run_result_without_a_proposal_shows_the_unfilled_tag(env, monkeypatch, capsys):
    env(PAPERLESS_FILL_TOKEN="fill-token", PAPERLESS_FILL_MARKER_TAG="ai-processed")
    client = owner_paperless(document={"title": "scan", "content": "kurz", "tags": [12], "created": "2026-01-01"})
    monkeypatch.setattr(fill, "make_client", lambda url, token: client)
    monkeypatch.setattr("scanbutler.backfill.client_for", lambda target: FillPaperless())
    monkeypatch.setattr("scanbutler.backfill.keycheck.clients", lambda settings: _Closing(FillBackend([])))

    from scanbutler.__main__ import main

    assert main(["fill", "--dry-run", "5"]) == 0
    line = json.loads(capsys.readouterr().out)
    assert line["unfilled"] == "too little text" and line["proposed"] is None
    assert line["result"]["title"] == "scan" and line["result"]["created"] == "2026-01-01"
    assert line["result"]["tags"] == ["Versicherung", "ai-processed", "scanbutler-unfilled (new)"]
    assert not client.patches and not client.created


def test_dry_run_needs_fill_switched_on(settings, monkeypatch, capsys):
    monkeypatch.setenv("PAPERLESS_URL", "http://paperless.test:8000")
    monkeypatch.setenv("PAPERLESS_TOKEN", "t")
    from scanbutler.__main__ import main

    assert main(["fill", "--dry-run", "5"]) == 2
    assert "PAPERLESS_FILL" in capsys.readouterr().err


class _Closing(Providers):
    """Stands in for the provider clients: one backend serves every provider."""

    def __init__(self, backend):
        super().__init__(mistral=backend, claude=backend)

    def close(self):
        pass


def test_catalog_leaves_scanbutlers_own_tags_out_of_the_list():
    catalog = Catalog({"tags": objects("Strom", "ai-processed", "scanbutler-unfilled")}, [])
    assert catalog.names("tags", ("ai-processed", "scanbutler-unfilled")) == ["Strom"]
    assert PaperlessFill().enabled is False


# --- review follow-ups --------------------------------------------------------------


def test_what_the_fill_user_creates_is_shared_with_the_documents_owner(env, monkeypatch):
    settings = env(PAPERLESS_FILL_TOKEN="fill-token", PAPERLESS_FILL_EXISTING_ONLY="none")
    filler_client = owner_paperless(document={"tags": [], "owner": 7})
    monkeypatch.setattr(fill, "make_client", lambda url, token: filler_client)
    run(settings, FillPaperless(), FillBackend([TEXT], answer=dict(ANSWER, correspondent="Ganz Neu")))
    assert filler_client.created == [("correspondents", "Ganz Neu")]
    assert filler_client.shared_with == [(7,)]

    # As the input's own user nothing needs sharing.
    fill._CATALOGS.clear()
    client = owner_paperless(document={"tags": [], "owner": 7})
    run(env(PAPERLESS_FILL_TOKEN=""), client, FillBackend([TEXT], answer=dict(ANSWER, correspondent="Noch Neuer")), "b.pdf")
    assert client.shared_with == [()]


def test_the_client_creates_objects_without_auto_matching_and_shared():
    seen = {}

    def handler(request):
        seen["path"], seen["body"] = request.url.path, json.loads(request.content)
        return httpx.Response(201, json={"id": 9, "name": "Ganz Neu"})

    assert client_with(handler).create("correspondents", "Ganz Neu", (7,)) == {"id": 9, "name": "Ganz Neu"}
    assert seen["path"] == "/api/correspondents/"
    assert seen["body"] == {
        "name": "Ganz Neu",
        "matching_algorithm": 0,
        "set_permissions": {"view": {"users": [7], "groups": []}, "change": {"users": [7], "groups": []}},
    }


def test_lists_the_token_may_not_read_upload_unfilled(env):
    client = owner_paperless()
    client.objects = lambda kind, **_: (_ for _ in ()).throw(PaperlessForbidden("HTTP 403: token rejected"))
    backend = FillBackend([TEXT])
    profile = run(env(), client, backend)
    assert not backend.chat_calls
    assert len(client.uploads) == 1 and (profile.archive / "a.pdf").exists()
    # The content still made it, though no tag could be looked up.
    assert client.patches == [(42, {"content": TEXT})] and not client.tag_edits


def test_a_name_created_meanwhile_is_taken_instead_of_failing(env):
    client = owner_paperless()
    client.create_error = PaperlessError("HTTP 400: name already exists")
    original = client.objects
    reads = []

    def objects(kind, **_):
        reads.append(kind)
        listed = original(kind)
        if kind == "correspondents" and len([r for r in reads if r == kind]) > 1:
            listed.append({"id": 77, "name": "Ganz Neu GmbH"})
        return listed

    client.objects = objects
    run(env(), client, FillBackend([TEXT], answer=dict(ANSWER, correspondent="Ganz Neu")))
    assert client.patches[0][1]["correspondent"] == 77


def test_a_refused_custom_value_keeps_the_other_fields(env):
    settings = env(PAPERLESS_FILL="title,custom_fields", PAPERLESS_FILL_CUSTOM_FIELDS="Amount")
    client = owner_paperless(custom_fields=CUSTOM)
    client.first_patch_error = PaperlessError("HTTP 400: invalid monetary value")
    run(settings, client, FillBackend([TEXT], answer={"title": "Strom", "custom_fields": {"Amount": "12 EUR"}}))
    assert client.patches == [(42, {"title": "Strom", "content": TEXT})]


def test_an_empty_answer_counts_as_unfilled(env):
    client = owner_paperless()
    answer = {"title": "", "document_date": None, "tags": [], "correspondent": None, "document_type": None}
    run(env(), client, FillBackend([TEXT], answer=answer))
    assert client.created == [("tags", "scanbutler-unfilled")]


def test_content_goes_in_on_its_own_when_the_fields_fail(env):
    client = owner_paperless()
    client.patch_error = PaperlessError("HTTP 400: bad request")
    run(env(), client, FillBackend([TEXT]))
    assert client.contents == [(42, TEXT)]


def test_one_fill_token_for_two_instances_is_refused(env):
    with pytest.raises(ConfigError, match="PAPERLESS_FILL_TOKEN"):
        env(PAPERLESS_FILL_TOKEN="t", PAPERLESS_2_TOKEN="second", PAPERLESS_2_URL="http://other.test:8000")


@pytest.mark.parametrize(
    "data_type, raw, expected",
    [
        ("monetary", "Net 12.50 EUR", "EUR12.50"),
        ("monetary", "1.234 €", "EUR1234.00"),
        ("monetary", "VAT 1,234.50 USD", "USD1234.50"),
        ("integer", "12345678901", None),
        ("float", "1.234,5", 1234.5),
        ("float", "1.234", 1.234),
        ("float", "-12,345", -12.345),
        ("float", 1.234, 1.234),
        ("float", "0.125", 0.125),
        ("float", "1.234.567", 1234567.0),
        ("float", "1,234,567", 1234567.0),
        ("float", "1.234,567", 1234.567),
        ("integer", "1.234", 1234),
        ("integer", "1,234", 1234),
        ("integer", 1234, 1234),
        ("monetary", "1,234 USD", "USD1234.00"),
    ],
)
def test_amounts_and_numbers(data_type, raw, expected):
    assert custom_value({"data_type": data_type}, raw) == expected


def test_a_custom_field_named_twice_is_asked_once():
    config = PaperlessFill(fields=("custom_fields",), custom_fields=("Amount", "amount"))
    assert [d["id"] for d in fill.custom_definitions(config, Catalog({}, CUSTOM))] == [1]


def test_only_a_403_counts_as_forbidden():
    def handler(status):
        return lambda request: httpx.Response(status, json={})

    with pytest.raises(PaperlessForbidden):
        client_with(handler(403)).objects("tags", full_perms=False)
    with pytest.raises(PaperlessUnavailable) as raised:
        client_with(handler(401)).objects("tags")
    assert not isinstance(raised.value, PaperlessForbidden)


# --- final review --------------------------------------------------------------------


def test_a_name_the_user_may_not_create_keeps_the_other_fields(env):
    client = owner_paperless()
    client.create_error = PaperlessForbidden("HTTP 403: no permission to add correspondents")
    run(env(), client, FillBackend([TEXT], answer=dict(ANSWER, correspondent="Ganz Neu")))
    _, fields = client.patches[0]
    assert fields["title"] == "Stromrechnung März" and fields["created"] == "2026-03-04"
    assert "correspondent" not in fields
    assert client.doc["tags"] == [3, 7, 10, 11]  # no unfilled tag


def test_custom_fields_none_of_which_exist_ask_no_model(env):
    settings = env(PAPERLESS_FILL="custom_fields", PAPERLESS_FILL_CUSTOM_FIELDS="Missing")
    backend = FillBackend([TEXT])
    run(settings, owner_paperless(custom_fields=CUSTOM), backend)
    assert not backend.chat_calls


def test_dry_run_reports_an_unreachable_provider_as_an_error(env, monkeypatch, capsys):
    env()
    client = owner_paperless(document={"title": "scan", "content": TEXT, "tags": []})
    monkeypatch.setattr("scanbutler.backfill.client_for", lambda target: client)
    backend = FillBackend([], error=ApiUnavailable("mistral: HTTP 503"))
    monkeypatch.setattr("scanbutler.backfill.keycheck.clients", lambda settings: _Closing(backend))

    from scanbutler.__main__ import main

    assert main(["fill", "--dry-run", "5"]) == 2
    assert "error: mistral: HTTP 503" in capsys.readouterr().err


# --- review: tags added, not replaced; signed amounts ---------------------------------


def test_a_tag_set_after_the_fill_read_the_document_stays(env):
    settings = env(PAPERLESS_FILL_MARKER_TAG="ai-processed")
    client = owner_paperless()
    read = client.document

    def document(document_id):
        current = read(document_id)
        # A user or a workflow tags the document while the model is asked.
        client.doc["tags"] = [*client.doc["tags"], 99]
        return current

    client.document = document
    run(settings, client, FillBackend([TEXT]))
    assert client.doc["tags"] == [3, 7, 99, 10, 11, 13]
    assert all("tags" not in fields for _, fields in client.patches)


def test_tags_go_in_by_patch_where_bulk_edit_is_refused(env, caplog):
    caplog.set_level(logging.WARNING)
    settings = env(PAPERLESS_FILL_MARKER_TAG="ai-processed")
    client = owner_paperless()
    client.tag_edit_error = PaperlessForbidden("HTTP 403: token rejected, check PAPERLESS_TOKEN")

    profile = run(settings, client, FillBackend([TEXT]))

    [(_, fields), (_, tags)] = client.patches
    assert fields["title"] == "Stromrechnung März" and "tags" not in fields
    assert tags == {"tags": [3, 7, 10, 11, 13]}
    assert [r.getMessage() for r in caplog.records] == ["paperless tags added by patch"]
    assert not client.created and (profile.archive / "a.pdf").exists()


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("-€12.50", "EUR-12.50"),
        ("-EUR 12.50", "EUR-12.50"),
        ("−€12.50", "EUR-12.50"),
        ("−12,50 EUR", "EUR-12.50"),
        ("EUR -12.50", "EUR-12.50"),
        ("-12.50 EUR", "EUR-12.50"),
        ("12,50- EUR", "EUR-12.50"),
        ("12,50−", "-12.50"),
        # Unchanged: positive amounts, parentheses, ranges, a dash between words.
        ("€12.50", "EUR12.50"),
        ("12,50 EUR", "EUR12.50"),
        ("(12.50 EUR)", "EUR12.50"),
        ("12-15 EUR", "EUR12.00"),
        ("Net - EUR 12.50", "EUR12.50"),
        ("Re-VAT 12.50 EUR", "EUR12.50"),
        ("-0,00 EUR", "EUR0.00"),
        # Whole amounts written with a dash for the cents stay positive.
        ("12,-", "12.00"),
        ("49,--", "49.00"),
        ("CHF 12.-", "CHF12.00"),
        ("120,- €", "EUR120.00"),
        ("1.234,-- EUR", "EUR1234.00"),
        ("50-Euro", "50.00"),
        ("12,50-15,00 EUR", "EUR12.50"),
        ("12,50--", "12.50"),
        ("12,- € - 15,- €", "EUR12.00"),
        ("10-12 €", "EUR10.00"),
        ("-12,- €", "EUR-12.00"),
    ],
)
def test_a_minus_before_the_currency_or_after_the_amount_counts(raw, expected):
    assert custom_value({"data_type": "monetary"}, raw) == expected
