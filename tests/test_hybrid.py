from __future__ import annotations

import pytest
from ocrmypdf.models.ocr_element import BoundingBox, OcrClass, OcrElement

from scanbutler import hybrid


def word(text, left, top, right, bottom):
    return OcrElement(ocr_class=OcrClass.WORD, bbox=BoundingBox(left, top, right, bottom), text=text)


def line(*words):
    box = BoundingBox(
        min(w.bbox.left for w in words), min(w.bbox.top for w in words),
        max(w.bbox.right for w in words), max(w.bbox.bottom for w in words),
    )
    return OcrElement(ocr_class=OcrClass.LINE, bbox=box, children=list(words))


def page(*lines):
    par = OcrElement(ocr_class=OcrClass.PARAGRAPH, bbox=BoundingBox(0, 0, 1000, 1000), children=list(lines))
    return OcrElement(ocr_class=OcrClass.PAGE, bbox=BoundingBox(0, 0, 1000, 1000), children=[par])


def block(kind, left, top, right, bottom, content):
    return {"type": kind, "top_left_x": left, "top_left_y": top, "bottom_right_x": right, "bottom_right_y": bottom,
            "content": content}


PRINTED = line(word("Zutaten:", 100, 100, 250, 140), word("500", 260, 100, 320, 140), word("g", 330, 100, 350, 140),
               word("Mehl", 360, 100, 450, 140))
# Tesseract's reading of a handwritten line.
SCRIBBLE = line(word("Ei@r", 100, 300, 200, 350), word("vcrq;", 210, 300, 330, 350))


def test_plain_strips_markdown():
    assert hybrid.plain("# Title\n\n- **eins**\n1. zwei | drei\n![img](x.png)") == ["Title", "eins", "1. zwei drei"]


@pytest.mark.parametrize(
    "text",
    [
        "3. Dezember 2026",
        "1. Mahnung",
        "2) Anlage",
        "Kunden_Nr. 4_711 und _ALT",
        "Name: ______________",
        "Kalium <5 mg/l, Natrium >7 mg/l",
        "> 5 mg/l",
        "a < b und c > d",
        "~5 km, ca. ~20 min",
        "5 * 3 = 15 * 1",
        "Preis* inkl. MwSt.",
        "zahlt $5 oder $10",
        "#12345",
        "<max@example.com>",
    ],
)
def test_plain_keeps_text_that_only_looks_like_markdown(text):
    assert hybrid.plain(text) == [text]


@pytest.mark.parametrize(
    ("markdown", "text"),
    [
        ("**fett** und *kursiv* und ***beides***", "fett und kursiv und beides"),
        ("__fett__ und _kursiv_, ~~weg~~, `code`", "fett und kursiv, weg, code"),
        ("**Rechnung:** 5", "Rechnung: 5"),
        ("**Wort**teil", "Wortteil"),
        ("x<sup>2</sup> und <b>fett</b><br/>", "x2 und fett"),
        ("$x^2$ und $$y$$", "x^2 und y"),
        ("### Titel", "Titel"),
        ("> Zitat", "Zitat"),
        ("- Punkt", "Punkt"),
        ("[Text](https://example.com)", "Text"),
        (r"4\_711 \*", "4_711 *"),
        (r"3\. Dezember", "3. Dezember"),
    ],
)
def test_plain_strips_real_markdown(markdown, text):
    assert hybrid.plain(markdown) == [text]


def test_plain_strips_emphasis_over_two_lines():
    assert hybrid.plain("**Sehr geehrte\nFrau Muster**") == ["Sehr geehrte", "Frau Muster"]


def test_assign_follows_the_lines():
    lines = ["1gr. Stlck gerauchten Bauch", "anbraunen, mı+ 1-2 Tussen", "Tunika Einbrenne herstaller"]
    words = "1 gr. Stück geräucherten Bauch anbräunen, mit 1-2 Tassen Dunkle Einbrenne herstellen".split()
    assert assign_text(lines, words) == [
        "1 gr. Stück geräucherten Bauch", "anbräunen, mit 1-2 Tassen", "Dunkle Einbrenne herstellen",
    ]


def test_assign_keeps_words_of_a_missed_line():
    # Tesseract missed the middle line entirely: its words follow the line
    # before, marked as belonging to no line Tesseract found.
    lines = ["Eier verquirlen", "Ofen vorheizen"]
    words = "Eier verquirlen Zucker unterheben Ofen vorheizen".split()
    assert assign_text(lines, words) == ["Eier verquirlen Zucker unterheben", "Ofen vorheizen"]
    assert [ok for _, ok in hybrid.assign(lines, words)[0]] == [True, True, False, False]


def test_assign_nothing_matched():
    assert assign_text(["%Ce.", "|"], "Linsen mit Spätzle".split()) == ["Linsen mit Spätzle", ""]


def assign_text(lines, words):
    return [" ".join(w for w, _ in part) for part in hybrid.assign(lines, words)]


def test_missed_line_goes_into_the_gap():
    # Tesseract found lines at 100 and 240 but missed the one at 170.
    first = line(word("Eier", 100, 100, 200, 140), word("verquirlen", 210, 100, 400, 140))
    last = line(word("Ofen", 100, 240, 200, 280), word("vorheizen", 210, 240, 400, 280))
    tree = page(first, last)
    blocks = hybrid.blocks_from_page(
        {"blocks": [block("text", 90, 90, 700, 360, "Eier verquirlen\nZucker unterheben\nOfen vorheizen")]}, 1000, 1000)
    merged, stats = hybrid.merge(tree, blocks)
    assert (stats.lines_kept, stats.lines_added) == (2, 1)
    assert hybrid.text_of(merged).splitlines() == ["Eier verquirlen", "Zucker unterheben", "Ofen vorheizen"]
    new = merged.lines[1]
    assert (new.bbox.top, new.bbox.bottom) == (170, 210)  # where the missed line is


def test_low_confidence_noise_outside_blocks_dropped():
    flourish = line(OcrElement(ocr_class=OcrClass.WORD, bbox=BoundingBox(600, 600, 700, 650), text="%Ce.", confidence=0.2))
    stamp = line(OcrElement(ocr_class=OcrClass.WORD, bbox=BoundingBox(600, 800, 700, 850), text="Eingang", confidence=0.95))
    tree = page(PRINTED, flourish, stamp)
    blocks = hybrid.blocks_from_page({"blocks": [block("text", 90, 90, 460, 150, "Zutaten: 500 g Mehl")]}, 1000, 1000)
    merged, stats = hybrid.merge(tree, blocks)
    assert stats.noise_dropped == 1
    assert hybrid.text_of(merged) == "Zutaten: 500 g Mehl\nEingang\n"


def test_one_block_mixed_lines():
    # One Mistral block over three lines: the printed one stays Tesseract's,
    # the misread one gets Mistral's words on its own line box.
    good = line(word("Zutaten:", 100, 100, 250, 140), word("500", 260, 100, 320, 140), word("g", 330, 100, 350, 140),
                word("Mehl", 360, 100, 450, 140))
    bad = line(word("Tunika", 100, 200, 220, 240), word("Einbrenne", 230, 200, 400, 240), word("herstaller", 410, 200, 600, 240))
    tree = page(good, bad)
    blocks = hybrid.blocks_from_page(
        {"blocks": [block("text", 90, 90, 700, 260, "Zutaten: 500 g Mehl\nDunkle Einbrenne herstellen")]}, 1000, 1000)
    merged, stats = hybrid.merge(tree, blocks)
    assert (stats.lines_kept, stats.lines_replaced) == (1, 1)
    assert hybrid.text_of(merged) == "Zutaten: 500 g Mehl\nDunkle Einbrenne herstellen\n"
    new = merged.lines[-1]
    assert (new.bbox.top, new.bbox.bottom, new.bbox.left, new.bbox.right) == (200, 240, 100, 600)
    assert merged.lines[0].words[0] is good.words[0]  # kept, with its exact position


def test_agreement():
    assert hybrid.agreement("Zutaten: 500 g Mehl", "Zutaten 500g Mehl") == 1.0
    assert hybrid.agreement("Ei@r vcrq;", "Eier verquirlen") < hybrid.KEEP_RATIO
    assert hybrid.agreement("", "Text") == 0.0


def test_blocks_scaled_to_the_image():
    raw = {"dimensions": {"width": 500, "height": 500},
           "blocks": [block("text", 50, 50, 250, 75, "Zutaten"), block("table", 0, 0, 10, 10, "[tbl](tbl)")]}
    [only] = hybrid.blocks_from_page(raw, 1000, 1000)
    assert (only.box.left, only.box.top, only.box.right, only.box.bottom) == (100, 100, 500, 150)


def test_blocks_with_fractions():
    raw = {"blocks": [block("text", 0.1, 0.1, 0.5, 0.15, "Zutaten")]}
    [only] = hybrid.blocks_from_page(raw, 1000, 2000)
    assert (only.box.left, only.box.top, only.box.right, only.box.bottom) == (100, 200, 500, 300)


def test_printed_text_keeps_tesseract_words():
    tree = page(PRINTED)
    blocks = hybrid.blocks_from_page({"blocks": [block("text", 90, 90, 460, 150, "Zutaten: 500 g Mehl")]}, 1000, 1000)
    merged, stats = hybrid.merge(tree, blocks)
    assert merged is tree
    assert (stats.lines_kept, stats.lines_replaced) == (1, 0)


def test_handwriting_replaced_on_tesseracts_line():
    tree = page(PRINTED, SCRIBBLE)
    blocks = hybrid.blocks_from_page(
        {"blocks": [block("text", 90, 90, 460, 150, "Zutaten: 500 g Mehl"),
                    block("text", 90, 290, 600, 360, "Eier verquirlen")]}, 1000, 1000)
    merged, stats = hybrid.merge(tree, blocks)
    assert (stats.lines_kept, stats.lines_replaced) == (1, 1)
    assert hybrid.text_of(merged) == "Zutaten: 500 g Mehl\nEier verquirlen\n"
    new = merged.lines[-1]
    # On the line Tesseract found, not on the whole block.
    assert (new.bbox.top, new.bbox.bottom, new.bbox.left, new.bbox.right) == (300, 350, 100, 330)
    first, second = new.words
    assert first.bbox.right <= second.bbox.left


def test_block_tesseract_saw_nothing_in_gets_stripes():
    tree = page(PRINTED)
    blocks = hybrid.blocks_from_page({"blocks": [block("text", 100, 500, 900, 700, "eins\nzwei")]}, 1000, 1000)
    merged, stats = hybrid.merge(tree, blocks)
    assert stats.lines_replaced == 2
    one, two = merged.lines[-2:]
    assert (one.bbox.top, one.bbox.bottom, two.bbox.top, two.bbox.bottom) == (500, 600, 600, 700)


def test_words_outside_blocks_stay():
    tree = page(PRINTED, SCRIBBLE)
    blocks = hybrid.blocks_from_page({"blocks": [block("text", 90, 290, 600, 360, "Eier verquirlen")]}, 1000, 1000)
    merged, _ = hybrid.merge(tree, blocks)
    assert hybrid.text_of(merged).startswith("Zutaten: 500 g Mehl\n")
    assert "Ei@r" not in hybrid.text_of(merged)


def area(*lines):
    """A Tesseract content area with one paragraph, framed like its lines."""
    par = OcrElement(ocr_class=OcrClass.PARAGRAPH, bbox=lines[0].bbox, children=list(lines))
    return OcrElement(ocr_class=OcrClass.CAREA, bbox=lines[0].bbox, children=[par])


def test_replaced_block_keeps_its_place_in_the_text():
    # Printed head and foot, handwriting between them, each in its own area
    # as Tesseract returns them.
    head = line(word("Rezept", 100, 100, 300, 140))
    hand = line(word("Ei@r", 100, 300, 200, 350), word("vcrq;", 210, 300, 330, 350))
    foot = line(word("Seite", 100, 900, 200, 940), word("2", 210, 900, 230, 940))
    tree = OcrElement(ocr_class=OcrClass.PAGE, bbox=BoundingBox(0, 0, 1000, 1000), children=[area(head), area(hand), area(foot)])
    blocks = hybrid.blocks_from_page({"blocks": [block("text", 90, 90, 400, 150, "Rezept"),
                                                 block("text", 90, 290, 600, 360, "Eier verquirlen"),
                                                 block("text", 90, 890, 400, 950, "Seite 2")]}, 1000, 1000)
    merged, _ = hybrid.merge(tree, blocks)
    assert hybrid.text_of(merged) == "Rezept\nEier verquirlen\nSeite 2\n"
    # The renderer walks paragraphs; none may sit inside another one.
    assert all(c.ocr_class != OcrClass.PARAGRAPH for p in merged.paragraphs for c in p.children)


def test_stripes_go_in_by_height():
    head = line(word("Rezept", 100, 100, 300, 140))
    foot = line(word("Seite", 100, 900, 200, 940), word("2", 210, 900, 230, 940))
    tree = OcrElement(ocr_class=OcrClass.PAGE, bbox=BoundingBox(0, 0, 1000, 1000), children=[area(head), area(foot)])
    blocks = hybrid.blocks_from_page({"blocks": [block("text", 100, 500, 900, 600, "nur Mistral")]}, 1000, 1000)
    merged, _ = hybrid.merge(tree, blocks)
    assert hybrid.text_of(merged) == "Rezept\nnur Mistral\nSeite 2\n"


# --- Line correction (Claude) ---------------------------------------------------


LAST = line(word("Ofen", 100, 600, 180, 640), word("vorheizen", 190, 600, 330, 640))


def test_numbered_lines():
    assert hybrid.numbered_lines(page(PRINTED, SCRIBBLE)) == ["1: Zutaten: 500 g Mehl", "2: Ei@r vcrq;"]


def test_correct_replaces_misread_lines_on_their_own_place():
    merged, stats = hybrid.correct(page(PRINTED, SCRIBBLE), {1: "Zutaten: 500 g Mehl", 2: "Eier verquirlen"}, {})
    assert hybrid.text_of(merged) == "Zutaten: 500 g Mehl\nEier verquirlen\n"
    assert (stats.lines_kept, stats.lines_replaced) == (1, 1)
    replaced = merged.lines[1]
    assert (replaced.bbox.top, replaced.bbox.bottom) == (300, 350)
    # The printed line keeps Tesseract's words and their exact boxes.
    assert merged.lines[0].words[0].bbox == PRINTED.words[0].bbox


def test_correct_puts_a_missed_line_into_the_gap_below_its_line():
    merged, stats = hybrid.correct(page(PRINTED, SCRIBBLE, LAST), {2: "Eier verquirlen"}, {2: ["Zucker unterheben"]})
    assert hybrid.text_of(merged) == "Zutaten: 500 g Mehl\nEier verquirlen\nZucker unterheben\nOfen vorheizen\n"
    added = merged.lines[2]
    assert 350 <= added.bbox.top < 600 and added.bbox.bottom <= 600
    assert stats.lines_added == 1


def test_correct_without_room_joins_the_missed_text_to_its_line():
    close = line(word("Ofen", 100, 360, 180, 400))
    merged, _ = hybrid.correct(page(SCRIBBLE, close), {1: "Eier verquirlen"}, {1: ["sofort"]})
    assert hybrid.text_of(merged) == "Eier verquirlen sofort\nOfen\n"


def test_correct_adds_lines_above_the_first_and_drops_empty_ones():
    merged, stats = hybrid.correct(page(SCRIBBLE, LAST), {1: ""}, {0: ["Rührkuchen"]})
    assert hybrid.text_of(merged) == "Rührkuchen\nOfen vorheizen\n"
    assert merged.lines[0].bbox.bottom <= 300


def test_correct_puts_lines_on_a_page_tesseract_read_nothing_on():
    empty = OcrElement(ocr_class=OcrClass.PAGE, bbox=BoundingBox(0, 0, 1000, 1000), children=[])
    merged, stats = hybrid.correct(empty, {}, {0: ["Rührkuchen", "Ofen vorheizen"]})
    assert hybrid.text_of(merged) == "Rührkuchen\nOfen vorheizen\n"
    assert stats.lines_added == 2
    first, second = merged.lines
    assert 0 < first.bbox.top < first.bbox.bottom <= second.bbox.top < 1000


def test_correct_keeps_lines_above_the_first_on_the_page():
    near_top = line(word("Ofen", 100, 10, 200, 50), word("vorheizen", 210, 10, 400, 50))
    merged, _ = hybrid.correct(page(near_top), {}, {0: ["Rührkuchen", "Für 12 Stück"]})
    assert hybrid.text_of(merged) == "Rührkuchen\nFür 12 Stück\nOfen vorheizen\n"
    assert all(l.bbox.top >= 0 for l in merged.lines)


def test_correct_leaves_an_emptied_line_out_when_a_missed_line_joins_it():
    tight = line(word("Mehl", 100, 400, 200, 440))
    merged, _ = hybrid.correct(page(SCRIBBLE, tight), {1: ""}, {1: ["Zucker"]})
    assert "Ei@r" not in hybrid.text_of(merged) and "Zucker" in hybrid.text_of(merged)


def test_correct_unchanged_page_is_returned_as_is():
    tree = page(PRINTED)
    assert hybrid.correct(tree, {1: "Zutaten: 500 g Mehl"}, {})[0] is tree


def test_claude_page_is_asked_once_per_image(tmp_path):
    from PIL import Image

    from scanbutler import ocr_plugin

    image = tmp_path / "page.png"
    Image.new("L", (40, 60), 255).save(image)
    asked = []

    def ask(jpeg, numbered):
        asked.append(numbered)
        assert jpeg[:2] == b"\xff\xd8"
        return {"lines": [{"line": 1, "text": "Eier verquirlen"}, {"line": "x", "text": "?"}],
                "missing": [{"after": 1, "text": "Zucker"}, {"after": 1, "text": " "}]}

    reading, _ = ocr_plugin.line_page(image, tmp_path, ["1: Ei@r vcrq;"], ask=ask)
    again, _ = ocr_plugin.line_page(image, tmp_path, ["1: Ei@r vcrq;"], ask=ask)

    assert len(asked) == 1 and again == reading
    assert reading["markdown"] == "Eier verquirlen\nZucker"
    assert ocr_plugin.corrections(reading, 1) == ({1: "Eier verquirlen"}, {1: ["Zucker"]})
    # A line "after" a number beyond the page follows the last line.
    assert ocr_plugin.corrections({"missing": [{"after": 7, "text": "Salz"}]}, 1) == ({}, {1: ["Salz"]})
