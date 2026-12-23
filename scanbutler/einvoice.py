"""E-invoices: reads who sent a ZUGFeRD or Factur-X invoice, its number and its date.

Such an invoice is a PDF with the same invoice as XML inside (UN/CEFACT Cross
Industry Invoice). Only these few fields are read, to name the file; nothing
here checks whether the invoice is valid, or whether the page says the same.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import pikepdf
from lxml import etree

from .embedded import parse_xml, read_limited

log = logging.getLogger(__name__)

# In order of preference; compared without case. order-x.xml is an order.
XML_NAMES = ("factur-x.xml", "zugferd-invoice.xml", "xrechnung.xml")
MAX_XML_BYTES = 20 * 2**20
# Files of a PDF that are looked at for the XML.
_MAX_FILES = 1000
_MAX_FIELD = 200
# Characters of the seller in the title: the number and the date have to fit into the file name too.
_MAX_SELLER = 40
# UNTDID 1001 types that give money back.
_CREDIT_NOTES = frozenset({"81", "83", "261", "381", "396", "532"})
_SPACES = re.compile(r"\s+")

# (names of the language in TITLE_LANGUAGE, invoice, credit note)
_WORDS = (
    (("english", "englisch", "en"), "Invoice", "Credit note"),
    (("german", "deutsch", "de"), "Rechnung", "Gutschrift"),
    (("french", "français", "französisch", "fr"), "Facture", "Avoir"),
    (("italian", "italiano", "italienisch", "it"), "Fattura", "Nota di credito"),
    (("spanish", "español", "spanisch", "es"), "Factura", "Nota de crédito"),
    (("dutch", "nederlands", "niederländisch", "nl"), "Factuur", "Creditnota"),
)
# How the page itself shows its language, in the order of _WORDS.
_ON_THE_PAGE = tuple(
    re.compile(rf"\b(?:{words})", re.IGNORECASE)
    for words in (
        r"invoice|credit note|amount|VAT\b|due\b",
        r"rechnung|gutschrift|betrag|umsatzsteuer|mwst|ust\b|zahlbar",
        r"facture|avoir\b|montant|TVA\b|échéance",
        r"fattura|importo|IVA\b|scadenza",
        r"factura|importe|IVA\b|vencimiento",
        r"factuur|bedrag|btw\b|vervaldatum",
    )
)


@dataclass(frozen=True)
class Invoice:
    seller: str
    number: str
    date: str  # YYYY-MM-DD
    type_code: str  # UNTDID 1001: 380 invoice, 381 credit note, ...

    @property
    def credit_note(self) -> bool:
        return self.type_code in _CREDIT_NOTES


def find(path: Path) -> Invoice | None:
    """The invoice data inside the PDF; None if there is none or it can't be used."""
    try:
        with pikepdf.open(path) as pdf:
            for name, stream in _candidates(pdf):
                try:
                    invoice = parse(read_limited(stream, MAX_XML_BYTES))
                except ValueError as exc:
                    log.warning("e-invoice data not usable", extra={"file": path.name, "xml": name, "error": str(exc)})
                    continue
                log.info("e-invoice found", extra={"file": path.name, "xml": name, "type_code": invoice.type_code})
                return invoice
    except Exception as exc:  # noqa: BLE001 - without the data the file is processed like any other
        log.warning("e-invoice data not readable", extra={"file": path.name, "error": f"{type(exc).__name__}: {str(exc)[:200]}"})
    return None


def _candidates(pdf: pikepdf.Pdf) -> list[tuple[str, pikepdf.Stream]]:
    found: dict[str, pikepdf.Stream] = {}
    for spec in _filespecs(pdf):
        if not isinstance(spec, pikepdf.Dictionary) or not isinstance(spec.get("/EF"), pikepdf.Dictionary):
            continue
        stream = spec.EF.get("/F") or spec.EF.get("/UF")
        if not isinstance(stream, pikepdf.Stream):
            continue
        for key in ("/UF", "/F"):
            name = str(spec.get(key, "")).replace("\\", "/").rpartition("/")[2].strip().lower()
            if name in XML_NAMES:
                found.setdefault(name, stream)
    return sorted(found.items(), key=lambda item: XML_NAMES.index(item[0]))


def _filespecs(pdf: pikepdf.Pdf) -> Iterator[pikepdf.Object]:
    """The associated files (/AF), then those in the name tree: programs write one or both."""
    associated = pdf.Root.get("/AF")
    if isinstance(associated, pikepdf.Array):
        yield from list(associated)[:_MAX_FILES]
    names = pdf.Root.get("/Names")
    tree = names.get("/EmbeddedFiles") if isinstance(names, pikepdf.Dictionary) else None
    # Walked by hand with a limit: a damaged tree may contain itself.
    nodes, seen = [tree], 0
    while nodes and seen < _MAX_FILES:
        node = nodes.pop()
        seen += 1
        if not isinstance(node, pikepdf.Dictionary):
            continue
        if isinstance(node.get("/Names"), pikepdf.Array):
            yield from list(node.Names)[1 : 2 * _MAX_FILES : 2]
        if isinstance(node.get("/Kids"), pikepdf.Array):
            nodes.extend(list(node.Kids)[:_MAX_FILES])


def parse(data: bytes) -> Invoice:
    """The fields of a CII invoice (ZUGFeRD 1.0 and 2.x, every profile). Raises ValueError.

    Elements are matched by local name along their path: the namespaces
    differ from version to version, the structure doesn't.
    """
    root = parse_xml(data)
    kind = etree.QName(root).localname
    if kind not in ("CrossIndustryInvoice", "CrossIndustryDocument"):
        raise ValueError(f"not a CII invoice: {kind[:100]}")
    document = _child(root, "ExchangedDocument", "HeaderExchangedDocument")
    trade = _child(root, "SupplyChainTradeTransaction", "SpecifiedSupplyChainTradeTransaction")
    agreement = _child(trade, "ApplicableHeaderTradeAgreement", "ApplicableSupplyChainTradeAgreement")
    number = _text(_child(document, "ID"))
    seller = _text(_child(_child(agreement, "SellerTradeParty"), "Name"))
    issued = _date(_child(_child(document, "IssueDateTime"), "DateTimeString", "DateTime"))
    missing = [name for name, value in (("number", number), ("seller", seller), ("date", issued)) if not value]
    if missing:
        raise ValueError(f"without a usable {', '.join(missing)}")
    return Invoice(seller=seller, number=number, date=issued, type_code=_text(_child(document, "TypeCode")))


def _child(node: etree._Element | None, *names: str) -> etree._Element | None:
    for child in node if node is not None else ():
        if isinstance(child.tag, str) and etree.QName(child).localname in names:
            return child
    return None


def _text(node: etree._Element | None) -> str:
    """The element's text on one line, without control and format characters: it ends up in a file name."""
    if node is None or not node.text:
        return ""
    text = "".join(ch for ch in _SPACES.sub(" ", node.text) if ch.isprintable())
    return text.strip()[:_MAX_FIELD].strip()


def _date(node: etree._Element | None) -> str:
    # Format 102 is YYYYMMDD, the only one the standard allows here.
    if node is None or node.get("format", "102") != "102" or not re.fullmatch(r"[0-9]{8}", _text(node)):
        return ""
    try:
        return datetime.strptime(_text(node), "%Y%m%d").date().isoformat()
    except ValueError:
        return ""


def title(invoice: Invoice, language: str, page_text: str) -> str:
    """ "Rechnung Muster GmbH 4711" or "Credit note Muster GmbH 4711", in the language TITLE_LANGUAGE asks for.

    By default that is the document's own, told by a few words on the page.
    English when it is neither known nor to be told.
    """
    wanted = language.strip().lower()
    chosen = next((words for words in _WORDS if re.split(r"[\s_(,-]", wanted)[0] in words[0]), None)
    if chosen is None and "document" in wanted:
        counts = [len(pattern.findall(page_text)) for pattern in _ON_THE_PAGE]
        chosen = _WORDS[counts.index(max(counts))]
    _, name, credit = chosen or _WORDS[0]
    return f"{credit if invoice.credit_note else name} {_short(invoice.seller)} {invoice.number}"


def _short(seller: str) -> str:
    """A long name ends after the last whole word that fits, without a dangling "&" or comma."""
    if len(seller) <= _MAX_SELLER:
        return seller
    words = seller[: _MAX_SELLER + 1].rpartition(" ")[0] or seller[:_MAX_SELLER]
    return words.rstrip(" &+,;-/(") or words
