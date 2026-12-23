from __future__ import annotations

import time

import pytest

from scanbutler.ingress.model import SKIP, Account, Attachment, Item, Ref, Rule
from scanbutler.ingress.rules import DEFAULT_EXCLUDE, decide, matches

from .fake_ingress import NOW


def account(**values) -> Account:
    return Account("0" * 16, "Mail", "imap", **values)


def attachment(name: str) -> Attachment:
    return Attachment("1", name, lambda: b"")


ITEM = Item(Ref("1", "Archive/Bills"), NOW, sender="Shop GmbH <Billing@Shop.example.com>", subject="Your INVOICE 17")


@pytest.mark.parametrize(
    ("pattern", "text", "expected"),
    [
        ("invoice", "Your INVOICE 17", True),
        ("invoice", "Your order", False),
        ("*.pdf", "a.PDF", True),
        ("*.pdf", "a.pdf.exe", False),
        ("a?c", "abc", True),
        ("a?c", "xabc", False),  # a pattern is for the whole text
        ("a*b*c", "a-b-b-c", True),
        ("a*b*c", "acb", False),
        ("ab*ba", "aba", False),  # the ends may not overlap
        ("*?17", "invoice 17", True),
        ("*b?d*", "a bcd e", True),
        ("[ab].pdf", "[AB].pdf", True),  # brackets are plain text
        ("[ab]*", "a.pdf", False),
        ("a.c*", "abc", False),
        ("GRÖSSE", "gro\u0308ße", True),  # case, and a decomposed umlaut
        ("*", "", True),
        ("?", "", False),
        ("a b", "a \r\n b", True),
    ],
)
def test_matches(pattern, text, expected):
    assert matches(pattern, text) is expected


def test_a_hostile_text_or_pattern_does_not_take_long():
    start = time.monotonic()
    assert not matches("*a" * 100 + "*b", "a" * 5_000_000)
    assert not matches("*" + "?" * 100 + "b*", "a" * 5_000_000)
    assert not matches("*a?" * 60 + "b", "a" * 5_000_000)
    assert time.monotonic() - start < 2


@pytest.mark.parametrize(
    "name",
    ["AGB.pdf", "agb_2026.pdf", "AGB Shop.pdf", "Shop-AGB.pdf", "Shop AGB 2026.pdf", "shop_agb_de.pdf", "Allgemeine Geschäftsbedingungen.pdf",
     "Widerrufsbelehrung.pdf", "Datenschutz.pdf", "Datenschutzerklärung.pdf", "Pflegehinweise.pdf", "Bedienungsanleitung.pdf", "Terms and Conditions.pdf",
     "terms_and_conditions.pdf", "Privacy-Policy.pdf", "Shop Right of Withdrawal.pdf", "User_Manual_v2.pdf", "care instructions.pdf"],
)  # fmt: skip
def test_default_exclude_catches(name):
    decision = decide(account(default_target="scanner", exclude=list(DEFAULT_EXCLUDE)), ITEM, attachment(name))
    assert decision.target == SKIP


@pytest.mark.parametrize(
    "name",
    ["Rechnung.pdf", "Agbaria Rechnung.pdf", "Rechnung Agbaria.pdf", "Tagbau.pdf", "Lagebericht.pdf", "Rechnung Datenschutzberatung.pdf",
     "Invoice terms 30 days.pdf", "Policy 123.pdf", "Manual labour invoice.pdf", "Privacy.pdf"],
)  # fmt: skip
def test_default_exclude_leaves_alone(name):
    decision = decide(account(default_target="scanner", exclude=list(DEFAULT_EXCLUDE)), ITEM, attachment(name))
    assert decision.target == "scanner"


def test_the_first_matching_rule_decides_and_every_condition_must_hold():
    rules = [
        Rule("paperless", sender="other@example.com"),
        Rule(SKIP, folder="bills", subject="invoice", filename="*copy*"),
        Rule("scanner", folder="bills", sender="<billing@shop.example.com>"),
        Rule("paperless", subject="invoice"),
    ]
    mail = account(rules=rules, default_target="paperless-2")

    assert decide(mail, ITEM, attachment("a copy.pdf")).target == SKIP
    decision = decide(mail, ITEM, attachment("a.pdf"))
    assert (decision.target, decision.reason) == ("scanner", "rule 3")
    other = Item(Ref("2", "INBOX"), NOW, sender="x@example.com", subject="Hi")
    assert decide(mail, other, attachment("a.pdf")).target == "paperless-2"


def test_the_exclude_list_goes_before_the_rules():
    mail = account(rules=[Rule("scanner", filename="*.pdf")], exclude=["secret"])
    assert decide(mail, ITEM, attachment("Secret.pdf")).target == SKIP


def test_a_rule_with_a_file_name_does_not_match_the_mail_text():
    mail = account(rules=[Rule("scanner", filename="*"), Rule("paperless", subject="invoice")], exclude=["*"])
    assert decide(mail, ITEM, None).target == "paperless"
