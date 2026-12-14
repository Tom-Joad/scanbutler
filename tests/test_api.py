from __future__ import annotations

import io
import logging
import shutil
import socket
import threading
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from scanbutler import api, images
from scanbutler.config import Settings
from scanbutler.tokens import TokenError, TokenStore

PDF = b"%PDF-1.7\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
# What the tests' callback hosts resolve to; anything else doesn't resolve.
NAMES = {
    "recipe-app.lan": ["192.168.1.20"],
    "localhost": ["127.0.0.1", "::1"],
    "metadata.lan": ["169.254.169.254"],
    "both.lan": ["192.168.1.21", "169.254.169.254"],
}


def fake_dns(host, port, family=0, type=0, *args, **kwargs):
    if host not in NAMES:
        raise socket.gaierror(socket.EAI_NONAME, "not known")
    return [
        (socket.AF_INET6 if ":" in address else socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))
        for address in NAMES[host]
    ]


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", fake_dns)
    monkeypatch.setenv("WORK_DIR", str(tmp_path / "work"))
    monkeypatch.setenv("MISTRAL_API_KEY", "test")
    monkeypatch.setenv("API_ENABLED", "true")
    monkeypatch.setenv("API_MAX_UPLOAD_MB", "1")
    settings = Settings.from_env()
    jobs = api.Jobs(tmp_path / "work" / "api" / "jobs")
    tokens = TokenStore(tmp_path / "work" / "api" / "tokens.json")
    client = TestClient(api.create_app(settings, jobs, tokens))
    return settings, jobs, tokens, client


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def test_tokens_hashed_and_unique(tmp_path):
    store = TokenStore(tmp_path / "tokens.json")
    token = store.add("recipe-app")
    assert token.startswith("sb_")
    assert token not in (tmp_path / "tokens.json").read_text()
    assert store.check(token) == "recipe-app"
    assert store.check("sb_wrong") is None
    with pytest.raises(TokenError):
        store.add("recipe-app")
    with pytest.raises(TokenError):
        store.add("../evil")
    store.remove("recipe-app")
    assert store.check(token) is None


def test_settings_need_a_key_for_the_api(monkeypatch, tmp_path):
    from scanbutler.config import ConfigError

    monkeypatch.setenv("WORK_DIR", str(tmp_path))
    monkeypatch.setenv("API_ENABLED", "true")
    monkeypatch.setenv("STACKS_ENABLED", "false")
    monkeypatch.setenv("SCANNER_ENABLED", "false")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    with pytest.raises(ConfigError, match="api"):
        Settings.from_env()
    monkeypatch.setenv("MISTRAL_API_KEY", "x")
    assert Settings.from_env().profiles == ()


def test_no_token_no_access(setup):
    _, jobs, tokens, client = setup
    assert client.get("/api/v1/jobs").status_code == 401
    # The body of a caller without a token is never written anywhere.
    assert client.post("/api/v1/jobs", content=PDF).status_code == 401
    assert not jobs.root.exists()
    assert client.get("/api/v1/jobs", headers=auth("sb_nope")).status_code == 401
    tokens.add("recipe-app")
    assert client.get("/api/v1/jobs", headers={"Authorization": "Basic x"}).status_code == 401


def test_submit_status_and_owner(setup):
    _, jobs, tokens, client = setup
    mine, other = tokens.add("recipe-app"), tokens.add("other")
    answer = client.post("/api/v1/jobs", headers=auth(mine), content=PDF,
                         params={"filename": "Rezept.pdf", "callback_url": "http://recipe-app.lan/hook"})
    assert answer.status_code == 202
    job = answer.json()
    assert job["status"] == "queued" and job["filename"] == "Rezept.pdf"
    assert "owner" not in job and "callback_url" not in job
    assert answer.headers["location"] == f"/api/v1/jobs/{job['id']}"
    assert answer.headers["x-content-type-options"] == "nosniff"
    assert (jobs.folder(job["id"]) / "input.pdf").read_bytes() == PDF
    assert client.get(f"/api/v1/jobs/{job['id']}", headers=auth(mine)).json()["status"] == "queued"
    # Another program's token sees nothing of it.
    assert client.get(f"/api/v1/jobs/{job['id']}", headers=auth(other)).status_code == 404
    assert client.get("/api/v1/jobs", headers=auth(other)).json() == {"jobs": []}
    assert client.delete(f"/api/v1/jobs/{job['id']}", headers=auth(other)).status_code == 404
    assert client.get(f"/api/v1/jobs/{job['id']}/result.pdf", headers=auth(mine)).status_code == 409
    assert client.delete(f"/api/v1/jobs/{job['id']}", headers=auth(mine)).status_code == 204
    assert not jobs.folder(job["id"]).exists()


def test_refuses_odd_files(setup):
    _, jobs, tokens, client = setup
    token = tokens.add("recipe-app")
    answer = client.post("/api/v1/jobs", headers=auth(token), content=b"MZ\x90\x00")
    assert answer.status_code == 415
    big = PDF + b"0" * (2 << 20)
    assert client.post("/api/v1/jobs", headers=auth(token), content=big).status_code == 413

    def chunks():  # no Content-Length: the limit applies while streaming
        yield PDF
        for _ in range(3):
            yield b"0" * (1 << 20)

    assert client.post("/api/v1/jobs", headers=auth(token), content=chunks()).status_code == 413
    bad_hook = client.post("/api/v1/jobs", headers=auth(token), content=PDF,
                           params={"callback_url": "file:///etc/passwd"})
    assert bad_hook.status_code == 422
    # Nothing is left behind by refused uploads.
    assert [p.name for p in jobs.root.iterdir()] == []


def test_job_ids_are_checked(setup):
    _, _, tokens, client = setup
    token = tokens.add("recipe-app")
    assert client.get("/api/v1/jobs/..%2F..%2Fapi", headers=auth(token)).status_code == 404


def test_worker_runs_job_and_calls_back(setup):
    settings, jobs, tokens, client = setup
    token = tokens.add("recipe-app")
    job = client.post("/api/v1/jobs", headers=auth(token), content=PDF,
                      params={"filename": "r.pdf", "callback_url": "https://recipe-app.lan/hook"}).json()

    def run(job, folder, settings):
        (folder / "result.pdf").write_bytes(PDF)
        (folder / "result.json").write_text('{"pages": []}')
        return 2

    told = []
    worker = api.Worker(jobs, settings, threading.Event(), run=run, notify=told.append)
    assert worker.run_one()
    assert not worker.run_one()
    for thread in threading.enumerate():
        if thread.name == "api-callback":
            thread.join(5)
    done = client.get(f"/api/v1/jobs/{job['id']}", headers=auth(token)).json()
    assert done["status"] == "done" and done["pages"] == 2
    assert done["links"]["pdf"].endswith("/result.pdf")
    pdf = client.get(done["links"]["pdf"], headers=auth(token))
    assert pdf.status_code == 200 and pdf.content == PDF
    assert 'filename="r.pdf"' in pdf.headers["content-disposition"]
    assert told[0]["callback_url"] == "https://recipe-app.lan/hook"


def test_failed_job_keeps_the_error(setup):
    settings, jobs, tokens, client = setup
    token = tokens.add("recipe-app")
    job = client.post("/api/v1/jobs", headers=auth(token), content=PDF, params={"filename": "r.pdf"}).json()

    def run(job, folder, settings):
        raise RuntimeError("ocrmypdf failed in every mode")

    api.Worker(jobs, settings, threading.Event(), run=run, notify=lambda job: None).run_one()
    failed = client.get(f"/api/v1/jobs/{job['id']}", headers=auth(token)).json()
    assert failed["status"] == "failed" and "ocrmypdf" in failed["error"]


def test_job_interrupted_by_a_restart_runs_again(setup):
    # A save on the settings page stops the service and kills its OCR run:
    # the job must not end as failed, and nobody is told it did.
    settings, jobs, tokens, client = setup
    token = tokens.add("recipe-app")
    job = client.post("/api/v1/jobs", headers=auth(token), content=PDF, params={"filename": "r.pdf"}).json()
    stop = threading.Event()

    def run(job, folder, settings):
        stop.set()
        raise RuntimeError("the service is stopping")

    told = []
    worker = api.Worker(jobs, settings, stop, run=run, notify=told.append)
    assert worker.run_one()
    assert jobs.read(job["id"])["status"] == "running" and not told
    worker.recover()
    assert jobs.read(job["id"])["status"] == "queued"


def test_recover_and_clean(setup):
    settings, jobs, tokens, client = setup
    token = tokens.add("recipe-app")
    first = client.post("/api/v1/jobs", headers=auth(token), content=PDF).json()
    second = client.post("/api/v1/jobs", headers=auth(token), content=PDF).json()
    jobs.update(first["id"], status="running")
    old = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat().replace("+00:00", "Z")
    jobs.update(second["id"], status="done", finished_at=old)
    worker = api.Worker(jobs, settings, threading.Event())
    worker.recover()
    assert jobs.read(first["id"])["status"] == "queued"
    worker.clean()
    assert not jobs.folder(second["id"]).exists()
    assert jobs.folder(first["id"]).exists()


def test_callback_body_and_retries():
    calls = []

    class Answer:
        def __init__(self, code):
            self.status_code = code

    codes = iter([500, 502, 200])

    def post(url, json, timeout):
        calls.append(json)
        return Answer(next(codes))

    job = {"id": "a" * 32, "status": "done", "error": None, "callback_url": "https://recipe-app.lan/h"}
    api.notify(job, post=post, sleep=lambda s: None, resolve=fake_dns)
    assert len(calls) == 3
    assert calls[0]["status"] == "ok" and calls[0]["links"]["pdf"].endswith("/result.pdf")


def test_image_to_pdf_upright(tmp_path):
    src = tmp_path / "photo.jpg"
    image = Image.new("RGB", (400, 300), "white")
    exif = image.getexif()
    exif[0x0112] = 6  # rotated: the camera was held upright
    image.save(src, exif=exif)
    dst = tmp_path / "photo.pdf"
    images.to_pdf(src, dst)
    import pikepdf

    with pikepdf.open(dst) as pdf:
        box = pdf.pages[0].mediabox
        assert float(box[3]) > float(box[2])  # portrait after the EXIF turn


@pytest.mark.parametrize(
    "size, dpi, expected",
    [
        ((4000, 3000), (72, 72), 4000 / 11.7),  # phone photo: 72 dpi means nothing
        ((4000, 3000), None, 4000 / 11.7),
        ((2480, 3508), (300, 300), 300),  # an A4 scan at 300 dpi
        ((1000, 800), (96, 96), 150),  # small and low: at least 150
    ],
)
def test_image_resolution(tmp_path, size, dpi, expected):
    import pikepdf

    src = tmp_path / "in.png"
    Image.new("L", size, 255).save(src, dpi=dpi) if dpi else Image.new("L", size, 255).save(src)
    dst = tmp_path / "out.pdf"
    images.to_pdf(src, dst)
    with pikepdf.open(dst) as pdf:
        box = pdf.pages[0].mediabox
        long_side_pt = max(float(box[2]), float(box[3]))
    assert long_side_pt / 72 == pytest.approx(max(size) / expected, rel=0.01)


def test_sniff():
    assert api.sniff(b"%PDF-1.4") == "pdf"
    assert api.sniff(b"\xff\xd8\xff\xe0") == "jpg"
    assert api.sniff(b"RIFF\x00\x00\x00\x00WEBPVP8 ") == "webp"
    assert api.sniff(b"<html>") is None
    buffer = io.BytesIO()
    Image.new("L", (10, 10)).save(buffer, "PNG")
    assert api.sniff(buffer.getvalue()[:16]) == "png"


def test_mistral_errors_from_page_records(tmp_path):
    (tmp_path / "page-0001.json").write_text('{"page": 1, "image": "x", "lines_replaced": 2}')
    (tmp_path / "page-0002.json").write_text('{"page": 2, "error": "/ocr: HTTP 401"}')
    assert api.mistral_errors(tmp_path) == [(2, "/ocr: HTTP 401")]


def test_delete_and_worker_dont_race(setup):
    settings, jobs, tokens, client = setup
    token = tokens.add("recipe-app")
    job = client.post("/api/v1/jobs", headers=auth(token), content=PDF).json()
    # The program deletes the job right after the worker listed it as queued.
    assert jobs.delete_unless_running(job["id"])
    assert jobs.claim(job["id"]) is None
    ran = []
    worker = api.Worker(jobs, settings, threading.Event(), run=lambda *a: ran.append(a) or 1, notify=lambda j: None)
    assert not worker.run_one()
    assert ran == []
    # Once claimed, a job can't be deleted until it is done.
    other = client.post("/api/v1/jobs", headers=auth(token), content=PDF).json()
    assert jobs.claim(other["id"])["status"] == "running"
    assert client.delete(f"/api/v1/jobs/{other['id']}", headers=auth(token)).status_code == 409
    assert jobs.folder(other["id"]).exists()


def test_clean_removes_crash_leftovers(setup):
    import os
    import time as clock

    settings, jobs, tokens, client = setup
    token = tokens.add("recipe-app")
    job = client.post("/api/v1/jobs", headers=auth(token), content=PDF).json()
    jobs.root.mkdir(parents=True, exist_ok=True)
    upload = jobs.root / ".upload-0123456789abcdef"
    upload.write_bytes(b"half a file")
    half = jobs.root / ("f" * 32)
    half.mkdir()
    (half / "input.pdf").write_bytes(PDF)
    fresh = jobs.root / ".upload-fedcba9876543210"
    fresh.write_bytes(b"still arriving")
    old = clock.time() - 2 * 3600
    for path in (upload, half):
        os.utime(path, (old, old))
    api.Worker(jobs, settings, threading.Event()).clean()
    assert not upload.exists() and not half.exists()
    assert fresh.exists()  # an upload in progress stays
    assert jobs.folder(job["id"]).exists()  # a real job stays


def test_result_hours_has_a_floor(monkeypatch, tmp_path):
    from scanbutler.config import ConfigError

    monkeypatch.setenv("WORK_DIR", str(tmp_path))
    monkeypatch.setenv("MISTRAL_API_KEY", "x")
    monkeypatch.setenv("API_RESULT_HOURS", "0")
    with pytest.raises(ConfigError, match="API_RESULT_HOURS"):
        Settings.from_env()


def join_callbacks():
    for thread in threading.enumerate():
        if thread.name == "api-callback":
            thread.join(5)


def finished_job(client, jobs, tokens, callback_url="http://recipe-app.lan/hook", **params):
    token = tokens.add("recipe-app")
    job = client.post("/api/v1/jobs", headers=auth(token), content=PDF,
                      params={"callback_url": callback_url, **params}).json()
    (jobs.folder(job["id"]) / "result.pdf").write_bytes(PDF)
    (jobs.folder(job["id"]) / "result.json").write_text('{"pages": []}')
    return token, job["id"]


def test_an_owed_callback_is_recorded_until_sent(setup):
    settings, jobs, tokens, client = setup
    token, job_id = finished_job(client, jobs, tokens)
    release, told = threading.Event(), []

    def slow(job):
        release.wait(5)
        told.append(job["id"])

    worker = api.Worker(jobs, settings, threading.Event(), run=lambda *a: 1, notify=slow)
    assert worker.run_one()
    # Done, and the callback not sent yet: a restart now must not lose it.
    assert jobs.read(job_id)["callback_owed"] is True
    assert "callback_owed" not in client.get(f"/api/v1/jobs/{job_id}", headers=auth(token)).json()
    release.set()
    join_callbacks()
    assert told == [job_id] and jobs.read(job_id)["callback_owed"] is False


def test_an_owed_callback_is_sent_after_a_restart_once(setup):
    settings, jobs, tokens, client = setup
    token, owed = finished_job(client, jobs, tokens)
    jobs.update(owed, status="done", finished_at=api._now(), callback_owed=True)
    other = client.post("/api/v1/jobs", headers=auth(token), content=PDF,
                        params={"callback_url": "http://recipe-app.lan/hook"}).json()["id"]
    # Sent or given up before, and a job from a version without the field.
    jobs.update(other, status="failed", finished_at=api._now(), callback_owed=False)
    older = client.post("/api/v1/jobs", headers=auth(token), content=PDF,
                        params={"callback_url": "http://recipe-app.lan/hook"}).json()["id"]
    jobs.update(older, status="done", finished_at=api._now())

    told = []
    stop = threading.Event()
    stop.set()  # run() only starts up, then ends
    for _ in range(2):  # two restarts: sent once
        api.Worker(jobs, settings, stop, notify=lambda job: told.append(job["id"])).run()
        join_callbacks()
    assert told == [owed]
    assert jobs.read(owed)["callback_owed"] is False


def test_an_owed_callback_of_a_deleted_job_is_dropped(setup):
    settings, jobs, tokens, client = setup
    _, job_id = finished_job(client, jobs, tokens)
    jobs.update(job_id, status="done", callback_owed=True)
    worker = api.Worker(jobs, settings, threading.Event(), notify=lambda job: jobs.delete(job["id"]))
    worker.resend()
    join_callbacks()
    assert not jobs.folder(job_id).exists()  # not made again by the bookkeeping


@pytest.mark.parametrize(
    "url",
    [
        "http://recipe-app.lan/hook",
        "https://192.168.1.20:8443/hook?x=1",
        "http://[fd00::20]/hook",
        "http://recipe-app/hook",  # a Docker service name not up yet: checked when sending
        "http://localhost:9000/hook",  # with host networking, a program on the host
        "http://127.0.0.1:9000/hook",
    ],
)
def test_callback_urls_in_the_lan_are_taken(setup, url):
    _, jobs, tokens, client = setup
    token = tokens.add("recipe-app")
    answer = client.post("/api/v1/jobs", headers=auth(token), content=PDF, params={"callback_url": url})
    assert answer.status_code == 202
    assert jobs.read(answer.json()["id"])["callback_url"] == url


@pytest.mark.parametrize(
    "url",
    [
        "http://169.254.169.254/latest/meta-data/",  # the cloud metadata address
        "http://metadata.lan/",
        "http://both.lan/",  # one of its addresses is enough
        "http://[fe80::1]/",
        "http://[::ffff:169.254.169.254]/",
        "http://0.0.0.0:9000/",
        "http://[::]/",
        "http://224.0.0.1/",
        "http://localhost:8080/api/v1/jobs",  # Scanbutler itself
        "http://127.0.0.1:8080/",
        "http://[::1]:8080/",
        # Malformed: 422, never a 500.
        "http://recipe-app.lan:99999/",
        "http://recipe-app.lan:port/",
        "http://[::1/",
        "http:///hook",
        "ftp://recipe-app.lan/",
        "http://recipe app.lan/",
        "http://recipe-app.lan/hook\x7f",  # taken by urlsplit, refused by httpx
        "http://recipe-app.lan/\x00",
    ],
)
def test_callback_urls_scanbutler_must_not_post_to_are_refused(setup, url):
    _, jobs, tokens, client = setup
    token = tokens.add("recipe-app")
    answer = client.post("/api/v1/jobs", headers=auth(token), content=PDF, params={"callback_url": url})
    assert answer.status_code == 422
    assert not jobs.root.exists() or [p.name for p in jobs.root.iterdir()] == []


def test_numeric_host_forms_are_resolved_before_the_check():
    # 2852039166 is 169.254.169.254 written as one number; the resolver reads it so.
    with pytest.raises(api.CallbackRefused):
        api.check_callback("http://2852039166/")
    with pytest.raises(api.CallbackRefused):
        api.check_callback("http://127.1:8080/", own_port=8080)


def test_callback_is_checked_again_when_sending(caplog):
    # Accepted while the name didn't resolve; now it points at the metadata address.
    posts = []
    job = {"id": "a" * 32, "status": "done", "error": None, "callback_url": "http://metadata.lan/hook"}
    with caplog.at_level(logging.WARNING):
        api.notify(job, post=lambda *a, **k: posts.append(a), sleep=lambda s: None, resolve=fake_dns)
    assert posts == []
    assert any(r.getMessage() == "callback refused" for r in caplog.records)


def test_a_callback_url_httpx_refuses_gives_up_at_once(caplog):
    posts = []

    def post(url, json, timeout):
        posts.append(url)
        raise httpx.InvalidURL("Invalid non-printable ASCII character in URL")

    job = {"id": "a" * 32, "status": "done", "error": None, "callback_url": "https://recipe-app.lan/h"}
    with caplog.at_level(logging.WARNING):
        api.notify(job, post=post, sleep=lambda s: None, resolve=fake_dns)
    assert len(posts) == 1
    record = next(r for r in caplog.records if r.getMessage() == "callback failed")
    assert record.reason == "InvalidURL"


@pytest.mark.parametrize("which", ["result.pdf", "result.json"])
def test_results_of_a_job_removed_meanwhile_are_404(setup, monkeypatch, which):
    _, jobs, tokens, client = setup
    token, job_id = finished_job(client, jobs, tokens)
    jobs.update(job_id, status="done")
    real = api.Jobs.read

    def removed_after_the_check(self, job):
        found = real(self, job)
        shutil.rmtree(self.folder(job))  # the cleanup, or the program's own DELETE
        return found

    monkeypatch.setattr(api.Jobs, "read", removed_after_the_check)
    assert client.get(f"/api/v1/jobs/{job_id}/{which}", headers=auth(token)).status_code == 404


@pytest.mark.parametrize(
    "asked, first, last",
    [("bytes=5-", 5, len(PDF) - 1), ("bytes=2-9", 2, 9), ("bytes=-6", len(PDF) - 6, len(PDF) - 1), ("bytes=3-999", 3, len(PDF) - 1)],
)
def test_result_pdf_sends_one_byte_range(setup, asked, first, last):
    _, jobs, tokens, client = setup
    token, job_id = finished_job(client, jobs, tokens)
    jobs.update(job_id, status="done")
    part = client.get(f"/api/v1/jobs/{job_id}/result.pdf", headers={**auth(token), "Range": asked})
    assert part.status_code == 206
    assert part.content == PDF[first : last + 1]
    assert part.headers["content-range"] == f"bytes {first}-{last}/{len(PDF)}"
    assert part.headers["content-length"] == str(last - first + 1)
    assert part.headers["accept-ranges"] == "bytes"


@pytest.mark.parametrize("asked", [f"bytes={len(PDF)}-", "bytes=-0"])
def test_a_range_past_the_end_is_416(setup, asked):
    _, jobs, tokens, client = setup
    token, job_id = finished_job(client, jobs, tokens)
    jobs.update(job_id, status="done")
    answer = client.get(f"/api/v1/jobs/{job_id}/result.pdf", headers={**auth(token), "Range": asked})
    assert answer.status_code == 416
    assert answer.headers["content-range"] == f"bytes */{len(PDF)}"


@pytest.mark.parametrize("asked", ["bytes=0-1,5-6", "bytes=9-2", "items=0-1", "bytes=x-"])
def test_several_or_malformed_ranges_get_the_whole_file(setup, asked):
    _, jobs, tokens, client = setup
    token, job_id = finished_job(client, jobs, tokens)
    jobs.update(job_id, status="done")
    whole = client.get(f"/api/v1/jobs/{job_id}/result.pdf", headers={**auth(token), "Range": asked})
    assert whole.status_code == 200 and whole.content == PDF
    assert "content-range" not in whole.headers
    assert whole.headers["last-modified"].endswith(" GMT")


def test_result_pdf_keeps_its_name_and_length(setup):
    _, jobs, tokens, client = setup
    token, job_id = finished_job(client, jobs, tokens, filename="Größe.pdf")
    jobs.update(job_id, status="done")
    pdf = client.get(f"/api/v1/jobs/{job_id}/result.pdf", headers=auth(token))
    assert pdf.status_code == 200 and pdf.content == PDF
    assert pdf.headers["content-type"] == "application/pdf"
    assert pdf.headers["content-length"] == str(len(PDF))
    assert pdf.headers["content-disposition"] == "attachment; filename*=utf-8''Gr%C3%B6%C3%9Fe.pdf"
    answer = client.get(f"/api/v1/jobs/{job_id}/result.json", headers=auth(token))
    assert answer.json() == {"pages": []} and answer.headers["content-type"] == "application/json"


def test_a_job_for_a_provider_held_at_start_fails_without_asking_it(setup):
    from scanbutler.pause import PauseGates

    settings, jobs, tokens, client = setup
    token = tokens.add("recipe-app")
    job = client.post("/api/v1/jobs", headers=auth(token), content=PDF, params={"filename": "r.pdf"}).json()
    gates = PauseGates.per_provider(1800)
    reason = "mistral: the API key was refused (HTTP 401) at start; set a new key under Settings"
    gates.get(settings.api_provider).hold(reason)

    def run(job, folder, settings):
        raise AssertionError("the held provider must not be asked")

    api.Worker(jobs, settings, threading.Event(), run=run, notify=lambda job: None, gates=gates).run_one()
    failed = client.get(f"/api/v1/jobs/{job['id']}", headers=auth(token)).json()
    assert failed["status"] == "failed" and failed["error"] == reason


def _hints(caplog):
    return [r for r in caplog.records if r.getMessage() == "forwarded headers are believed from every address"]


def test_forwarded_headers_from_anyone_are_hinted_at_once(setup, caplog):
    settings, jobs, tokens, client = setup
    assert settings.web_trusts_every_proxy
    caplog.set_level(logging.INFO, logger="scanbutler")
    client.get("/health")
    assert not _hints(caplog)  # no header, no hint
    for _ in range(3):
        client.get("/health", headers={"X-Forwarded-For": "203.0.113.7", "X-Forwarded-Proto": "https"})
    hints = _hints(caplog)
    assert len(hints) == 1 and hints[0].levelname == "INFO"
    assert "WEB_TRUSTED_PROXIES" in hints[0].hint
    assert "203.0.113.7" not in caplog.text and "testclient" not in caplog.text


def test_no_hint_when_the_proxy_is_named(monkeypatch, tmp_path, caplog):
    monkeypatch.setenv("WORK_DIR", str(tmp_path / "work"))
    monkeypatch.setenv("MISTRAL_API_KEY", "test")
    monkeypatch.setenv("WEB_TRUSTED_PROXIES", "10.0.0.2")
    settings = Settings.from_env()
    assert not settings.web_trusts_every_proxy
    caplog.set_level(logging.INFO, logger="scanbutler")
    TestClient(api.create_app(settings)).get("/health", headers={"X-Forwarded-For": "203.0.113.7"})
    assert not _hints(caplog)
