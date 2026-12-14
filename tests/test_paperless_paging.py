"""PaperlessClient.documents_iter: a page at a time, no more than the caller takes."""

from __future__ import annotations

import httpx

from scanbutler.paperless import PaperlessClient


def paged_client(total: int):
    """A client against a document list of `total` documents, and the pages it asked for."""
    asked: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        asked.append(params)
        page, size = int(params["page"]), int(params["page_size"])
        ids = list(range(1 + (page - 1) * size, min(page * size, total) + 1))
        more = page * size < total
        return httpx.Response(200, json={"count": total, "next": "more" if more else None, "results": [{"id": i} for i in ids]})

    client = PaperlessClient("http://paperless.test:8000", "token")
    client._http = httpx.Client(base_url="http://paperless.test:8000", transport=httpx.MockTransport(handler))
    return client, asked


def test_documents_iter_reads_every_page_with_the_filter():
    client, asked = paged_client(250)
    assert [doc["id"] for doc in client.documents_iter({"ordering": "id"})] == list(range(1, 251))
    assert [params["page"] for params in asked] == ["1", "2", "3"]
    assert all(params["ordering"] == "id" for params in asked)


def test_documents_iter_fetches_no_page_the_caller_does_not_reach():
    client, asked = paged_client(20_000)
    taken = []
    for doc in client.documents_iter():
        taken.append(doc["id"])
        if len(taken) == 10:
            break
    assert taken == list(range(1, 11))
    assert len(asked) == 1
