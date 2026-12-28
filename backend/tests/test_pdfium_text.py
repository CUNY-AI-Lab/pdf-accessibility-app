"""Text inside a box as pdfium extracts it: the behaviors the tagger relies
on for element text."""

from pathlib import Path

import pikepdf
import pytest

from app.pipeline.pdfium_text import PdfiumText, raised_letters
from tests.pdf_fixtures import helvetica

WHOLE_PAGE = {"l": 0, "b": 0, "r": 400, "t": 300}


def _page(tmp_path: Path, content: bytes) -> Path:
    path = tmp_path / "page.pdf"
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(400, 300))
    page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=helvetica(pdf)))
    page.Contents = pdf.make_stream(content)
    pdf.save(path)
    return path


def _page_text(tmp_path: Path, content: bytes, box: dict[str, float] = WHOLE_PAGE) -> str:
    with PdfiumText(_page(tmp_path, content)) as pdfium_text:
        return pdfium_text.in_boxes(0, [box])


@pytest.mark.parametrize(
    ("content", "heard"),
    [
        # Words placed by TJ offsets, with no space characters.
        (b"BT /F1 12 Tf 20 250 Td [(In) -600 (addition,) -600 (the)] TJ ET", "In addition, the"),
        # Letter spacing (Tc) within one word.
        (b"BT /F1 12 Tf 4 Tc 20 250 Td (SPACED) Tj ET", "SPACED"),
        # Fake bold: the same string drawn twice, a fraction of a point apart.
        (
            b"BT /F1 12 Tf 20 250 Td (Errors) Tj ET BT /F1 12 Tf 20.3 250 Td (Errors) Tj ET",
            "Errors",
        ),
        # A word hyphenated at a line end.
        (b"BT /F1 12 Tf 20 250 Td (evalu-) Tj 0 -14 Td (ated) Tj ET", "evaluated"),
        # An accent of its own, over the letter after it (as TeX draws them),
        # over the one before it, or over none.
        (b"BT /F1 12 Tf 20 250 Td [(M) -111.5 (\xa8) 444.5 (obius)] TJ ET", "Möbius"),
        (b"BT /F1 12 Tf 20 250 Td [(cafe) 444.5 (\xb4) -111.5 ( noir)] TJ ET", "café noir"),
        (b"BT /F1 12 Tf 20 250 Td (Don\xb4t) Tj ET", "Don´t"),
        # A slash over a relation, as TeX negates one, and beside one.
        (b"BT /F1 12 Tf 20 250 Td [(a) -300 (=) 431 (/) -453 (b)] TJ ET", "a ≠ b"),
        (b"BT /F1 12 Tf 20 250 Td (a/=b) Tj ET", "a/=b"),
        # A space drawn by itself in a line set tight, between words and after a hyphen that breaks one.
        (b"BT /F1 12 Tf 20 250 Td (years) Tj 29.35 0 Td ( ) Tj 1.2 0 Td (in) Tj ET", "years in"),
        (b"BT /F1 12 Tf 20 250 Td (evalu-) Tj 33 0 Td ( ) Tj -33 -14 Td (ated) Tj ET", "evaluated"),
        # Text that shows nothing and takes no room is not a space, before a raised letter either.
        (b"BT /F1 12 Tf 20 250 Td (years) Tj 29.35 0 Td () Tj 0 Tz ( ) Tj 100 Tz (in) Tj ET", "yearsin"),
        (b"BT /F1 12 Tf 20 250 Td (years) Tj 29.35 0 Td 0 Tz ( ) Tj 100 Tz 0 3 Td (in) Tj ET", "yearsin"),
        # Curly quotes (WinAnsi 0x93, 0x94).
        (b"BT /F1 12 Tf 20 250 Td (\x93aircraft\x94) Tj ET", "“aircraft”"),
    ],
)
def test_text_in_boxes(tmp_path, content, heard):
    assert _page_text(tmp_path, content) == heard


def test_box_holds_the_words_it_mostly_covers(tmp_path):
    # "Improvement" in 12 pt Helvetica runs from x=20 to about x=85; a cell
    # box (as Docling gives on scans) that stops at x=70 still holds it,
    # and the word in the next column is left out.
    content = b"BT /F1 12 Tf 20 250 Td (Improvement) Tj 100 0 Td (Decrease) Tj ET"
    box = {"l": 15, "b": 245, "r": 70, "t": 262}
    assert _page_text(tmp_path, content, box) == "Improvement"


def test_box_leaves_out_the_line_below(tmp_path):
    content = b"BT /F1 12 Tf 20 250 Td (First line) Tj 0 -14 Td (second line) Tj ET"
    box = {"l": 15, "b": 248, "r": 200, "t": 262}
    assert _page_text(tmp_path, content, box) == "First line"


def test_box_leaves_out_a_word_it_only_grazes(tmp_path):
    # The box's bottom edge dips a point into the next line's glyphs.
    content = b"BT /F1 12 Tf 20 250 Td (First line) Tj 0 -12 Td (second line) Tj ET"
    box = {"l": 15, "b": 246, "r": 200, "t": 262}
    assert _page_text(tmp_path, content, box) == "First line"


def test_box_holds_its_half_of_a_word_hyphenated_at_a_line_end(tmp_path):
    content = b"BT /F1 12 Tf 20 250 Td (evalu-) Tj 0 -14 Td (ated next) Tj ET"
    box = {"l": 15, "b": 248, "r": 200, "t": 262}
    assert _page_text(tmp_path, content, box) == "evalu"


def test_broken_words_are_those_a_line_end_may_have_broken(tmp_path):
    """Without the punctuation around them. An address is broken only at a hyphen of its own."""
    lines = [rb"\(evalu-", rb"ation\), well-", b"known, www.a-", b"b.edu"]
    content = b"\n".join(b"BT /F1 12 Tf 20 %d Td (%s) Tj ET" % (250 - 14 * n, line) for n, line in enumerate(lines))
    with PdfiumText(_page(tmp_path, content)) as pdfium_text:
        assert pdfium_text.broken_words(0) == ["evalu-/ation", "well-/known"]


@pytest.mark.parametrize(
    ("content", "raised"),
    [
        (b"BT /F1 12 Tf 20 250 Td (some 10) Tj /F1 7 Tf 5 Ts (-4) Tj /F1 12 Tf 0 Ts ( more) Tj ET", [("10", "-4")]),
        # Moved up as TeX does it, on a page set sideways, and in a font of size 1 that its matrix makes larger.
        (b"BT /F1 12 Tf 20 250 Td (some E) Tj /F1 8 Tf 40.7 4.3 Td (2) Tj ET", [("E", "2")]),
        (b"BT /F1 12 Tf 0 1 -1 0 200 20 Tm (E) Tj /F1 8 Tf 0 1 -1 0 195.7 28 Tm (2) Tj ET", [("E", "2")]),
        (b"BT /F1 1 Tf 12 0 0 12 20 250 Tm (E) Tj 8 0 0 8 28 254.3 Tm (2) Tj ET", [("E", "2")]),
        # Lowered, small capitals on the line, the start of a larger line above, and no word before it.
        (b"BT /F1 12 Tf 20 250 Td (H) Tj /F1 8 Tf 8.7 -3 Td (2) Tj ET", []),
        (b"BT /F1 12 Tf 20 250 Td (N) Tj /F1 9 Tf (ASA) Tj ET", []),
        (b"BT /F1 12 Tf 20 250 Td (E) Tj /F1 9 Tf 8 14 Td (Next) Tj ET", []),
        (b"BT /F1 7 Tf 20 254 Td (1) Tj /F1 12 Tf 4 -4 Td (See the inn.) Tj ET", []),
        # Words behind a scan, which are not drawn, are as large as a computer guessed.
        (b"BT 3 Tr /F1 12 Tf 20 250 Td (E) Tj /F1 8 Tf 8 4.3 Td (2) Tj ET", []),
    ],
)
def test_what_is_printed_small_and_raised(tmp_path, content, raised):
    assert raised_letters(_page(tmp_path, content), 0) == raised
