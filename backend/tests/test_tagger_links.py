"""A link inside a paragraph stays reachable: nothing above it in the
structure tree carries /ActualText, which would replace the link for a
screen reader."""

import re
from itertools import groupby

import pikepdf
import pytest

from app.pipeline.tagger import tag_pdf
from app.services.structure_text import screen_reader_page_markdown, screen_reader_text
from tests.pdf_fixtures import helvetica

LINES = ["The first line of the paragraph", "see example.org for more", "and the last line here"]


@pytest.mark.asyncio
async def test_a_link_in_a_paragraph_is_not_hidden_by_actual_text(tmp_path):
    source = tmp_path / "link.pdf"
    tagged = tmp_path / "tagged.pdf"
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(612, 792))
    page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=helvetica(pdf)))
    page.Contents = pdf.make_stream(
        " ".join(
            f"BT /F1 10 Tf 72 {700 - 12 * index} Td ({line}) Tj ET"
            for index, line in enumerate(LINES)
        ).encode()
    )
    link = pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name.Annot,
            Subtype=pikepdf.Name.Link,
            Rect=[88, 686, 150, 697],
            A=pikepdf.Dictionary(S=pikepdf.Name.URI, URI=pikepdf.String("https://example.org")),
        )
    )
    page.Annots = pdf.make_indirect(pikepdf.Array([link]))
    pdf.save(source)
    text = " ".join(LINES)

    await tag_pdf(
        input_path=source,
        output_path=tagged,
        structure_json={
            "title": "Links",
            "elements": [
                {
                    "type": "paragraph",
                    "page": 0,
                    "text": text,
                    "bbox": {"l": 70, "b": 673, "r": 250, "t": 712},
                },
            ],
        },
        alt_texts=[],
        language="en",
        original_filename=source.name,
    )

    with pikepdf.open(tagged) as result:

        def link_ancestors(node, ancestors):
            if isinstance(node, pikepdf.Array):
                for kid in node:
                    yield from link_ancestors(kid, ancestors)
            elif isinstance(node, pikepdf.Dictionary) and "/S" in node:
                if node.S == "/Link":
                    yield ancestors
                elif "/K" in node:
                    yield from link_ancestors(node.K, [*ancestors, node])

        found = list(link_ancestors(result.Root.StructTreeRoot.K, []))
        assert len(found) == 1
        assert not any("/ActualText" in ancestor for ancestor in found[0])
    assert " ".join(screen_reader_text(tagged).split()) == text


async def _linked(tmp_path, line: str, *linked: str, raised: str = "") -> tuple[str, list[str]]:
    """What is spoken for a line with a link over each of some parts of it,
    and the links' labels. Courier: every character is 6 points wide, and 3.6
    in the small print of a raised mark."""
    source, tagged = tmp_path / "parts.pdf", tmp_path / "tagged.pdf"
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(612, 792))
    font = pikepdf.Dictionary(
        Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1, BaseFont=pikepdf.Name.Courier,
        Encoding=pikepdf.Name.WinAnsiEncoding,
    )
    page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=pdf.make_indirect(font)))
    starts, at = [], 72.0
    for character in line:
        starts.append(at)
        at += 3.6 if character in raised else 6.0
    starts.append(at)
    drawn = []
    for small, run in groupby(enumerate(line), key=lambda item: item[1] in raised):
        places, characters = zip(*run, strict=True)
        size, height = (6, 704) if small else (10, 700)
        shown = "".join(characters).encode("cp1252").hex()
        drawn.append(f"BT /F1 {size} Tf 1 0 0 1 {starts[places[0]]:.1f} {height} Tm <{shown}> Tj ET")
    page.Contents = pdf.make_stream("\n".join(drawn).encode())
    boxes = [(starts[line.index(part)], starts[line.index(part) + len(part)]) for part in linked]
    page.Annots = pikepdf.Array(
        pdf.make_indirect(
            pikepdf.Dictionary(
                Type=pikepdf.Name.Annot, Subtype=pikepdf.Name.Link, Rect=[left, 696, right, 709],
                A=pikepdf.Dictionary(S=pikepdf.Name.URI, URI=pikepdf.String(f"https://example.org/{n}")),
            )
        )
        for n, (left, right) in enumerate(boxes)
    )
    pdf.save(source)
    await tag_pdf(
        input_path=source,
        output_path=tagged,
        structure_json={
            "title": "Links",
            "elements": [
                {"type": "paragraph", "page": 0, "text": line,
                 "bbox": {"l": 70, "b": 690, "r": 74 + 6 * len(line), "t": 712}},
            ],
        },
        alt_texts=[],
        language="en",
        original_filename=source.name,
    )
    with pikepdf.open(tagged) as result:
        labels = [str(annot.Contents) for annot in result.pages[0].Annots]
    return " ".join(screen_reader_page_markdown(tagged)[0][0].split()), labels


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("line", "linked", "spoken"),
    [
        ("NEFSC 4\u20136, 17\u201321 and more", ["4", "6", "17", "21"],
         "NEFSC <link>4</link>\u2013<link>6</link>, <link>17</link>\u2013<link>21</link> and more"),
        ("as in Figure 3(a) below", ["3"], "as in Figure <link>3</link>(a) below"),
        ("the SAW/SARC update", ["SAW"], "the <link>SAW</link>/SARC update"),
        ("as others found 9,42 before", ["9", "42"],
         "as others found <link>9</link>,<link>42</link> before"),
        ("a cohort of 197,335mt in fall", ["mt"], "a cohort of 197,335<link>mt</link> in fall"),
    ],
)
async def test_each_link_in_a_shared_word_speaks_its_own_part(tmp_path, line, linked, spoken):
    said, labels = await _linked(tmp_path, line, *linked)
    assert said == spoken
    assert labels == linked


@pytest.mark.asyncio
async def test_a_link_on_a_notes_mark_is_the_mark_alone(tmp_path):
    said, labels = await _linked(tmp_path, "with a screen reader1 today", "1", raised="1")
    assert said == "with a screen reader<link>1</link> today"
    assert labels == ["1"]


@pytest.mark.asyncio
async def test_a_notes_link_drawn_over_the_word_before_does_not_cut_it(tmp_path):
    said, labels = await _linked(
        tmp_path, "see Adjustments5 today", "Adjustments", "s5", raised="5"
    )
    assert re.sub(r"\s", "", said) == "see<link>Adjustments</link><link>5</link>today"
    assert labels == ["Adjustments", "5"]


@pytest.mark.asyncio
async def test_a_link_box_that_stops_short_does_not_cut_a_word(tmp_path):
    said, _ = await _linked(tmp_path, "Campus rules 178 and more", "Campus rules 17")
    assert said == "<link>Campus rules 178</link> and more"


@pytest.mark.asyncio
async def test_a_link_on_something_else_does_not_take_letters_it_brushes(tmp_path):
    """Its middle is past the word, as on a picture beside it."""
    said, _ = await _linked(tmp_path, "a cohort of 197,335mt         ", "mt         ")
    assert "197,335mt" in said


@pytest.mark.asyncio
async def test_a_link_goes_to_the_line_whose_words_it_is_over(tmp_path):
    """Layout can draw each line's box a little high, so a link's box fits the
    next line's better than its own."""
    source, tagged = tmp_path / "contents.pdf", tmp_path / "tagged.pdf"
    lines = ["Graphics 10", "Headings 11", "Tables 12"]
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(612, 792))
    page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=helvetica(pdf)))
    page.Contents = pdf.make_stream(
        " ".join(f"BT /F1 10 Tf 72 {700 - 20 * n} Td ({line}) Tj ET" for n, line in enumerate(lines)).encode()
    )
    page.Annots = pikepdf.Array(
        pdf.make_indirect(
            pikepdf.Dictionary(
                Type=pikepdf.Name.Annot, Subtype=pikepdf.Name.Link,
                Rect=[70, 695 - 20 * n, 140, 710 - 20 * n],
                A=pikepdf.Dictionary(S=pikepdf.Name.URI, URI=pikepdf.String(f"https://example.org/{n}")),
            )
        )
        for n in range(3)
    )
    pdf.save(source)
    await tag_pdf(
        input_path=source,
        output_path=tagged,
        structure_json={
            "title": "Links",
            "elements": [
                {"type": "paragraph", "page": 0, "text": line,
                 "bbox": {"l": 64, "b": 702 - 20 * n, "r": 142, "t": 724 - 20 * n}}
                for n, line in enumerate(lines)
            ],
        },
        alt_texts=[],
        language="en",
        original_filename=source.name,
    )
    said = " ".join(screen_reader_page_markdown(tagged)[0][0].split())
    assert said == " ".join(f"<link>{line}</link>" for line in lines)


async def _table(tmp_path, rows: list[list[str]], links: list[list[float]]) -> str:
    """What is spoken for a table of 100-point columns and 20-point rows, the
    first row at the top drawn at 700, with a link over each box."""
    source, tagged = tmp_path / "table.pdf", tmp_path / "tagged.pdf"
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(612, 792))
    page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=helvetica(pdf)))
    page.Contents = pdf.make_stream(
        "\n".join(
            f"BT /F1 10 Tf {72 + 100 * col} {700 - 20 * row} Td ({text}) Tj ET"
            for row, cells in enumerate(rows) for col, text in enumerate(cells)
        ).encode()
    )
    page.Annots = pikepdf.Array(
        pdf.make_indirect(
            pikepdf.Dictionary(
                Type=pikepdf.Name.Annot, Subtype=pikepdf.Name.Link, Rect=box,
                A=pikepdf.Dictionary(S=pikepdf.Name.URI, URI=pikepdf.String(f"https://example.org/{n}")),
            )
        )
        for n, box in enumerate(links)
    )
    pdf.save(source)
    bottom = 696 - 20 * (len(rows) - 1)
    await tag_pdf(
        input_path=source,
        output_path=tagged,
        structure_json={
            "title": "Links",
            "elements": [
                {
                    "type": "table", "page": 0, "num_rows": len(rows), "num_cols": len(rows[0]),
                    "bbox": {"l": 70, "b": bottom, "r": 70 + 100 * len(rows[0]), "t": 712},
                    "cells": [
                        {"row": row, "col": col, "text": text.strip(), "row_span": 1, "col_span": 1,
                         "is_header": row == 0,
                         "bbox": {"l": 70 + 100 * col, "b": 696 - 20 * row,
                                  "r": 168 + 100 * col, "t": 712 - 20 * row}}
                        for row, cells in enumerate(rows) for col, text in enumerate(cells)
                    ],
                },
            ],
        },
        alt_texts=[],
        language="en",
        original_filename=source.name,
    )
    return re.sub(r"\s+", " ", screen_reader_page_markdown(tagged)[0][0])


@pytest.mark.asyncio
async def test_a_link_in_a_table_stays_in_its_own_cell(tmp_path):
    """The space drawn before a cell's word is under the link but is read with
    the cell before."""
    said = await _table(
        tmp_path, [["Measure", "Value"], ["Biomass", "52"], [" Full rate", "34"]], [[70, 656, 120, 671]]
    )
    assert re.search(r"52 ?</td>", said)
    assert re.search(r"<t[hd][^>]*><link>Full rate</link></t[hd]> ?<td>34</td>", said)


@pytest.mark.asyncio
async def test_a_link_across_two_cells_leaves_each_its_words(tmp_path):
    said = await _table(
        tmp_path, [["Section", "Page"], ["Weapons policy", "17"]], [[70, 676, 200, 691]]
    )
    assert re.search(r"<link>Weapons policy</link></t[hd]> ?<td>17</td>", said)
