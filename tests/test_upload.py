"""Documents sent from the browser's upload page and by API programs into an input's inbox."""

from __future__ import annotations

import errno
import io
import json
import socket
import threading
import time

import pikepdf
import pytest
import uvicorn
from fastapi.testclient import TestClient
from PIL import Image

from scanbutler import api, web
from scanbutler import accounts as accounts_module
from scanbutler.__main__ import main
from scanbutler.accounts import Accounts
from scanbutler.config import Settings
from scanbutler.ingress import deliver as deliver_module
from scanbutler.ingress import upload
from scanbutler.ingress.deliver import active_targets, deliver
from scanbutler.tokens import TokenStore

PDF = b"%PDF-1.7\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
HEIC = b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic" + bytes(100)
PASSWORD = "correct horse battery"


def picture(size=(400, 300), kind="JPEG", colour="white", orientation=None) -> bytes:
    exif = Image.Exif()
    if orientation:
        exif[0x0112] = orientation
    out = io.BytesIO()
    Image.new("RGB", size, colour).save(out, kind, exif=exif)
    return out.getvalue()


@pytest.fixture
def settings(tmp_path, monkeypatch) -> Settings:
    monkeypatch.setattr(accounts_module, "_N", 2**8)
    for name, value in {
        "WORK_DIR": tmp_path / "work", "DATA_DIR": tmp_path / "data", "MISTRAL_API_KEY": "test",
        "API_ENABLED": "true", "API_MAX_UPLOAD_MB": "1", "SCANNER_ENABLED": "true",
    }.items():
        monkeypatch.setenv(name, str(value))
    return Settings.from_env()


@pytest.fixture
def tokens(settings) -> TokenStore:
    return TokenStore(settings.work_dir / "api" / "tokens.json")


@pytest.fixture
def app(settings, tokens):
    accounts = Accounts(settings.work_dir / "web")
    accounts.add_user("anna", PASSWORD)
    accounts.add_user("ben", PASSWORD)
    return api.create_app(settings, api.Jobs(settings.work_dir / "api" / "jobs"), tokens, web.WebUI(settings, accounts, web.StatusSource()))


@pytest.fixture
def client(app) -> TestClient:
    """The browser of a user who is not the admin."""
    client = TestClient(app, headers={"X-Scanbutler": "1"})
    assert client.post("/api/session", json={"username": "ben", "password": PASSWORD}).status_code == 200
    return client


def inbox(settings) -> list[str]:
    folder = settings.profile("scanner").inbox
    return sorted(p.name for p in folder.iterdir()) if folder.exists() else []


def nothing_left(settings) -> bool:
    return inbox(settings) == [] and list((settings.work_dir / "tmp").glob("*")) == []


def send(client, content, filename="a.pdf", target="scanner", **params):
    return client.post("/api/upload", params={"target": target, "filename": filename, **params}, content=content)


def boxes(path) -> list[tuple[int, int]]:
    with pikepdf.open(path) as pdf:
        return [(round(float(p.mediabox[2])), round(float(p.mediabox[3]))) for p in pdf.pages]


# ---- deliver ---------------------------------------------------------------


def test_deliver_never_replaces_and_makes_names_safe(settings, tmp_path):
    assert active_targets(settings) == ["scanner"]
    first = deliver(settings, "scanner", "../../x:y.PDF", PDF)
    assert first.parent == settings.profile("scanner").inbox and first.suffix == ".pdf"
    source = tmp_path / "source"
    source.write_bytes(PDF + b"2")
    second = deliver(settings, "scanner", "../../x:y.PDF", source)
    assert second != first and first.read_bytes() == PDF and second.read_bytes() == PDF + b"2"
    assert len(inbox(settings)) == 2 and source.exists()
    with pytest.raises(ValueError):
        deliver(settings, "stacks", "a.pdf", PDF)


# ---- the web route ---------------------------------------------------------


def test_page_and_choices(client):
    page = client.get("/upload")
    assert page.status_code == 200 and "/static/upload.js" in page.text
    assert "style=" not in page.text and "<script>" not in page.text  # the CSP allows neither
    assert client.get("/static/upload.js").status_code == 200
    assert client.get("/api/upload").json() == {"targets": [{"id": "scanner", "label": "Scan"}], "max_mb": 1}


def test_web_upload(client, settings):
    answer = send(client, PDF, "Invoice.pdf")
    assert answer.status_code == 202 and answer.json() == {"target": "scanner", "name": "Invoice.pdf"}
    assert (settings.profile("scanner").inbox / "Invoice.pdf").read_bytes() == PDF
    assert send(client, PDF, "Invoice.pdf").json()["name"] == "Invoice (2).pdf"
    assert send(client, PDF, "").json()["name"] == "Document.pdf"
    assert send(client, PDF, "C:\\scans\\v1.2").json()["name"] == "v1.2.pdf"
    assert not list((settings.work_dir / "tmp").iterdir())


def test_web_upload_works_with_the_api_off(settings, app, monkeypatch):
    monkeypatch.setenv("API_ENABLED", "false")
    off = Settings.from_env()
    bare = TestClient(api.create_app(off, web=web.WebUI(off, Accounts(off.work_dir / "web"), web.StatusSource())), headers={"X-Scanbutler": "1"})
    bare.post("/api/session", json={"username": "anna", "password": PASSWORD})
    assert send(bare, PDF).status_code == 202
    assert bare.post("/api/v1/documents", content=PDF).status_code == 404


def test_web_upload_needs_login_and_header(app, client, settings, tokens):
    token = tokens.add("app", ["scanner"])
    stranger = TestClient(app, headers={"X-Scanbutler": "1", "Authorization": f"Bearer {token}"})
    assert send(stranger, PDF).status_code == 401
    client.headers.pop("X-Scanbutler")
    assert send(client, PDF).status_code == 403
    assert inbox(settings) == [] and not (settings.work_dir / "tmp").exists()


@pytest.mark.parametrize(
    ("target", "content", "status", "said"),
    [
        ("scanner", b"<html>", 415, "send a PDF"),
        ("scanner", HEIC, 415, "HEIC"),
        ("scanner", b"", 422, "empty"),
        ("scanner", b"%PDF-" + bytes(2**20), 413, "larger than 1 MB"),
        ("scanner", b"\xff\xd8\xff\xe0 not a picture", 422, "not a readable image"),
        ("scanner", picture((2000, 2000), colour="red")[:3000], 422, "damaged"),
        ("paperless", PDF, 409, "not switched on"),
        ("stacks", PDF, 422, "unknown target"),
        ("", PDF, 422, "unknown target"),
        ("../x", PDF, 422, "unknown target"),
    ],
)
def test_refused(client, settings, target, content, status, said):
    answer = send(client, content, target=target)
    assert answer.status_code == status and said in answer.json()["detail"]
    assert nothing_left(settings)


def test_chunked_body_is_cut_at_the_limit(client, settings):
    answer = send(client, (b"%PDF-" + bytes(2**16) for _ in range(40)))
    assert answer.status_code == 413 and nothing_left(settings)


def test_photo_is_upright_in_the_pdf(client, settings):
    # A phone stores a portrait photo sideways, with the turn in its EXIF data.
    assert send(client, picture((400, 300), orientation=6), "IMG_1.JPG").json()["name"] == "IMG_1.pdf"
    ((width, height),) = boxes(settings.profile("scanner").inbox / "IMG_1.pdf")
    assert height > width


def test_images_become_one_document_in_order(client, settings):
    images = [picture((400, 300)), picture((300, 400), "PNG"), picture((400, 300), orientation=8)]
    sizes = ",".join(str(len(i)) for i in images)
    answer = send(client, b"".join(images), "first.jpg", parts=sizes)
    assert answer.status_code == 202 and answer.json()["name"] == "first.pdf"
    shapes = ["wide" if w > h else "tall" for w, h in boxes(settings.profile("scanner").inbox / "first.pdf")]
    assert shapes == ["wide", "tall", "tall"]


@pytest.mark.parametrize("parts", ["1,2", "0,5", "-1", "a", "1,,2", "1," * 200 + "1", "٣"])
def test_wrong_parts(client, settings, parts):
    assert send(client, picture(), parts=parts).status_code == 422
    assert nothing_left(settings)


def test_only_images_are_combined(client, settings):
    photo = picture()
    answer = send(client, photo + PDF, parts=f"{len(photo)},{len(PDF)}")
    assert answer.status_code == 422 and "file 2 of 2: only images" in answer.json()["detail"]
    assert nothing_left(settings)


@pytest.mark.parametrize(("number", "status"), [(errno.ENOSPC, 507), (errno.EDQUOT, 507), (errno.EACCES, 503)])
def test_disk_problems(client, settings, monkeypatch, number, status):
    def broken(*_):
        raise OSError(number, "no", str(settings.work_dir))

    monkeypatch.setattr(deliver_module.os, "fsync", broken)  # the inbox
    answer = send(client, PDF)
    assert answer.status_code == status and str(settings.work_dir) not in answer.text
    assert nothing_left(settings)
    monkeypatch.undo()
    monkeypatch.setattr(upload.images, "to_pdf", broken)  # the work folder
    assert send(client, picture()).status_code == status
    assert nothing_left(settings)


# ---- the API ---------------------------------------------------------------


def post(client, token, content=PDF, **params):
    return client.post("/api/v1/documents", params=params, content=content, headers={"Authorization": f"Bearer {token}"})


def test_api_document(app, settings, tokens):
    client = TestClient(app)
    token = tokens.add("app", ["scanner", "paperless"])
    answer = post(client, token, target="scanner", filename="Letter.pdf")
    assert answer.status_code == 202 and answer.json() == {"target": "scanner", "name": "Letter.pdf"}
    assert inbox(settings) == ["Letter.pdf"]
    assert post(client, token, target="paperless").status_code == 409
    assert post(client, token, target="nope").status_code == 422
    assert post(client, token).status_code == 422
    assert post(client, token, HEIC, target="scanner").status_code == 415
    assert post(client, "sb_wrong", target="scanner").status_code == 401
    # The browser's session is no way in here.
    assert client.post("/api/v1/documents?target=scanner", content=PDF).status_code == 401


def test_api_token_needs_the_target(app, settings, tokens):
    client = TestClient(app)
    old, other = tokens.add("old"), tokens.add("other", ["paperless"])
    answer = post(client, old, target="scanner")
    assert answer.status_code == 403 and "documentbutler token targets old" in answer.json()["detail"]
    answer = post(client, other, target="scanner")
    assert answer.status_code == 403 and "paperless" in answer.json()["detail"]
    assert not (settings.work_dir / "tmp").exists()  # the body was never written
    # The jobs work with any token, as before.
    for token in (old, other):
        assert client.post("/api/v1/jobs", content=PDF, headers={"Authorization": f"Bearer {token}"}).status_code == 202
    tokens.set_targets("old", ["scanner"])  # without a restart
    assert post(client, old, target="scanner").status_code == 202


# ---- a client that goes away -------------------------------------------------


@pytest.fixture
def port(app):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        number = probe.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=number, log_config=None))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    until(lambda: server.started)
    yield number
    server.should_exit = True
    thread.join(5)


def until(condition, seconds=5):
    end = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.02)


@pytest.mark.parametrize("framing", ["Content-Length: 5000", "Transfer-Encoding: chunked"])
def test_cut_off_upload_delivers_nothing(port, settings, tokens, framing, caplog):
    caplog.set_level("INFO")
    token = tokens.add("app", ["scanner"])
    body = PDF if "Length" in framing else f"{len(PDF):x}\r\n".encode() + PDF + b"\r\n"
    tmp = settings.work_dir / "tmp"
    with socket.create_connection(("127.0.0.1", port)) as connection:
        connection.sendall(
            f"POST /api/v1/documents?target=scanner HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {token}\r\n{framing}\r\n\r\n".encode() + body
        )
        until(lambda: tmp.exists() and list(tmp.glob("*/upload")))
    until(lambda: not list(tmp.iterdir()))
    until(lambda: "upload cut off" in caplog.text)
    assert nothing_left(settings)
    assert not [r for r in caplog.records if r.levelname == "ERROR"]


# ---- tokens ----------------------------------------------------------------


def test_token_commands(settings, tokens, capsys):
    assert main(["token", "add", "app", "--targets", "paperless, scanner"]) == 0
    assert tokens.find(capsys.readouterr().out.strip()).targets == ("paperless", "scanner")
    assert main(["token", "add", "plain"]) == 0
    capsys.readouterr()
    assert main(["token", "list"]) == 0
    lines = [line.split("\t") for line in capsys.readouterr().out.splitlines()]
    assert [(line[0], line[2]) for line in lines] == [("app", "paperless,scanner"), ("plain", "no targets")]
    assert main(["token", "targets", "app", "none"]) == 0
    assert main(["token", "targets", "plain", "paperless-2"]) == 0
    assert [t.targets for t in tokens.tokens()] == [(), ("paperless-2",)]
    assert main(["token", "targets", "app", "stacks"]) == 2
    assert main(["token", "targets", "nobody", "scanner"]) == 2
    assert main(["token", "add", "new", "--targets", "nope"]) == 2
    assert [t.name for t in tokens.tokens()] == ["app", "plain"]


def test_tokens_file_of_other_versions(tmp_path):
    path = tmp_path / "tokens.json"
    store = TokenStore(path)
    token = store.add("app", ["scanner"])
    data = json.loads(path.read_text())
    # Version 2.7 reads these three and ignores the rest.
    assert {"name", "sha256", "created_at"} <= set(data["tokens"][0])
    for stored, expected in ((None, ()), ("scanner", ()), ({"scanner": 1}, ()), (["scanner", "later", 5], ("scanner",))):
        data["tokens"][0]["targets"] = stored
        path.write_text(json.dumps(data))
        assert TokenStore(path).find(token).targets == expected
    del data["tokens"][0]["targets"]
    path.write_text(json.dumps(data))
    assert TokenStore(path).find(token).targets == ()
