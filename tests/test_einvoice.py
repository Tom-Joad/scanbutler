"""ZUGFeRD / Factur-X: the data is read, names the file, and survives every way through the pipeline."""

from __future__ import annotations

import json
import zlib
from dataclasses import replace
from pathlib import PurePosixPath

import pikepdf
import pytest
from pikepdf import Array, Dictionary, Name, String

from scanbutler import einvoice, embedded, pdfops
from scanbutler.naming import build_stem
from scanbutler.pipeline import PLAN, process_for_paperless, process_stack, rebuild

from .conftest import FakeBackend, make_pdf, make_scan
from .test_paperless import FakePaperless, paperless_settings  # noqa: F401 - a fixture
from .zugferd import CII, CII_V1, associated, cii, embed, embedded as files, make_einvoice, xmp

TEXT = pdfops.Ink(pale=0.05, marks=40)
BLANK = pdfops.Ink(pale=0.0, marks=0)


# ---- reading the data ----------------------------------------------------


@pytest.mark.parametrize("name", ["factur-x.xml", "ZUGFeRD-invoice.xml", "zugferd-invoice.xml", "XRECHNUNG.XML"])
@pytest.mark.parametrize("where", [{"tree": True, "af": True}, {"tree": True, "af": False}, {"tree": False, "af": True}])
def test_the_invoice_is_found_under_each_name_and_place(tmp_path, name, where):
    make_einvoice(tmp_path / "a.pdf", name=name, others={"terms.txt": b"x"}, **where)

    assert einvoice.find(tmp_path / "a.pdf") == einvoice.Invoice("Muster & Söhne GmbH", "RE-2026-0815", "2026-10-01", "380")


def test_zugferd_1_and_the_minimum_profile():
    old = CII_V1.format(number="4711", seller="Alt AG", date="20150331", code="380").encode()
    assert einvoice.parse(old) == einvoice.Invoice("Alt AG", "4711", "2015-03-31", "380")
    # MINIMUM has no lines, no notes and hardly anything else.
    start, end = CII.index("    <ram:IncludedSupplyChain"), CII.index("    <ram:ApplicableHeaderTradeAgreement>")
    small = (CII[:start] + CII[end:]).format(number="1", seller="Klein", date="20260102", code="381").encode()
    assert einvoice.parse(small) == einvoice.Invoice("Klein", "1", "2026-01-02", "381")


def test_an_order_or_another_file_is_no_invoice(tmp_path):
    make_einvoice(tmp_path / "order.pdf", name="order-x.xml")
    make_pdf(tmp_path / "plain.pdf", 1)
    assert einvoice.find(tmp_path / "order.pdf") is None
    assert einvoice.find(tmp_path / "plain.pdf") is None
    assert einvoice.find(tmp_path / "missing.pdf") is None


LAUGHS = b"""<?xml version="1.0"?><!DOCTYPE r [<!ENTITY a "ha"><!ENTITY b "&a;&a;&a;&a;"><!ENTITY c "&b;&b;&b;&b;">]>"""


@pytest.mark.parametrize(
    "xml",
    [
        b"",
        b"\x00\xff\xfe not xml",
        cii()[:900],  # cut off
        LAUGHS + cii(seller="&c;").split(b"?>", 1)[1],
        b'<?xml version="1.0"?><!DOCTYPE r [<!ENTITY x SYSTEM "file:///etc/passwd">]>' + cii(seller="&x;").split(b"?>", 1)[1],
        b'<?xml version="1.0"?><!DOCTYPE r SYSTEM "http://example.com/evil.dtd">' + cii().split(b"?>", 1)[1],
        ('<?xml version="1.0" encoding="UTF-16"?><!DOCTYPE r [<!ENTITY x "y">]>' + CII.split("?>", 1)[1]).encode("utf-16"),
        cii(number=""),
        cii(seller="  "),
        cii(date="20261341"),
        cii(date="٢٠٢٦١٠٠١"),
        cii().replace(b'format="102"', b'format="203"'),
        b"<Invoice><ID>1</ID></Invoice>",
        b"<a>" * 100_000,
    ],
)
def test_damaged_and_hostile_xml_is_no_invoice(tmp_path, xml):
    make_einvoice(tmp_path / "a.pdf", xml)
    assert einvoice.find(tmp_path / "a.pdf") is None


def test_a_decompression_bomb_is_not_unpacked(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(einvoice, "MAX_XML_BYTES", 100_000)
    make_einvoice(tmp_path / "bomb.pdf", b" " * 50_000_000)

    assert einvoice.find(tmp_path / "bomb.pdf") is None
    assert [record.error for record in caplog.records] == ["larger than 100000 bytes"]


def test_unusual_packing_is_refused():
    pdf = pikepdf.new()
    stream = pdf.make_stream(b"")
    stream.write(zlib.compress(zlib.compress(b" " * 1000)), filter=Array([Name.FlateDecode, Name.FlateDecode]))
    with pytest.raises(ValueError, match="packed as"):
        embedded.read_limited(stream, 100_000)


def test_a_file_list_that_contains_itself_ends(tmp_path):
    pdf = pikepdf.new()
    pdf.add_blank_page()
    node = pdf.make_indirect(Dictionary())
    node.Kids = Array([node, node])
    pdf.Root.Names = Dictionary(EmbeddedFiles=node)
    pdf.Root.AF = Array([1, String("x"), Dictionary(EF=3), Dictionary(EF=Dictionary(F=4), UF=String("factur-x.xml"))])
    pdf.save(tmp_path / "loop.pdf")

    assert einvoice.find(tmp_path / "loop.pdf") is None
    pdfops.write_document(tmp_path / "loop.pdf", [0], tmp_path / "out.pdf", "t", "", whole=True)
    assert pdfops.page_count(tmp_path / "out.pdf") == 1


def test_control_characters_and_length_of_the_fields():
    invoice = einvoice.parse(cii(number="A\u202e1\n 2", seller="x" * 5000))
    assert invoice.number == "A1 2" and len(invoice.seller) == 200


# ---- the title -----------------------------------------------------------


@pytest.mark.parametrize(
    "language,code,page,title",
    [
        ("German", "380", "", "Rechnung Muster AG 7"),
        ("Deutsch", "381", "", "Gutschrift Muster AG 7"),
        ("de-AT", "384", "", "Rechnung Muster AG 7"),
        ("English", "380", "Rechnung", "Invoice Muster AG 7"),
        ("english (UK)", "381", "", "Credit note Muster AG 7"),
        ("French", "381", "", "Avoir Muster AG 7"),
        ("Klingon", "380", "Rechnung Betrag", "Invoice Muster AG 7"),
        ("the language of the document", "380", "RECHNUNG Nr. 7, Betrag 42 EUR", "Rechnung Muster AG 7"),
        ("the language of the document", "381", "Credit note, amount due", "Credit note Muster AG 7"),
        ("the language of the document", "380", "Facture, montant TVA", "Facture Muster AG 7"),
        ("the language of the document", "380", "", "Invoice Muster AG 7"),
    ],
)
def test_title_follows_the_title_language(language, code, page, title):
    assert einvoice.title(einvoice.Invoice("Muster AG", "7", "2026-01-01", code), language, page) == title


@pytest.mark.parametrize(
    "seller,short",
    [
        ("Muster & Söhne GmbH", "Muster & Söhne GmbH"),
        ("x" * 40, "x" * 40),
        ("Vereinigte Schraubenwerke Musterstadt an der Beispiel GmbH & Co. KG", "Vereinigte Schraubenwerke Musterstadt an"),
        ("Schraubenhandel Beispiel und Partner & Söhne", "Schraubenhandel Beispiel und Partner"),
        ("x" * 60, "x" * 40),
    ],
)
def test_a_long_seller_is_cut_after_a_word(seller, short):
    assert einvoice.title(einvoice.Invoice(seller, "7", "2026-01-01", "380"), "English", "") == f"Invoice {short} 7"


def test_the_number_and_the_date_always_fit_into_the_name():
    title = einvoice.title(einvoice.Invoice("Ж" * 200, "RE-2026-0815", "2026-10-01", "380"), "German", "")
    assert build_stem("{title} {date}", title, "2026-10-01", "undated").endswith("Ж RE-2026-0815 2026-10-01")


# ---- through the pipeline ------------------------------------------------


@pytest.fixture
def scanner(settings):
    return replace(settings.profile("scanner"), text_source="tesseract")


def _assert_kept(path, xml, name="factur-x.xml"):
    assert files(path)[name] == xml
    assert (name, "/Alternative", xml) in associated(path)
    packet = xmp(path)
    assert "<fx:ConformanceLevel>EN 16931</fx:ConformanceLevel>" in packet
    assert embedded.INVOICE_NAMESPACES[0] in packet and "Factur-X PDFA Extension Schema" in packet
    # The file isn't PDF/A any more, so it must not say so.
    assert "pdfaid" not in packet


@pytest.mark.parametrize("ocr", [False, True])
def test_scanner_names_an_einvoice_from_its_data(settings, scanner, tmp_path, ocr):
    settings = replace(settings, ocrmypdf_enabled=ocr, ocrmypdf_languages="eng")
    src = tmp_path / "mail attachment.pdf"
    xml = make_einvoice(src, others={"Lieferschein.pdf": b"%PDF-"})

    work = process_stack(src, PurePosixPath("Office"), settings, None, scanner)  # no provider at all

    [out] = (scanner.output / "Office").glob("*.pdf")
    assert out.name == "Rechnung Muster & Söhne GmbH RE-2026-0815 2026-10-01.pdf"
    _assert_kept(out, xml)
    assert files(out)["Lieferschein.pdf"] == b"%PDF-"
    with pikepdf.open(out) as pdf:
        assert str(pdf.docinfo["/Title"]) == "Rechnung Muster & Söhne GmbH RE-2026-0815"
        assert "/OutputIntents" not in pdf.Root
        assert pdf.open_metadata()["dc:title"] == "Rechnung Muster & Söhne GmbH RE-2026-0815"
        # One file, listed twice, not two copies.
        assert pdf.Root.AF[1].objgen == pdf.attachments["factur-x.xml"].obj.objgen
    assert einvoice.find(out) is not None
    [document] = json.loads((work / PLAN).read_text(encoding="utf-8"))["documents"]
    assert document["summary"] == "Rechnung Muster & Söhne GmbH RE-2026-0815"
    assert document["issuer"] == "Muster & Söhne GmbH" and document["date"] == "2026-10-01"


def test_a_cleared_title_is_made_from_the_data_again(settings, scanner, tmp_path):
    src = tmp_path / "a.pdf"
    make_einvoice(src)
    work = process_stack(src, PurePosixPath(""), settings, None, scanner)
    plan = json.loads((work / PLAN).read_text(encoding="utf-8"))
    plan["documents"][0].update(title="", date=None)
    (work / PLAN).write_text(json.dumps(plan), encoding="utf-8")

    assert [p.name for p in rebuild(work, settings, None)] == ["Rechnung Muster & Söhne GmbH RE-2026-0815 2026-10-01.pdf"]


def test_unusable_data_leaves_the_naming_to_the_model(settings, scanner, tmp_path):
    src = tmp_path / "a.pdf"
    xml = make_einvoice(src, cii(date="soon"))
    backend = FakeBackend([])

    process_stack(src, PurePosixPath(""), settings, backend, scanner)

    assert backend.chat_calls == ["document_metadata"]
    [out] = scanner.output.glob("*.pdf")
    _assert_kept(out, xml)  # not ours to judge: the file stays inside


def test_naming_off_stays_off(settings, scanner, tmp_path):
    src = tmp_path / "scan 7.pdf"
    xml = make_einvoice(src)

    process_stack(src, PurePosixPath(""), settings, None, replace(scanner, naming=False))

    _assert_kept(scanner.output / "scan 7.pdf", xml)


def test_blank_pages_may_go_but_the_files_stay(settings, scanner, tmp_path, monkeypatch):
    make_pdf(tmp_path / "pages.pdf", 3)
    src = tmp_path / "a.pdf"
    xml = make_einvoice(src, source=tmp_path / "pages.pdf")
    monkeypatch.setattr(pdfops, "measure_ink", lambda path: [TEXT, BLANK, TEXT])

    process_stack(src, PurePosixPath(""), replace(settings, blank_max_ink=0.002), None, scanner)

    [out] = scanner.output.glob("*.pdf")
    assert pdfops.page_count(out) == 2
    _assert_kept(out, xml)


@pytest.mark.parametrize("texts,kept", [(["LETTER A", "LETTER B"], False), (["LETTER A", "more"], True)])
def test_a_stack_keeps_the_files_only_as_a_single_document(settings, tmp_path, texts, kept):
    texts = [text + "\nBetrag 42 EUR fuer Laborleistungen nach GOAE, zahlbar innerhalb von 30 Tagen" for text in texts]
    stacks = settings.profile("stacks")
    make_pdf(tmp_path / "pages.pdf", 2)
    src = tmp_path / "a.pdf"
    xml = make_einvoice(src, source=tmp_path / "pages.pdf")

    process_stack(src, PurePosixPath(""), settings, FakeBackend(texts), stacks)

    written = list(stacks.output.glob("*.pdf"))
    assert len(written) == (1 if kept else 2)
    for path in written:
        if kept:
            _assert_kept(path, xml)
        else:
            assert not files(path) and not associated(path) and "fx:" not in xmp(path)


def test_downsampling_and_text_recognition_keep_the_invoice(tmp_path):
    make_scan(tmp_path / "scan.pdf", True, True, True)
    src = tmp_path / "a.pdf"
    xml = make_einvoice(src, source=tmp_path / "scan.pdf")

    pdfops.make_searchable(src, tmp_path / "sharp.pdf", "eng", "", pdfops.OcrLimits(max_image_dpi=60))
    pdfops.make_searchable(src, tmp_path / "pieces.pdf", "eng", "", chunk_pages=2)

    for name in ("sharp.pdf", "pieces.pdf"):
        _assert_kept(tmp_path / name, xml)
        assert pdfops.page_count(tmp_path / name) == 3
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a.pdf", "pieces.pdf", "scan.pdf", "sharp.pdf"]


def test_pdfa_output_on_request_keeps_its_claim_and_the_invoice(tmp_path):
    make_scan(tmp_path / "scan.pdf", True)
    src = tmp_path / "a.pdf"
    make_einvoice(src, source=tmp_path / "scan.pdf")

    pdfops.make_searchable(src, tmp_path / "a3.pdf", "eng", "--output-type pdfa-3")
    pdfops.make_searchable(src, tmp_path / "a2.pdf", "eng", "--output-type=pdfa-2")

    assert "<pdfaid:part>3</pdfaid:part>" in xmp(tmp_path / "a3.pdf")
    # PDF/A-2 allows no XML inside.
    assert "pdfaid" not in xmp(tmp_path / "a2.pdf")
    for name in ("a3.pdf", "a2.pdf"):
        assert [entry[:2] for entry in associated(tmp_path / name)] == [("factur-x.xml", "/Alternative")]
        assert "fx:ConformanceLevel" in xmp(tmp_path / name)


@pytest.mark.parametrize("packet", [b"", b"<x", b'<!DOCTYPE a [<!ENTITY b "c">]><a>&b;</a>', b"<a/>"])
def test_broken_xmp_costs_only_the_xmp(tmp_path, packet):
    xml = make_einvoice(tmp_path / "a.pdf")
    with pikepdf.open(tmp_path / "a.pdf", allow_overwriting_input=True) as pdf:
        pdf.Root.Metadata.write(packet)
        pdf.save()

    pdfops.write_document(tmp_path / "a.pdf", [0], tmp_path / "out.pdf", "Title", "", whole=True)

    assert files(tmp_path / "out.pdf") == {"factur-x.xml": xml}
    assert "pdfaid" not in xmp(tmp_path / "out.pdf") and "Title" in xmp(tmp_path / "out.pdf")


def test_paperless_gets_the_invoice_with_its_xml(paperless_settings, tmp_path):
    """The whole way: downsampling, text layer, a blank page left out, upload."""
    make_scan(tmp_path / "scan.pdf", True, False)
    src = tmp_path / "a.pdf"
    xml = make_einvoice(src, source=tmp_path / "scan.pdf", others={"terms.txt": b"net 14"})
    settings = replace(
        paperless_settings, ocrmypdf_enabled=True, ocrmypdf_languages="eng", blank_max_ink=0.002,
        ocr_limits=pdfops.OcrLimits(max_image_dpi=60),
    )
    sent = tmp_path / "sent.pdf"

    client = FakePaperless()
    process_for_paperless(src, PurePosixPath(""), settings, client, settings.profile("paperless"))
    sent.write_bytes(client.bodies[0])

    assert pdfops.page_count(sent) == 1
    _assert_kept(sent, xml)
    assert files(sent)["terms.txt"] == b"net 14"
