"""Boundary answers that don't fit the schema (a local server without strict JSON schemas)."""

from __future__ import annotations

import logging

from scanbutler import boundaries
from scanbutler.ocr import Page
from scanbutler.pipeline import _review_reason, group_segments


class Answers:
    """A chat backend that gives the same answer to every window."""

    def __init__(self, answer):
        self.answer = answer
        self.calls = 0

    def chat_json(self, system, user, schema, name):
        self.calls += 1
        return self.answer


def pages(count):
    return [Page(i, f"Text of page {i + 1}", "", "", False) for i in range(count)]


def detect(answer, count=3):
    return boundaries.detect_boundaries(pages(count), Answers(answer), window=8, step=4, concurrency=1)


def item(page, starts_new=False, confidence=0.9, reason="continues"):
    return {"page": page, "reason": reason, "starts_new_document": starts_new, "confidence": confidence}


def test_bad_items_leave_their_pages_undecided_and_the_rest_counts(caplog):
    caplog.set_level(logging.WARNING)
    answer = {
        "pages": [
            "page 1 starts",  # not an object
            item(2, starts_new=True, confidence=0.95, reason="new letterhead"),
            {"page": "3", "starts_new_document": True},  # page not a number
            item(4, starts_new="yes"),  # verdict not a boolean
            {"reason": "no page"},
        ]
    }

    decisions = detect(answer, count=4)

    assert decisions[1] == boundaries.Decision(1, True, 0.95, "new letterhead")
    # Undecided pages continue with no confidence: review.md flags them.
    assert [(d.starts_new, d.confidence) for d in decisions[2:]] == [(False, 0.0), (False, 0.0)]
    [warning] = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert warning.skipped == 4 and warning.no_confidence == 0
    assert "Text of page" not in caplog.text


def test_a_confidence_that_is_no_number_keeps_the_verdict_for_review():
    answer = {"pages": [item(1), item(2, True, None), item(3, False, "high"), item(4, True, "0.8"), item(5, False, float("nan"))]}

    decisions = detect(answer, count=5)

    assert [(d.starts_new, d.confidence) for d in decisions[1:]] == [(True, 0.0), (False, 0.0), (True, 0.8), (False, 0.0)]
    segments = group_segments(pages(5), decisions)
    assert "uncertain split before page 2" in _review_reason(segments[1], 0.75)
    assert "uncertain continuation at page 3" in _review_reason(segments[1], 0.75)


def test_an_answer_without_a_page_list_leaves_the_window_undecided(caplog):
    caplog.set_level(logging.WARNING)
    for answer in ({"pages": {"1": True}}, {"pages": "none"}, {}, ["not", "an", "object"]):
        caplog.clear()
        decisions = detect(answer)
        assert [(d.starts_new, d.confidence) for d in decisions[1:]] == [(False, 0.0), (False, 0.0)]
        assert any(r.getMessage() == "boundary answer unusable" for r in caplog.records)


def test_a_good_answer_is_taken_as_before(caplog):
    caplog.set_level(logging.WARNING)
    decisions = detect({"pages": [item(1, True), item(2, False, 1.4), item(3, True, -1)]})
    assert [(d.starts_new, d.confidence) for d in decisions] == [(True, 1.0), (False, 1.0), (True, 0.0)]
    assert not caplog.records
