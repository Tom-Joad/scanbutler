"""Files inside a PDF, and the XMP that announces an e-invoice, kept when the PDF is rewritten.

ocrmypdf keeps both, but Ghostscript drops the /AF relationships and the
invoice's XMP, and a PDF put together from another one's pages has nothing
but the pages. Without them, programs no longer see a ZUGFeRD invoice.
"""

from __future__ import annotations

import logging
import zlib
from pathlib import Path

import pikepdf
from lxml import etree
from pikepdf import Dictionary, Name

log = logging.getLogger(__name__)

# The XMP namespaces of Factur-X and ZUGFeRD 2.1 and later (also XRechnung in a PDF), 2.0 and 1.0.
INVOICE_NAMESPACES = (
    "urn:factur-x:pdfa:CrossIndustryDocument:invoice:1p0#",
    "urn:zugferd:pdfa:CrossIndustryDocument:invoice:2p0#",
    "urn:ferd:pdfa:CrossIndustryDocument:invoice:1p0#",
)
_RDF = "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}"
_PDFA_ID = "{http://www.aiim.org/pdfa/ns/id/}"
_EXTENSIONS = "{http://www.aiim.org/pdfa/ns/extension/}schemas"
_SCHEMA_URI = "{http://www.aiim.org/pdfa/ns/schema#}namespaceURI"
_EMPTY_XMP = (
    b'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"/></x:xmpmeta>'
)
_MAX_XMP_BYTES = 4 * 2**20


def parse_xml(data: bytes) -> etree._Element:
    """XML from an unknown sender: no DTD, no entities, no network. Raises ValueError."""
    parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False, huge_tree=False, remove_pis=True)
    try:
        root = etree.fromstring(data, parser)
    except etree.XMLSyntaxError as exc:
        raise ValueError(f"not well-formed XML: {str(exc)[:200]}") from None
    if root.getroottree().docinfo.doctype:
        # Neither an invoice nor XMP has one; an attack with entities needs it.
        raise ValueError("XML with a DOCTYPE")
    return root


def has_files(path: Path) -> bool:
    """Whether the PDF carries files. False for one that can't be read."""
    try:
        with pikepdf.open(path) as pdf:
            return _tree(pdf) is not None or "/AF" in pdf.Root
    except Exception:  # noqa: BLE001 - whoever processes the file gives the clearer message
        return False


def _tree(pdf: pikepdf.Pdf):
    names = pdf.Root.get("/Names")
    return names.get("/EmbeddedFiles") if isinstance(names, Dictionary) else None


def carry(src: pikepdf.Pdf, dst: pikepdf.Pdf, *, pdfa: bool = False) -> None:
    """Give `dst`, made from `src`, the embedded files of `src` and what announces an e-invoice.

    `pdfa`: `dst` was converted to PDF/A. Otherwise it must not go on
    claiming to be PDF/A, whatever `src` was. Never fails a document.
    """
    try:
        tree, associated = _tree(src), src.Root.get("/AF")
        if tree is None and associated is None:
            return
        # Both refer to the same file objects; copied from the same source, they still do.
        if tree is not None:
            if not isinstance(dst.Root.get("/Names"), Dictionary):
                dst.Root.Names = Dictionary()
            dst.Root.Names.EmbeddedFiles = dst.copy_foreign(src.make_indirect(tree))
        if associated is not None:
            dst.Root.AF = dst.copy_foreign(src.make_indirect(associated))
    except Exception as exc:  # noqa: BLE001 - a damaged file list costs the files, not the document
        log.warning("embedded files not kept", extra={"error": f"{type(exc).__name__}: {str(exc)[:200]}"})
        return
    try:
        _carry_xmp(src, dst, pdfa)
    except Exception as exc:  # noqa: BLE001 - as above
        log.warning("invoice metadata not kept", extra={"error": f"{type(exc).__name__}: {str(exc)[:200]}"})


def _read_xmp(pdf: pikepdf.Pdf) -> etree._Element | None:
    stream = pdf.Root.get("/Metadata")
    if not isinstance(stream, pikepdf.Stream):
        return None
    data = read_limited(stream, _MAX_XMP_BYTES)
    return parse_xml(data.strip(b"\0 \t\r\n"))


def _rdf(root: etree._Element) -> etree._Element | None:
    return root if root.tag == _RDF + "RDF" else root.find(f".//{_RDF}RDF")


def _carry_xmp(src: pikepdf.Pdf, dst: pikepdf.Pdf, pdfa: bool) -> None:
    source = None
    try:
        source = _read_xmp(src)
    except ValueError as exc:
        log.warning("invoice metadata not kept", extra={"error": str(exc)})
    try:
        target = _read_xmp(dst)
    except ValueError:
        target = None
    if target is None or _rdf(target) is None:
        target = etree.fromstring(_EMPTY_XMP)
    rdf = _rdf(target)
    # PDF/A-3 alone allows any file inside. The files are the source's, so
    # they fit PDF/A-3 only if the source was that already.
    if not (pdfa and _pdfa_part(source) == _pdfa_part(target) == "3"):
        _drop_pdfa_claim(rdf)
    if source is not None and not _invoice_properties(rdf):
        for description in _invoice_descriptions(_rdf(source)):
            rdf.append(description)
    etree.cleanup_namespaces(target)
    packet = b'<?xpacket begin="\xef\xbb\xbf" id="W5M0MpCehiHzreSzNTczkc9d"?>\n' + etree.tostring(target) + b'\n<?xpacket end="w"?>'
    dst.Root.Metadata = dst.make_stream(packet, Type=Name.Metadata, Subtype=Name.XML)


def _pdfa_part(root: etree._Element | None) -> str | None:
    if root is None:
        return None
    for node in root.iter(_RDF + "Description"):
        part = node.get(_PDFA_ID + "part") or node.findtext(_PDFA_ID + "part")
        if part:
            return part.strip()
    return None


def _drop_pdfa_claim(rdf: etree._Element) -> None:
    for node in rdf.findall(_RDF + "Description"):
        for name in [name for name in node.attrib if name.startswith(_PDFA_ID)]:
            del node.attrib[name]
        for child in [child for child in node if isinstance(child.tag, str) and child.tag.startswith(_PDFA_ID)]:
            node.remove(child)


def _namespace(tag) -> str:
    return tag[1:].partition("}")[0] if isinstance(tag, str) and tag.startswith("{") else ""


def _invoice_properties(rdf: etree._Element) -> bool:
    return any(
        _namespace(name) in INVOICE_NAMESPACES
        for node in rdf.findall(_RDF + "Description")
        for name in (*node.attrib, *(child.tag for child in node))
    )


def _invoice_descriptions(rdf: etree._Element | None) -> list[etree._Element]:
    """The parts of an XMP packet about the e-invoice: its properties and the schema that describes them.

    The rest (title, author, conformance) is about the PDF as it was.
    """
    result = []
    for node in rdf.findall(_RDF + "Description") if rdf is not None else ():
        for name in list(node.attrib):
            if _namespace(name) not in INVOICE_NAMESPACES and name != _RDF + "about":
                del node.attrib[name]
        for child in list(node):
            if child.tag == _EXTENSIONS:
                for item in list(child.iter(_RDF + "li")):
                    # Only the list's own entries have a namespaceURI; nested lists describe properties.
                    uri = item.get(_SCHEMA_URI) or item.findtext(_SCHEMA_URI) or item.findtext(f"{_RDF}Description/{_SCHEMA_URI}")
                    if uri and uri.strip() not in INVOICE_NAMESPACES:
                        item.getparent().remove(item)
                if child.find(f".//{_RDF}li") is None:
                    node.remove(child)
            elif _namespace(child.tag) not in INVOICE_NAMESPACES:
                node.remove(child)
        if len(node) or any(_namespace(name) in INVOICE_NAMESPACES for name in node.attrib):
            result.append(node)
    return result


def read_limited(stream: pikepdf.Stream, limit: int) -> bytes:
    """The stream's content; ValueError if it is larger than `limit` or packed in an unusual way.

    A few kilobytes can unpack to gigabytes, so the limit holds while unpacking.
    """
    filters = stream.get("/Filter")
    if isinstance(filters, pikepdf.Array):
        filters = list(filters)
    elif filters is None:
        filters = []
    else:
        filters = [filters]
    names = [str(name) for name in filters]
    if "/Length" in stream and int(stream.Length) > limit:
        raise ValueError(f"larger than {limit} bytes")
    data = stream.read_raw_bytes()
    if names and (names != ["/FlateDecode"] or _predictor(stream) > 1):
        raise ValueError(f"packed as {', '.join(names)[:100]}")
    if names:
        unpack = zlib.decompressobj()
        try:
            data = unpack.decompress(data, limit + 1)
        except zlib.error as exc:
            raise ValueError(f"can't be unpacked: {exc}") from None
    if len(data) > limit:
        raise ValueError(f"larger than {limit} bytes")
    return data


def _predictor(stream: pikepdf.Stream) -> int:
    parms = stream.get("/DecodeParms")
    if isinstance(parms, pikepdf.Array):
        parms = parms[0] if len(parms) else None
    return int(parms.get("/Predictor", 1)) if isinstance(parms, Dictionary) else 1


def restore(src: Path, made: Path, dst: Path, *, pdfa: bool = False) -> None:
    """Move `made`, a new version of `src`, to `dst` with the embedded files of `src` in it."""
    tmp = dst.with_name(dst.name + ".tmp")
    try:
        with pikepdf.open(src) as source, pikepdf.open(made) as pdf:
            carry(source, pdf, pdfa=pdfa)
            pdf.save(tmp)
        tmp.replace(dst)
        made.unlink(missing_ok=True)
    except pikepdf.PdfError as exc:
        tmp.unlink(missing_ok=True)
        log.warning("embedded files not kept", extra={"file": src.name, "error": str(exc)[:200]})
        made.replace(dst)
