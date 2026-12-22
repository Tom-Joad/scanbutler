"""Hand finished PDFs to Paperless-ngx through its REST API.

Paperless consumes uploads asynchronously: the upload returns a task id, and
the task tells later whether a document was created or why not (for example
a duplicate). Only a confirmed document counts as done.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx

from .provider import http_client

log = logging.getLogger(__name__)


class PaperlessError(RuntimeError):
    """Paperless rejected the document; retrying the same file won't help."""


class DuplicateFile(PaperlessError):
    """The file is already in Paperless: in our upload ledger, or Paperless said so.

    `checked_before_upload` is true when the ledger caught it, before any OCR
    or upload took place.
    """

    def __init__(self, message: str, document: int | None, checked_before_upload: bool) -> None:
        super().__init__(message)
        self.document = document
        self.checked_before_upload = checked_before_upload


_DUPLICATE = re.compile(r"\bduplicate\b", re.IGNORECASE)
_DOCUMENT_ID = re.compile(r"\(#(\d+)\)")


def duplicate_of(message: str, filename: str = "") -> int | None | bool:
    """For a task message about a duplicate: the existing document's id (None if
    Paperless didn't name one); False for any other message.

    Paperless's messages name the uploaded file: `filename` is taken out
    first, as "duplicate" or "(#5)" may be part of it.
    """
    if filename:
        message = message.replace(filename, " ")
    if not _DUPLICATE.search(message):
        return False
    # The last one: the existing document's title comes before its id.
    found = _DOCUMENT_ID.findall(message)
    return int(found[-1]) if found else None


class PaperlessUnavailable(RuntimeError):
    """Paperless can't be reached or refuses the token; try again later.

    `maybe_received`: Paperless may have acted on the request all the same,
    only its answer didn't arrive.
    """

    def __init__(self, message: str, maybe_received: bool = False) -> None:
        super().__init__(message)
        self.maybe_received = maybe_received


class PaperlessForbidden(PaperlessUnavailable):
    """HTTP 403: the token's user may not do this.

    Waited out like any refusal of the token, except where a caller knows that
    waiting won't help (the fill's lists, fill.py).
    """


# The task format changed with Paperless-ngx 3: "status" became lower case,
# "result" became "result_data" and "related_document" became
# "related_document_ids". These helpers read both formats.


def task_status(task: dict) -> str:
    return str(task.get("status", "")).upper()


def task_document_id(task: dict) -> int | None:
    candidates = [
        (task.get("result_data") or {}).get("document_id") if isinstance(task.get("result_data"), dict) else None,
        (task.get("related_document_ids") or [None])[0],
        task.get("related_document"),
    ]
    for value in candidates:
        if value is not None and str(value).isdigit():
            return int(value)
    return None


def task_message(task: dict) -> str:
    for key in ("result", "result_data", "status_display"):
        value = task.get(key)
        if value:
            # Room for a long file name, which Paperless puts first, twice.
            return str(value)[:1000]
    return "no details from Paperless"


def client_for(target) -> "PaperlessClient":
    """A client that acts as the user of a Paperless input (a config.PaperlessTarget)."""
    return PaperlessClient(target.url, target.token, token_setting=target.token_setting)


class PaperlessClient:
    def __init__(self, url: str, token: str, timeout: float = 120.0, token_setting: str = "PAPERLESS_TOKEN") -> None:
        self._token_setting = token_setting
        self._http = http_client(
            url.rstrip("/"),
            timeout=httpx.Timeout(timeout, connect=15.0),
            headers={"Authorization": f"Token {token}", "Accept": "application/json"},
        )

    def close(self) -> None:
        self._http.close()

    def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            response = self._http.request(method, path, **kwargs)
        except httpx.TransportError as exc:
            sent = not isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.UnsupportedProtocol))
            raise PaperlessUnavailable(f"{type(exc).__name__}: {exc}", maybe_received=sent) from exc
        if 300 <= response.status_code < 400:
            # Where to isn't named: a login page's address may carry a token.
            raise PaperlessUnavailable(f"HTTP {response.status_code}: redirected, by a login page or to https; check Paperless's address")
        if response.status_code in (401, 403):
            kind = PaperlessForbidden if response.status_code == 403 else PaperlessUnavailable
            raise kind(f"HTTP {response.status_code}: token rejected, check {self._token_setting}")
        if response.status_code >= 500:
            raise PaperlessUnavailable(f"HTTP {response.status_code}: {response.text[:200]}", maybe_received=True)
        if response.status_code >= 400:
            raise PaperlessError(f"{path}: HTTP {response.status_code}: {response.text[:300]}")
        return response

    def _json(self, method: str, path: str, **kwargs: Any) -> Any:
        """The answer's JSON. Anything else, such as a login page, isn't Paperless's: the file waits."""
        response = self._request(method, path, **kwargs)
        try:
            return response.json()
        except ValueError:
            raise PaperlessUnavailable(
                f"{path}: the answer is not Paperless's (no JSON); check its address and what is in front of it", maybe_received=True
            ) from None

    def reachable(self) -> bool:
        """Whether Paperless answers at all, after a request that failed: an outage, or only that one request?"""
        try:
            self._request("GET", "/api/documents/", params={"page_size": 1, "truncate_content": "true"})
        except (PaperlessForbidden, PaperlessError):
            return True
        except PaperlessUnavailable:
            return False
        return True

    def upload(self, pdf: Path, filename: str, tags: list[int]) -> str:
        """Start consumption of `pdf`; returns the consumption task id."""
        # A list value becomes one form field per tag, as the API expects.
        data = {"tags": [str(tag) for tag in tags]} if tags else {}
        with pdf.open("rb") as handle:
            task_id = self._json(
                "POST",
                "/api/documents/post_document/",
                files={"document": (filename, handle, "application/pdf")},
                data=data,
            )
        if not isinstance(task_id, str) or not task_id:
            raise PaperlessError(f"unexpected upload answer: {str(task_id)[:200]}")
        return task_id

    def set_content(self, document_id: int, content: str) -> None:
        """Replace the document's text content (what Paperless shows and indexes)."""
        self.update_document(document_id, {"content": content})

    def document(self, document_id: int) -> dict:
        """One document with its content, title, tags, correspondent, type, date and custom fields."""
        return self._json("GET", f"/api/documents/{document_id}/")

    def update_document(self, document_id: int, fields: dict) -> None:
        """Change the given fields of a document; tags and custom_fields replace the whole list."""
        self._request("PATCH", f"/api/documents/{document_id}/", json=fields)

    def create(self, kind: str, name: str, share_with: tuple[int, ...] = ()) -> dict:
        """A new tag, correspondent or document type, which Paperless won't assign on its own.

        It belongs to the token's user; `share_with` users may see and change it too.
        """
        # matching_algorithm 0 is "none": Paperless's auto-matching leaves it alone.
        body: dict[str, Any] = {"name": name, "matching_algorithm": 0}
        if share_with:
            users = {"users": list(share_with), "groups": []}
            body["set_permissions"] = {"view": users, "change": users}
        return self._json("POST", f"/api/{kind}/", json=body)

    def custom_fields(self) -> list[dict]:
        return self._all("/api/custom_fields/")

    def task(self, task_id: str) -> dict | None:
        result = self._json("GET", "/api/tasks/", params={"task_id": task_id})
        items = result.get("results", []) if isinstance(result, dict) else result
        return items[0] if items else None

    def _pages(self, path: str, params: dict | None = None) -> Iterator[dict]:
        """The items of a paginated list endpoint, a page at a time: a caller that stops early fetches no further pages."""
        page = 1
        while True:
            result = self._json("GET", path, params={**(params or {}), "page": page, "page_size": 100})
            yield from result.get("results", [])
            if not result.get("next"):
                return
            page += 1

    def _all(self, path: str, params: dict | None = None) -> list[dict]:
        """Every item of a paginated list endpoint."""
        return list(self._pages(path, params))

    def documents(self, params: dict | None = None) -> list[dict]:
        """Every document the token may see that matches the filter `params`."""
        return self._all("/api/documents/", params)

    def documents_iter(self, params: dict | None = None) -> Iterator[dict]:
        """documents(), a page at a time: a caller that stops early fetches no further pages."""
        return self._pages("/api/documents/", params)

    def modify_tags(self, document_ids: list[int], add: list[int], remove: list[int]) -> None:
        """Add and remove tags on many documents in one request; their other tags stay."""
        body = {"documents": document_ids, "method": "modify_tags", "parameters": {"add_tags": add, "remove_tags": remove}}
        self._request("POST", "/api/documents/bulk_edit/", json=body)

    def objects(self, kind: str, full_perms: bool = True) -> list[dict]:
        """Every object of `kind` (tags, correspondents, document_types) the
        token may see; with `full_perms` also its owner and permissions, which take Paperless longer."""
        return self._all(f"/api/{kind}/", {"full_perms": "true"} if full_perms else None)

    def tags(self) -> list[dict]:
        return self.objects("tags")

    def user_ids(self) -> list[int]:
        return [user["id"] for user in self._all("/api/users/")]

    def set_permissions(
        self, kind: str, ids: list[int], owner: int | None, view_users: list[int] = (), change_users: list[int] = ()
    ) -> None:
        """Replace owner and permissions of the given objects of `kind` in one call."""
        self._request(
            "POST",
            "/api/bulk_edit_objects/",
            json={
                "objects": list(ids),
                "object_type": kind,
                "operation": "set_permissions",
                "owner": owner,
                "merge": False,
                "permissions": {
                    "view": {"users": list(view_users), "groups": []},
                    "change": {"users": list(change_users), "groups": []},
                },
            },
        )

    def set_tag_permissions(
        self, ids: list[int], owner: int | None, view_users: list[int] = (), change_users: list[int] = ()
    ) -> None:
        self.set_permissions("tags", ids, owner, view_users, change_users)

    # Paperless lists a task as soon as the upload is accepted; one it still
    # doesn't know after this long is gone (e.g. its database was restored).
    UNKNOWN_TASK_SECONDS = 180

    def wait(self, task_id: str, poll_seconds: float, max_wait_seconds: float) -> dict | None:
        """The finished task, or None if it is still running after max_wait_seconds.

        TaskUnknown if Paperless doesn't list the task for UNKNOWN_TASK_SECONDS,
        or until the deadline if that comes first.
        """
        deadline = time.monotonic() + max_wait_seconds
        unknown_since = None
        while True:
            task = self.task(task_id)
            now = time.monotonic()
            if task is None:
                unknown_since = now if unknown_since is None else unknown_since
                if now - unknown_since >= self.UNKNOWN_TASK_SECONDS or now > deadline:
                    raise TaskUnknown(f"Paperless does not know task {task_id}")
            else:
                unknown_since = None
                if task_status(task) in ("SUCCESS", "FAILURE", "REVOKED"):
                    return task
            if now > deadline:
                return None
            time.sleep(poll_seconds)


class TaskUnknown(PaperlessUnavailable):
    """Paperless doesn't list the task, as opposed to one still running.

    A PaperlessUnavailable, so a caller that doesn't handle it simply tries again later.
    """
