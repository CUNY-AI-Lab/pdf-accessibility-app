"""Hebrew drawn as Chrome draws it, a word at a time from the left end of the
line, each word's letters from the left too and marked /ReversedChars."""

import pikepdf
import pytest

from app.pipeline.pdfium_text import PdfiumText
from app.pipeline.tagger import tag_pdf
from app.services.html_export import export_html
from app.services.structure_text import screen_reader_text
from tests.pdf_fixtures import helvetica, rendered

LINES = ["הישיבה נפתחה בשעה תשע", "בנוכחות כל החברים היום"]


def _shown(text: str) -> bytes:
    """The codes that show it from left to right."""
    return bytes(0x20 if letter == " " else 0x61 + ord(letter) - 0x5D0 for letter in reversed(text))


def _hebrew(path, *, whole_lines: bool, link: list[int] | None = None):
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(612, 792))
    font = helvetica(pdf)
    font.ToUnicode = pdf.make_stream(
        b"1 begincodespacerange\n<00> <FF>\nendcodespacerange\n"
        b"2 beginbfrange\n<20> <20> <0020>\n<61> <7B> <05D0>\nendbfrange"
    )
    page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))
    drawn = []
    for number, line in enumerate(LINES):
        for place, piece in enumerate([line] if whole_lines else line.split()[::-1]):
            drawn.append(
                b"BT /ReversedChars BMC /F1 10 Tf %d %d Td (%s) Tj EMC ET"
                % (72 + 60 * place, 700 - 14 * number, _shown(piece))
            )
    page.Contents = pdf.make_stream(b"\n".join(drawn))
    if link:
        page.Annots = pikepdf.Array([pdf.make_indirect(pikepdf.Dictionary(
            Type=pikepdf.Name.Annot, Subtype=pikepdf.Name.Link, Rect=link,
            A=pikepdf.Dictionary(S=pikepdf.Name.URI, URI=pikepdf.String("https://example.org")),
        ))])
    pdf.save(path)
    return {"elements": [{
        "type": "paragraph", "page": 0, "text": " ".join(LINES), "bbox": {"l": 70, "b": 680, "r": 320, "t": 712},
    }]}


@pytest.mark.parametrize("whole_lines", [False, True])
@pytest.mark.parametrize("link", [None, [130, 697, 160, 710]])
async def test_a_line_is_read_from_its_right_end(tmp_path, whole_lines, link):
    source, tagged = tmp_path / "source.pdf", tmp_path / "tagged.pdf"
    structure = _hebrew(source, whole_lines=whole_lines, link=link)

    await tag_pdf(source, tagged, structure, language="he")

    assert screen_reader_text(tagged) == " ".join(LINES)
    assert rendered(tagged) == rendered(source)
    within: list[str] = []
    with pikepdf.open(tagged) as pdf:
        for instruction in pikepdf.parse_content_stream(pdf.pages[0]):
            operator = str(instruction.operator)
            if operator in {"BMC", "BDC"}:
                within.append(str(instruction.operands[0]))
            elif operator == "EMC":
                within.pop()
            elif operator in {"Tj", "TJ"}:
                assert within[-1] == "/ReversedChars" and len(within) == 2
    assert not within


ROWS = [["ספר", "מחבר", "שנה"], ["אהבה", "כהן", "תשע"], ["זיכרון", "לוי", "שבע"]]


@pytest.mark.parametrize("first", ["right", "left"])
@pytest.mark.parametrize("across", [False, True])
async def test_a_tables_columns_may_run_from_either_side(tmp_path, first, across):
    source, tagged = tmp_path / "source.pdf", tmp_path / "tagged.pdf"
    _hebrew(source, whole_lines=True)
    drawn, cells = [], []
    for row, words in enumerate(ROWS):
        for col, word in enumerate(words):
            x, y = 72 + 120 * (2 - col if first == "right" else col), 700 - 30 * row
            drawn.append(b"BT /ReversedChars BMC /F1 10 Tf %d %d Td (%s) Tj EMC ET" % (x, y, _shown(word)))
            cells.append({
                # Read across the text, the table's columns are the grid's rows.
                "row": col if across else row, "col": row if across else col,
                "text": word, "row_span": 1, "col_span": 1,
                "is_header": row == 0, "column_header": row == 0, "row_header": False,
                "bbox": {"l": x - 1, "b": y - 3, "r": x + 60, "t": y + 11},
            })
    with pikepdf.open(source, allow_overwriting_input=True) as pdf:
        pdf.pages[0].Contents = pdf.make_stream(b"\n".join(drawn))
        pdf.save(source)
    table = {
        "type": "table", "page": 0, "num_rows": 3, "num_cols": 3, "cells": cells,
        "bbox": {"l": 70, "b": 600, "r": 400, "t": 715},
    }

    result = await tag_pdf(source, tagged, {"elements": [table]}, language="he")

    heard = screen_reader_text(tagged, markdown=True)
    if across:
        assert [found["cause"] for found in result.table_readability] == ["grid_across_text"]
    else:
        assert result.table_readability == []
        assert "<tr>" + "".join(f"<th>{word}</th>" for word in ROWS[0]) + "</tr>" in heard


async def test_letters_that_share_a_glyph_keep_their_order(tmp_path):
    source, tagged = tmp_path / "source.pdf", tmp_path / "tagged.pdf"
    _hebrew(source, whole_lines=True)
    with pikepdf.open(source, allow_overwriting_input=True) as pdf:
        page = pdf.pages[0]
        # One glyph, b, is lam and alef joined, as Arabic always writes them.
        page.Resources.Font.F1.ToUnicode = pdf.make_stream(
            b"1 begincodespacerange\n<00> <FF>\nendcodespacerange\n"
            b"3 beginbfchar\n<61> <062B>\n<62> <06440627>\n<63> <0629>\nendbfchar"
        )
        page.Contents = pdf.make_stream(b"BT /ReversedChars BMC /F1 10 Tf 72 700 Td (caba) Tj EMC ET")
        pdf.save(source)
    structure = {"elements": [{
        "type": "paragraph", "page": 0, "text": "ثلاثة", "bbox": {"l": 70, "b": 690, "r": 120, "t": 712},
    }]}

    await tag_pdf(source, tagged, structure, language="ar")

    assert screen_reader_text(tagged) == "ثلاثة"
    assert ">ثلاثة<" in export_html(tagged)
    with PdfiumText(tagged) as text:
        assert [word for word, _ in text.words(0)] == ["ثلاثة"]


async def test_the_web_page_is_laid_out_from_the_right(tmp_path):
    source, tagged = tmp_path / "source.pdf", tmp_path / "tagged.pdf"
    await tag_pdf(source, tagged, _hebrew(source, whole_lines=False), language="he")

    page = export_html(tagged)

    assert page.startswith('<!doctype html>\n<html lang="he" dir="rtl">')
    assert " ".join(LINES) in page
