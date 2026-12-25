"""Every address of the app, called without a login.

The addresses come from the app itself, so a new route is checked the day it
is written. What answers without a login is listed in PUBLIC, and only that.

Every part is on: the interface, the API and the Sources page.
"""

from __future__ import annotations

import re

import pytest
from fastapi.routing import iter_route_contexts
from fastapi.testclient import TestClient
from starlette.routing import Mount, Route

from scanbutler import api, web
from scanbutler.accounts import Accounts
from scanbutler.tokens import TokenStore

from .test_ingress_web import box, fetcher  # noqa: F401 - fixtures


@pytest.fixture
def app(fetcher, tmp_path):  # noqa: F811
    settings = fetcher.settings
    ui = web.WebUI(settings, Accounts(settings.work_dir / "web"), web.StatusSource(), ingress=fetcher)
    return api.create_app(settings, api.Jobs(tmp_path / "jobs"), TokenStore(tmp_path / "tokens.json"), web=ui)


@pytest.fixture
def add_user(fetcher):  # noqa: F811
    return lambda app: Accounts(fetcher.settings.work_dir / "web").add_user("anna", "correct horse battery")


# (method, path) as the app declares them; a mounted folder is ("MOUNT", path).
PUBLIC = {
    ("GET", "/health"),
    ("GET", "/api/v1/health"),  # says nothing but "up"
    ("GET", "/login"),
    ("GET", "/api/status"),
    ("GET", "/api/login"),
    ("POST", "/api/session"),
    ("DELETE", "/api/session"),
    ("POST", "/api/session/passkey/options"),
    ("POST", "/api/session/passkey"),
    ("MOUNT", "/static"),
}
# The CSRF header, or every change is refused for the wrong reason.
HEADERS = {"X-Scanbutler": "1"}


def addresses(routes, prefix: str = "") -> set[tuple[str, str]]:
    """Every (method, path), also those of included routers and mounted apps."""
    found = set()
    # app.routes alone hides the routes of an included router (FastAPI 0.167).
    for route in iter_route_contexts(routes):
        kind, path = route.original_route, prefix + ("?" if route.path is None else route.path)
        if isinstance(kind, Mount) and kind.routes:  # another app or router: its own addresses
            found |= addresses(kind.routes, path)
        elif isinstance(kind, Mount):
            found.add(("MOUNT", path))
        elif isinstance(kind, Route) and route.methods:
            # HEAD comes with GET and runs the same code.
            found |= {(m, path) for m in route.methods if m != "HEAD" or "GET" not in route.methods}
        else:
            # A web socket or a kind this test doesn't know: never skip it silently.
            found.add((type(kind).__name__, path))
    return found


def all_addresses(app) -> set[tuple[str, str]]:
    found = addresses(app.routes)
    # app.frontend() folders are not in app.routes, and only this private list
    # names them (FastAPI 0.167; not those of an included router).
    if getattr(app.router, "_low_priority_routes", None):
        found.add(("FRONTEND", "app.frontend()"))
    return found


def refused(client: TestClient, method: str, path: str) -> str | None:
    """None when the address asks for a login, otherwise what it answered."""
    if method not in {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}:
        return "can't be called by this test: check it by hand, then list it in PUBLIC"
    answer = client.request(method, re.sub(r"\{[^}]*\}", "1", path), json={}, follow_redirects=False)
    to_login = answer.status_code in (302, 303) and answer.headers["location"] == "/login"
    if answer.status_code == 401 or to_login:
        return None
    return f"answered {answer.status_code}"


@pytest.mark.parametrize("with_user", [True, False], ids=["with a user", "before the first user"])
def test_every_address_needs_a_login(app, add_user, with_user):
    if with_user:
        add_user(app)
    with TestClient(app):  # runs the app's start-up
        found = all_addresses(app)
        assert PUBLIC <= found, f"in PUBLIC, but not in the app: {PUBLIC - found}"
        checked = found - PUBLIC
        assert checked, "no address found: the test looks in the wrong place"
        open_ones = {}
        for i, (method, path) in enumerate(sorted(checked)):
            # A new address each time, or the throttle for missing keys answers 429.
            client = TestClient(app, headers=HEADERS, client=(f"client-{i}", 1), raise_server_exceptions=False)
            if why := refused(client, method, path):
                open_ones[f"{method} {path}"] = why
    assert not open_ones, open_ones
