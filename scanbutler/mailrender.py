"""Draws one mail as a PDF. Runs as its own process, started by mailpdf.py:

    python -m scanbutler.mailrender <folder> html|text

`folder` holds job.json and the mail's pictures; mail.pdf is written there.

Nothing in the mail is trusted. Its HTML is rebuilt from the elements,
attributes and CSS that are known to be harmless; nothing is loaded except
the mail's own pictures; and the process can't open a network connection.
The mail's CSS applies to the mail alone, so it can't change the header
block above it into another sender's.
"""

from __future__ import annotations

import base64
import binascii
import io
import json
import re
import resource
import sys
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote
from xml.etree import ElementTree

# Address space: a usual mail takes 320 MB of it (85 MB of real memory), one
# with a 48-megapixel photo 650 MB. Processor time;
# size of the PDF.
MAX_MEMORY = 800 * 2**20
MAX_CPU_SECONDS = 60
MAX_PDF_BYTES = 200 * 2**20

MAX_DATA_URL = 2 * 2**20
MAX_IMAGE_PIXELS = 50_000_000
IMAGE_FORMATS = ("PNG", "JPEG", "GIF", "WEBP", "BMP")
# More text than this (hundreds of pages) is cut, with a note. WeasyPrint
# needs about 10 s and 300 MB for it.
MAX_TEXT = 500_000

PAGE_WIDTH, PAGE_HEIGHT, MARGIN = 210.0, 297.0, 15.0  # A4, in mm
CONTENT_PX = (PAGE_WIDTH - 2 * MARGIN) * 96 / 25.4
# A mail wider than the page is drawn on a larger page and scaled down to
# A4: down to half size as it is, and to a quarter after its fixed widths
# were taken away. Smaller can't be read; the plain text is better then.
MAX_SCALE, MAX_SCALE_NARROWED = 2.0, 4.0

# Dropped with everything inside.
DROPPED = frozenset(
    "script style link meta base title object embed applet param iframe frame frameset noframes svg math audio video canvas"
    " source track template input select textarea datalist map area dialog".split()
)
# Kept as plain boxes: only their content is of interest.
RENAMED = {"form": "div", "fieldset": "div", "legend": "div", "button": "span", "label": "span", "body": "div", "html": "div"}
ATTRIBUTES = frozenset(
    "class id style dir lang align valign width height bgcolor color face size border cellpadding cellspacing"
    " colspan rowspan span nowrap hspace vspace start type value reversed alt background".split()
)
LINKS = ("http://", "https://", "mailto:", "tel:")
# CSS that would leave the mail's own area or the flow of the page.
DROPPED_CSS = frozenset(
    "position page string-set anchor link lang bookmark-label bookmark-level bookmark-state footnote-display"
    " footnote-policy appearance size marks bleed".split()
)
# What fixes a width, taken away when the mail is too wide otherwise.
WIDTH_CSS = frozenset(
    "width min-width margin margin-left margin-right padding-left padding-right white-space float text-indent"
    " letter-spacing word-spacing left right table-layout columns column-width column-count transform".split()
)

STYLE = """
@page {{ size: {width}mm {height}mm; margin: {margin}mm;
        @bottom-center {{ content: counter(page) " / " counter(pages); font: {small}pt sans-serif; color: #666 }} }}
html, body {{ margin: 0; padding: 0; background: white; color: black }}
.x-head {{ width: 100%; table-layout: fixed; border-collapse: collapse; font: {font}pt/1.35 "Liberation Sans", "DejaVu Sans", sans-serif;
          border-bottom: {line}pt solid #999; margin-bottom: {gap}mm }}
.x-head th {{ text-align: left; vertical-align: top; font-weight: normal; color: #555; white-space: nowrap;
             width: {label}mm; padding: 0 0 {cell}mm 0 }}
.x-head td {{ vertical-align: top; padding: 0 0 {cell}mm 0; overflow-wrap: anywhere }}
.x-mail {{ overflow: hidden }}
.m-body {{ font-family: "Liberation Sans", "DejaVu Sans", sans-serif; font-size: 14px; line-height: 1.35; overflow-wrap: break-word }}
.m-body pre {{ white-space: pre-wrap }}
.m-body img {{ max-width: 100% }}
[align=center] > table, center > table {{ margin-left: auto; margin-right: auto }}
.x-plain {{ font: 9.5pt/1.35 "Liberation Mono", "DejaVu Sans Mono", monospace; white-space: pre-wrap; overflow-wrap: anywhere }}
.x-note {{ font-style: italic; color: #555 }}
"""
NARROW_STYLE = "\n.m-body * { overflow-wrap: anywhere; max-width: 100% }"


def main(folder: Path, mode: str) -> int:
    _limit()
    job = json.loads((folder / "job.json").read_text(encoding="utf-8"))
    try:
        pdf = draw_html(job, folder) if mode == "html" else draw_text(job, folder)
        (folder / "mail.pdf").write_bytes(pdf)
    except (Exception, RecursionError) as exc:  # noqa: BLE001 - mailpdf.py goes on with the plain text
        # Only the kind of error: the text may quote the mail.
        print(type(exc).__name__)
        return 1
    return 0


def _limit() -> None:
    resource.setrlimit(resource.RLIMIT_AS, (MAX_MEMORY, MAX_MEMORY))
    resource.setrlimit(resource.RLIMIT_CPU, (MAX_CPU_SECONDS, MAX_CPU_SECONDS))
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_PDF_BYTES, MAX_PDF_BYTES))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    # Tables in tables in tables take WeasyPrint a dozen calls per level.
    sys.setrecursionlimit(10_000)

    def refuse(event: str, args: tuple) -> None:
        # The second lock behind Pictures: nothing drawn here needs these.
        if event in ("socket.connect", "socket.getaddrinfo", "socket.sendto", "subprocess.Popen", "os.system", "os.posix_spawn"):
            raise PermissionError(event)

    sys.addaudithook(refuse)


# ---- drawing -------------------------------------------------------------


def draw_html(job: dict, folder: Path) -> bytes:
    pictures = _pictures(job, folder)
    mail, css = clean(job["html"])
    document = _render(job, mail, css, pictures)
    scale = _width_needed(document)
    if scale > MAX_SCALE:
        mail, css = clean(job["html"], narrow=True)
        css += NARROW_STYLE
        document = _render(job, mail, css, pictures)
        scale = _width_needed(document)
        if scale > MAX_SCALE_NARROWED:
            raise ValueError("too wide")
    if scale > 1:
        document = _render(job, mail, css, pictures, scale)
    return _pdf(document, scale)


def draw_text(job: dict, folder: Path) -> bytes:
    text = job["text"] if job["text"].strip() else text_of(job["html"])
    mail = ElementTree.Element("div", {"class": "x-plain"})
    # One box per line: WeasyPrint takes much longer for one box with all of them.
    for line in text[:MAX_TEXT].strip("\n").split("\n"):
        # Pieces of a line without any space, such as encoded data, for the same reason.
        ElementTree.SubElement(mail, "div").text = line or "\u00a0"
    if len(text) > MAX_TEXT:
        ElementTree.SubElement(mail, "div", {"class": "x-note"}).text = "The rest of this very long mail was left out."
    elif not text.strip():
        mail[0].set("class", "x-note")
        mail[0].text = "This mail has no text."
    return _pdf(_render(job, mail, "", _pictures({}, folder)), 1)


def _render(job: dict, mail: ElementTree.Element, css: str, pictures, scale: float = 1):
    from weasyprint import HTML

    html = ElementTree.Element("html")
    head = ElementTree.SubElement(html, "head")
    ElementTree.SubElement(head, "title").text = job["title"] or "Mail"
    style = ElementTree.SubElement(head, "style")
    style.text = STYLE.format(
        width=PAGE_WIDTH * scale, height=PAGE_HEIGHT * scale, margin=MARGIN * scale, font=9.5 * scale, small=7.5 * scale,
        line=0.5 * scale, gap=5 * scale, cell=1 * scale, label=25 * scale,
    )
    ElementTree.SubElement(head, "style").text = css
    body = ElementTree.SubElement(html, "body")
    table = ElementTree.SubElement(body, "table", {"class": "x-head"})
    for label, values in job["headers"]:
        row = ElementTree.SubElement(table, "tr")
        ElementTree.SubElement(row, "th").text = label
        cell = ElementTree.SubElement(row, "td")
        for value in values:
            ElementTree.SubElement(cell, "div").text = value
    area = ElementTree.SubElement(body, "div", {"class": "x-mail"})
    area.append(mail)

    page = HTML(string="", url_fetcher=pictures, media_type="screen")
    page.wrapper_element = type(page.wrapper_element).from_html_root(html, content_language=None)
    page.etree_element = page.wrapper_element.etree_element
    return page.render(presentational_hints=True, dpi=200, jpeg_quality=85, optimize_images=True)


def _width_needed(document) -> float:
    """How many times wider than the page the mail is; 1 if it fits."""
    from weasyprint.formatting_structure import boxes

    right = 0.0
    for page in document.pages:
        for box in page._page_box.descendants():
            if isinstance(box, (boxes.TextBox, boxes.ReplacedBox, boxes.TableCellBox)):
                right = max(right, box.position_x + box.margin_width() - MARGIN * 96 / 25.4)
    # A pixel of rounding is no reason to draw it all again.
    return max(1.0, (right + 1) / CONTENT_PX) if right > CONTENT_PX + 1 else 1.0


def _pdf(document, scale: float) -> bytes:
    return document.write_pdf(zoom=1 / scale, dpi=200, jpeg_quality=85, optimize_images=True)


# ---- pictures ------------------------------------------------------------


def _pictures(job: dict, folder: Path):
    from weasyprint.urls import URLFetcher, URLFetcherResponse

    files = {cid.strip("<> ").lower(): folder / name for cid, name in job.get("images", {}).items()}

    class Pictures(URLFetcher):
        """The mail's own pictures; everything else, from http to file, is refused."""

        def fetch(self, url: str, headers=None) -> URLFetcherResponse:
            scheme, _, rest = url.partition(":")
            if scheme.lower() == "cid":
                path = files.get(unquote(rest).strip("<> ").lower())
                if path is None:
                    raise ValueError("no such picture in the mail")
                data = path.read_bytes()
            elif scheme.lower() == "data":
                data = _data_url(rest)
            else:
                raise ValueError("not loaded")
            return URLFetcherResponse(url, data, {"Content-Type": f"image/{_picture_format(data).lower()}"})

    return Pictures()


def _data_url(rest: str) -> bytes:
    head, comma, data = rest.partition(",")
    if not comma or len(data) > MAX_DATA_URL or not head.lower().startswith("image/") or not head.lower().endswith(";base64"):
        raise ValueError("not a small picture")
    try:
        return base64.b64decode(unquote(data))
    except binascii.Error:
        raise ValueError("not base64") from None


def _picture_format(data: bytes) -> str:
    """Told by the content. SVG isn't among them: it is a document of its own that can refer to others."""
    from PIL import Image

    with Image.open(io.BytesIO(data), formats=IMAGE_FORMATS) as image:
        if image.width * image.height > MAX_IMAGE_PIXELS:
            raise ValueError("picture too large")
        return image.format or ""


# ---- cleaning ------------------------------------------------------------


def clean(html: str, narrow: bool = False) -> tuple[ElementTree.Element, str]:
    """The mail as a <div class="m-body"> of harmless elements, and its CSS, made to apply only there.

    `narrow`: without the CSS and attributes that fix a width.
    """
    import tinyhtml5

    root = tinyhtml5.parse(html, namespace_html_elements=False)
    css = [
        _style_sheet(element.text or "", narrow)
        for element in root.iter("style")
        if _media_applies(_tokens(element.get("media", "")))
    ]
    source = root.find("body")
    if source is None:  # a <frameset>
        raise ValueError("no body")
    mail = ElementTree.Element("div")
    stack = [(source, mail)]
    _copy_attributes(source, mail, narrow)
    mail.set("class", f"m-body {mail.get('class', '')}".strip())
    while stack:
        old, new = stack.pop()
        new.text = old.text
        last = None
        for child in old:
            tag = child.tag.lower() if isinstance(child.tag, str) else ""  # "": a comment
            if not tag or tag in DROPPED or not re.fullmatch(r"[a-z][a-z0-9_-]*", tag):
                # The text behind it is not part of it.
                if child.tail:
                    if last is None:
                        new.text = (new.text or "") + child.tail
                    else:
                        last.tail = (last.tail or "") + child.tail
                continue
            last = ElementTree.SubElement(new, RENAMED.get(tag, tag))
            last.tail = child.tail
            _copy_attributes(child, last, narrow)
            stack.append((child, last))
    return mail, "\n".join(css)


def _copy_attributes(old: ElementTree.Element, new: ElementTree.Element, narrow: bool) -> None:
    for name, value in old.attrib.items():
        if not isinstance(name, str):
            continue
        name = name.lower()
        if new.tag == "a" and name == "href":
            # WeasyPrint would copy the target of an "attachment" link into
            # the PDF; without `rel` and with these schemes it is only a link.
            if value.strip().lower().startswith(LINKS):
                new.set("href", value.strip())
        elif new.tag == "img" and name == "src":
            if value.strip().lower().startswith(("cid:", "data:image/")):
                new.set("src", value.strip())
        elif name == "style":
            declarations = _declarations(value, narrow)
            if declarations:
                new.set("style", declarations)
        elif name in ("colspan", "rowspan", "span"):
            # A table a million columns wide takes all the memory there is.
            digits = re.match(r"\s*(\d{1,6})", value)
            if digits:
                new.set(name, str(min(int(digits[1]), 100)))
        elif name in ATTRIBUTES and not (narrow and name in ("width", "nowrap") and new.tag != "img"):
            new.set(name, value)


def _tokens(css: str) -> list:
    import tinycss2

    return tinycss2.parse_component_value_list(css, skip_comments=True)


def _style_sheet(css: str, narrow: bool) -> str:
    import tinycss2

    return _rules(tinycss2.parse_stylesheet(css, skip_comments=True, skip_whitespace=True), narrow)


def _rules(rules: list, narrow: bool, depth: int = 0) -> str:
    """Style rules, for the mail only. Of the @-rules only @media: no @import, @font-face or @page."""
    import tinycss2

    result = []
    for rule in rules:
        if rule.type == "qualified-rule":
            selectors, declarations = _selectors(rule.prelude), _declarations(rule.content, narrow)
            if selectors and declarations:
                # One rule each: a selector WeasyPrint doesn't know spoils only itself.
                result += [f"{selector} {{ {declarations} }}" for selector in selectors]
        elif rule.type == "at-rule" and rule.lower_at_keyword == "media" and rule.content is not None and depth < 5:
            if _media_applies(rule.prelude):
                inner = tinycss2.parse_rule_list(rule.content, skip_comments=True, skip_whitespace=True)
                result.append(_rules(inner, narrow, depth + 1))
    return "\n".join(result)


def _selectors(prelude: list) -> list[str]:
    """Each selector with .m-body in front, or in the place of html and body."""
    import tinycss2

    result = []
    for tokens in _split(prelude):
        inner = False
        while tokens:
            first = tokens[0]
            if first.type == "ident" and first.lower_value in ("html", "body"):
                tokens, inner = tokens[1:], True
            elif len(tokens) > 1 and first == ":" and tokens[1].type == "ident" and tokens[1].lower_value == "root":
                tokens, inner = tokens[2:], True
            elif inner and _next_is_body(tokens):
                tokens = tokens[1:]
            else:
                break
        text = tinycss2.serialize(tokens)
        if "{" in text or "&" in text or not (inner or text.strip()):
            continue
        result.append(f".m-body{text}" if inner else f".m-body {text.strip()}")
    return result


def _next_is_body(tokens: list) -> bool:
    """Whether only blanks and ">" stand before a "body", as in "html > body"."""
    for token in tokens:
        if token.type != "whitespace" and token != ">":
            return token.type == "ident" and token.lower_value == "body"
    return False


def _split(tokens: list) -> list[list]:
    parts: list[list] = [[]]
    for token in tokens:
        if token == ",":
            parts.append([])
        else:
            parts[-1].append(token)
    for part in parts:
        while part and part[0].type == "whitespace":
            part.pop(0)
        while part and part[-1].type == "whitespace":
            part.pop()
    return parts


def _declarations(css, narrow: bool) -> str:
    import tinycss2

    result = []
    for item in tinycss2.parse_blocks_contents(css, skip_comments=True, skip_whitespace=True):
        if item.type != "declaration" or item.lower_name in DROPPED_CSS or item.lower_name.startswith(("-weasy-", "-prince-")):
            continue
        if narrow and item.lower_name in WIDTH_CSS:
            continue
        value = tinycss2.serialize(item.value).strip()
        if item.lower_name == "float" and "footnote" in value.lower():
            continue
        result.append(f"{item.name}: {value}{' !important' if item.important else ''}")
    return "; ".join(result)


def _media_applies(query: list) -> bool:
    """Whether a media query holds for a screen as wide as the page. Phone layouts don't."""
    if not [token for token in query if token.type != "whitespace"]:
        return True
    return any(_media_part_applies(part) for part in _split(query))


def _media_part_applies(tokens: list) -> bool:
    for token in tokens:
        if token.type == "ident" and token.lower_value in ("all", "screen", "only", "and"):
            continue
        if token.type == "whitespace":
            continue
        if token.type != "() block":
            return False
        inner = [part for part in token.content if part.type != "whitespace"]
        if len(inner) != 3 or inner[0].type != "ident" or inner[1] != ":" or inner[2].type != "dimension":
            return False
        width = inner[2].value * {"px": 1, "em": 16, "rem": 16}.get(inner[2].lower_unit, float("nan"))
        name = inner[0].lower_value
        if not (name == "min-width" and width <= CONTENT_PX or name == "max-width" and width >= CONTENT_PX):
            return False
    return bool(tokens)


# ---- the text of an HTML mail --------------------------------------------


class _Text(HTMLParser):
    """The bare text, for when the HTML can't be drawn. A second parser on purpose: the first may be what failed."""

    BREAKS = frozenset("p div br tr li h1 h2 h3 h4 h5 h6 table ul ol blockquote pre hr section article header footer".split())
    HIDDEN = frozenset(("script", "style", "title", "template"))

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.hidden = ""

    def handle_starttag(self, tag, attrs):
        if tag in self.HIDDEN:
            self.hidden = tag
        elif tag in self.BREAKS:
            self.parts.append("\n")
        elif tag in ("td", "th"):
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if tag == self.hidden:
            self.hidden = ""
        elif tag in self.BREAKS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(re.sub(r"\s+", " ", data))


def text_of(html: str) -> str:
    parser = _Text()
    parser.feed(html)
    parser.close()
    lines = [" ".join(line.split()) for line in "".join(parser.parts).split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1]), sys.argv[2]))
