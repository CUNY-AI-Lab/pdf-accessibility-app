"""Born-digital pages position text with scaled text matrices, TJ offsets,
and character spacing. The tagger must know where text really is, and must
tag a table row drawn by one TJ cell by cell without changing how the page
looks."""

from pathlib import Path
from types import SimpleNamespace

import pikepdf
import pytest
from pdfminer.cmapdb import CMap, IdentityCMap, IdentityCMapByte
from pdfminer.high_level import extract_pages
from pdfminer.layout import LTChar

from app.pipeline.page_glyphs import PdfGlyphReader, code_spans, union_bbox
from app.pipeline.tagger import _content_targets, _owner_of, tag_pdf
from app.services.structure_text import screen_reader_text
from tests.pdf_fixtures import helvetica, rendered

CELLS = [["Year", "Crop", "Price"], ["1918", "Wheat", "2.20"], ["1919", "Corn", "1.51"]]
COLUMNS = [72, 200, 330]
ROW_TOPS = [700, 680, 660]
CHAR_SPACING = 0.05  # text space units: half a point under the 10x matrix


def _table_pdf(path: Path) -> None:
    """Each row is one TJ; offsets of -9000 (90 points under the 10x text
    matrix) separate its cells. Rows are 2 text-space units (20 points)
    apart."""
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(612, 792))
    page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=helvetica(pdf)))
    rows = []
    for index, row in enumerate(CELLS):
        cells = " -9000 ".join(f"({text})" for text in row)
        rows.append(("0 -2 Td " if index else "") + f"[{cells}] TJ")
    page.Contents = pdf.make_stream(
        (
            f"BT /F1 1 Tf {CHAR_SPACING} Tc 10 0 0 10 {COLUMNS[0]} {ROW_TOPS[0]} Tm "
            + " ".join(rows)
            + " ET"
        ).encode()
    )
    pdf.save(path)


def _table_structure(path: Path) -> dict:
    """The table as Docling reports it, with each cell's box fitted to the
    glyphs drawn for it."""
    glyphs = [glyph for op in PdfGlyphReader(path).page(0).ops[()] for glyph in op.glyphs]
    cells, cursor = [], 0
    for row, texts in enumerate(CELLS):
        for col, text in enumerate(texts):
            drawn = glyphs[cursor : cursor + len(text)]
            cursor += len(text)
            cells.append(
                {
                    "text": text,
                    "row": row,
                    "col": col,
                    "row_span": 1,
                    "col_span": 1,
                    "column_header": row == 0,
                    "row_header": False,
                    "is_header": row == 0,
                    "bbox": {
                        "l": drawn[0].bbox["l"] - 1,
                        "b": min(g.bbox["b"] for g in drawn) - 1,
                        "r": drawn[-1].bbox["r"] + 1,
                        "t": max(g.bbox["t"] for g in drawn) + 1,
                    },
                }
            )
    return {
        "title": "Prices",
        "elements": [
            {
                "type": "table",
                "page": 0,
                "bbox": {"l": 60, "b": 640, "r": 560, "t": 720},
                "num_rows": 3,
                "num_cols": 3,
                "cells": cells,
            }
        ],
    }


def test_glyph_positions_match_pdfminers_own_layout(tmp_path):
    path = tmp_path / "table.pdf"
    _table_pdf(path)

    measured = sorted(
        (glyph.text, round(glyph.bbox["l"], 3), round(glyph.bbox["r"], 3))
        for op in PdfGlyphReader(path).page(0).ops[()]
        for glyph in op.glyphs
    )
    # pdfminer's own layout groups glyphs into boxes, so compare as sets.
    reference = sorted(
        (char.get_text(), round(char.x0, 3), round(char.x1, 3))
        for page in extract_pages(path)
        for char in _chars(page)
    )
    assert measured == reference
    ops = PdfGlyphReader(path).page(0).ops[()]
    assert [op.text for op in ops] == [" ".join(row) for row in CELLS]
    assert ops[0].bbox["b"] - ops[1].bbox["b"] == pytest.approx(20, abs=0.5)


def _chars(item):
    if isinstance(item, LTChar):
        yield item
    for child in getattr(item, "_objs", []):
        yield from _chars(child)


def _font_that_says(pdf: pikepdf.Pdf, ascent: int, descent: int) -> pikepdf.Object:
    """Helvetica under another name, with other heights for its symbols:
    pdfminer has its own for the real one."""
    font = helvetica(pdf)
    font.BaseFont = pikepdf.Name("/Harbor")
    font.FirstChar, font.LastChar, font.Widths = 32, 126, [500] * 95
    font.FontDescriptor = pdf.make_indirect(pikepdf.Dictionary(
        Type=pikepdf.Name.FontDescriptor, FontName=font.BaseFont, Flags=32, ItalicAngle=0,
        FontBBox=[-200, descent, 1200, ascent], Ascent=ascent, Descent=descent, CapHeight=700, StemV=80,
    ))
    return font


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ascent", "descent"),
    [
        (905, -212),
        # Two copies of Cambria, which has very tall and very deep symbols.
        (3117, -2464),
        (3117, -222),
        (1021, -680),
        (0, 0),
    ],
)
async def test_a_line_is_read_where_it_stands_whatever_its_font_says_of_its_height(tmp_path, ascent, descent):
    source, tagged = tmp_path / "title.pdf", tmp_path / "tagged.pdf"
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(400, 300))
    font = _font_that_says(pdf, ascent, descent)
    page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))
    lines = [("Harbor survey", 24, 240), ("What it counts", 12, 214), ("Forty boats", 12, 200)]
    page.Contents = pdf.make_stream(
        "\n".join(f"BT /F1 {size} Tf 40 {y} Td ({text}) Tj ET" for text, size, y in lines).encode()
    )
    pdf.save(source)
    kinds = ({"type": "heading", "level": 1}, {"type": "heading", "level": 2}, {"type": "paragraph"})
    elements = [
        kind | {"page": 0, "text": text, "bbox": {"l": 38, "b": y - 0.2 * size, "r": 360, "t": y + 0.7 * size}}
        for kind, (text, size, y) in zip(kinds, lines, strict=True)
    ]
    await tag_pdf(source, tagged, {"elements": elements, "title": "Harbor survey"}, [], language="en")

    heard = screen_reader_text(tagged, markdown=True).split("\n")
    assert [line.strip() for line in heard if line.strip()] == ["# Harbor survey", "## What it counts", "Forty boats"]


def test_a_standard_fonts_letters_are_as_wide_as_the_file_says(tmp_path):
    """A tab has no width in the standard tables, and one here."""
    path = tmp_path / "tab.pdf"
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(612, 792))
    font = helvetica(pdf)
    font.FirstChar, font.LastChar = 2, 2
    font.Widths = pikepdf.Array([250])
    page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))
    page.Contents = pdf.make_stream(b"BT /F1 10 Tf 72 700 Td (A\\002B) Tj ET")
    pdf.save(path)
    [op] = PdfGlyphReader(path).page(0).ops[()]
    a, _, b = op.glyphs
    assert b.bbox["l"] - a.bbox["r"] == pytest.approx(2.5)


def test_brackets_that_hang_from_the_line_are_below_it(tmp_path):
    path = tmp_path / "formula.pdf"
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(400, 300))
    font = _font_that_says(pdf, 40, -600)
    page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))
    page.Contents = pdf.make_stream(b"BT /F1 20 Tf 40 200 Td (\\() Tj ET")
    pdf.save(path)
    [op] = PdfGlyphReader(path).page(0).ops[()]
    assert op.bbox["b"] < 200 - 0.6 * 20 and (op.bbox["b"] + op.bbox["t"]) / 2 < 200


@pytest.mark.asyncio
async def test_a_row_drawn_by_one_tj_is_tagged_cell_by_cell(tmp_path):
    source = tmp_path / "table.pdf"
    tagged = tmp_path / "tagged.pdf"
    _table_pdf(source)

    await tag_pdf(
        input_path=source,
        output_path=tagged,
        structure_json=_table_structure(source),
        alt_texts=[],
        language="en",
        original_filename=source.name,
    )

    heard = screen_reader_text(tagged, markdown=True)
    assert "".join(f"<th>{text}</th>" for text in CELLS[0]) in heard
    for row in CELLS[1:]:
        assert "".join(f"<td>{text}</td>" for text in row) in heard
    assert rendered(tagged) == rendered(source)


def _displayed(box: dict[str, float], rotation: int, width: float) -> dict[str, float]:
    """A user-space box on a page of this width as Docling places it, turned
    by /Rotate (0 or 90)."""
    if rotation == 90:
        return {"l": box["b"], "b": width - box["r"], "r": box["t"], "t": width - box["l"]}
    return box


@pytest.mark.asyncio
@pytest.mark.parametrize(("rotation", "matrix"), [(0, "1 0 0 1 72 700"), (90, "0 1 -1 0 300 72")])
async def test_a_row_drawn_by_one_string_is_tagged_cell_by_cell(tmp_path, rotation, matrix):
    """Some producers draw a row as one string, spaces and all. The string is
    cut between glyphs, so each cell holds its own number. Each cell's box
    stops short of its number's last digit, as Docling's often do; the cell
    still holds the whole word. On a page drawn sideways and shown upright by
    /Rotate, the text runs up the page, and words are judged that way."""
    source = tmp_path / "row.pdf"
    tagged = tmp_path / "tagged.pdf"
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(612, 792))
    page.obj["/Rotate"] = rotation
    page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=helvetica(pdf)))
    page.Contents = pdf.make_stream(f"BT /F1 10 Tf {matrix} Tm (55 54 60) Tj ET".encode())
    pdf.save(source)
    glyphs = [
        glyph
        for op in PdfGlyphReader(source).page(0).ops[()]
        for glyph in op.glyphs
        if glyph.text.strip()
    ]
    cells = []
    for col in range(3):
        drawn = _displayed(
            union_bbox(glyph.bbox for glyph in glyphs[2 * col : 2 * col + 2]), rotation, 612
        )
        cells.append(
            {
                "text": "".join(glyph.text for glyph in glyphs[2 * col : 2 * col + 2]),
                "row": 0,
                "col": col,
                "row_span": 1,
                "col_span": 1,
                "bbox": {
                    "l": drawn["l"] - 1,
                    "b": drawn["b"] - 1,
                    "r": drawn["r"] - 3.3,  # 0.6 of a digit's width
                    "t": drawn["t"] + 1,
                },
            }
        )
    table_box = union_bbox(cell["bbox"] for cell in cells)
    structure = {
        "title": "Row",
        "elements": [
            {
                "type": "table",
                "page": 0,
                "bbox": {side: table_box[side] + (5 if side in "rt" else -5) for side in "lbrt"},
                "num_rows": 1,
                "num_cols": 3,
                "cells": cells,
            }
        ],
    }

    await tag_pdf(
        input_path=source,
        output_path=tagged,
        structure_json=structure,
        alt_texts=[],
        language="en",
        original_filename=source.name,
    )

    assert "<td>55</td><td>54</td><td>60</td>" in screen_reader_text(tagged, markdown=True)
    assert rendered(tagged) == rendered(source)


def test_code_spans_follow_the_fonts_code_length():
    one_byte = SimpleNamespace(cmap=IdentityCMapByte())
    two_byte = SimpleNamespace(cmap=IdentityCMap())
    mixed = CMap()
    mixed.code2cid = {0x81: {0x40: 1}, 0x41: 2}
    assert code_spans(one_byte, b"ab") == [(0, 1), (1, 2)]
    assert code_spans(two_byte, b"\x00\x01\x00\x02") == [(0, 2), (2, 4)]
    assert code_spans(SimpleNamespace(cmap=mixed, decode=mixed.decode), b"A\x81\x40A") == [
        (0, 1),
        (1, 3),
        (3, 4),
    ]


def _page_with_ocr_form(path: Path) -> None:
    """Native text drawn by one TJ spanning two paragraphs, then graphics
    state and an OCRmyPDF-style form holding an invisible text layer."""
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(612, 792))
    font = helvetica(pdf)
    form = pdf.make_stream(b"BT 3 Tr /F1 10 Tf 72 500 Td (Hidden words here) Tj ET")
    form.Type = pikepdf.Name.XObject
    form.Subtype = pikepdf.Name.Form
    form.BBox = [0, 0, 612, 792]
    form.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))
    page.Resources = pikepdf.Dictionary(
        Font=pikepdf.Dictionary(F1=font), XObject=pikepdf.Dictionary({"/OCR-abc": form})
    )
    page.Contents = pdf.make_stream(
        b"BT /F1 10 Tf 72 700 Td [(Left) -5000 (Right)] TJ ET\n"
        b"3 w 0.5 g 100 600 200 20 re f\n"
        b"q 1 0 0 1 0 0 cm /OCR-abc Do Q\n"
    )
    pdf.save(path)


def _operators(path: Path) -> list[str]:
    with pikepdf.open(path) as pdf:
        return [
            str(instr.operator)
            for instr in pikepdf.parse_content_stream(pdf.pages[0])
            if str(instr.operator) not in ("BDC", "BMC", "EMC")
        ]


@pytest.mark.asyncio
async def test_splitting_a_tj_leaves_the_rest_of_the_page_in_place(tmp_path):
    source = tmp_path / "page.pdf"
    tagged = tmp_path / "tagged.pdf"
    _page_with_ocr_form(source)
    structure = {
        "title": "Page",
        "elements": [
            {
                "type": "paragraph",
                "page": 0,
                "text": "Left",
                "bbox": {"l": 71, "b": 697, "r": 92, "t": 710},
            },
            {
                "type": "paragraph",
                "page": 0,
                "text": "Right",
                "bbox": {"l": 138, "b": 697, "r": 170, "t": 710},
            },
            {
                "type": "paragraph",
                "page": 0,
                "text": "Hidden words here",
                "bbox": {"l": 71, "b": 497, "r": 170, "t": 510},
            },
        ],
    }

    await tag_pdf(
        input_path=source,
        output_path=tagged,
        structure_json=structure,
        alt_texts=[],
        language="en",
        original_filename=source.name,
    )

    before = _operators(source)
    split_at = before.index("TJ")
    assert _operators(tagged) == [*before[: split_at + 1], "TJ", *before[split_at + 1 :]]
    assert rendered(tagged) == rendered(source)
    assert " ".join(screen_reader_text(tagged).split()) == "Left Right Hidden words here"


def test_estimated_text_leaves_out_tj_position_adjustments():
    from app.pipeline.tagger import _extract_text_from_operands

    array = pikepdf.Array([pikepdf.String("Year"), -5124.6, pikepdf.String("Crop"), 12])
    assert _extract_text_from_operands("TJ", [array]) == "YearCrop"


def test_text_in_a_paragraphs_continuation_box_belongs_to_it():
    """Docling gives a paragraph that continues in the next column a second
    box; text in that box is the paragraph's."""
    paragraph = {
        "type": "paragraph",
        "text": "words",
        "bbox": {"l": 40, "b": 60, "r": 300, "t": 150},
        "extra_bboxes": [{"l": 310, "b": 260, "r": 570, "t": 420}],
    }
    other = {"type": "paragraph", "text": "else", "bbox": {"l": 310, "b": 60, "r": 570, "t": 250}}
    targets = _content_targets([paragraph, other])

    def owner(x, y):
        found = _owner_of({"l": x, "b": y, "r": x + 100, "t": y + 10}, targets)
        return found.elem_idx if found else None

    assert [owner(50, 100), owner(320, 300), owner(320, 100), owner(50, 500)] == [0, 0, 1, None]
