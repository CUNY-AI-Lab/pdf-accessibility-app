"""The shape of the tag tree, as the Tagged PDF Best Practice Guide gives it:
sections, the document title, table row groups, Layout boxes, replacement
text on Spans, and typed artifacts."""

import pikepdf
import pytest

from app.pipeline.tagger import StructTreeBuilder, _allocate_fragment_mcid, tag_pdf
from app.services.structure_text import screen_reader_text
from tests.pdf_fixtures import helvetica, rendered
from tests.test_tagger_image_regions import (
    CODE,
    LOGO,
    POSTER,
    approved,
    figure,
    page_with_images,
    place,
    tagged,
)
from tests.test_tagger_tables import _fixture, _tables, _tag


def _builder(title: str | None = None) -> tuple[StructTreeBuilder, pikepdf.Object]:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(200, 200))
    builder = StructTreeBuilder(pdf, document_title=title)
    builder.setup()
    return builder, page.obj


def _shape(node):
    """Each element's role, with its element children when it has any."""
    if isinstance(node, pikepdf.Array):
        return [shape for kid in node for shape in _shape(kid)]
    if not isinstance(node, pikepdf.Dictionary) or node.get("/Type") != "/StructElem":
        return []
    kids = _shape(node.get("/K"))
    return [(str(node.S)[1:], kids) if kids else str(node.S)[1:]]


def _elements(node):
    if isinstance(node, pikepdf.Array):
        return [found for kid in node for found in _elements(kid)]
    if not isinstance(node, pikepdf.Dictionary) or node.get("/Type") != "/StructElem":
        return []
    return [node, *_elements(node.get("/K"))]


def _heading(level: int, text: str, **extra) -> dict:
    return {"type": "heading", "level": level, "text": text, **extra}


def _paragraph(text: str) -> dict:
    return {"type": "paragraph", "text": text}


def test_each_heading_and_what_follows_it_is_a_section_nested_by_level():
    builder, page = _builder()
    for elem in [
        _paragraph("Before any heading"),
        _heading(1, "One"), _paragraph("a"),
        _heading(2, "One.one"), _paragraph("b"),
        _heading(2, "One.two"),
        _heading(1, "Two"), _paragraph("c"),
    ]:
        _allocate_fragment_mcid(builder, elem, 0, page, {}, set())
    builder.finalize()

    assert _shape(builder.doc_elem) == [("Document", [
        "P",
        ("Sect", ["H1", "P", ("Sect", ["H2", "P"]), ("Sect", ["H2"])]),
        ("Sect", ["H1", "P"]),
    ])]
    # Every element is among its parent's children, and every MCID's
    # ParentTree entry is still the element holding that MCID.
    for elem in _elements(builder.doc_elem.K):
        assert any(kid.objgen == elem.objgen for kid in _elements(elem.P.K))
    (key, holders) = list(builder.struct_tree_root.ParentTree.Nums)
    assert int(key) == 0
    for mcid, holder in enumerate(holders):
        assert holder.K.MCID == mcid


def _roles(builder: StructTreeBuilder) -> list[str]:
    return [str(elem.S) for elem in _elements(builder.doc_elem.K) if elem.S != "/Sect"]


def test_the_title_is_an_h1_only_when_it_is_the_only_h1():
    builder, page = _builder(title="Annual Report")
    for elem in [_heading(1, "Annual report"), _heading(1, "Introduction"), _heading(3, "Scope")]:
        _allocate_fragment_mcid(builder, elem, 0, page, {}, set())
    builder.finalize()
    # Another H1 follows, so the title is a Title role-mapped to P, and the
    # remaining headings start at H1 and skip no level (BPG 4.2.2.2).
    assert _roles(builder) == ["/Title", "/H1", "/H2"]
    assert builder.struct_tree_root.RoleMap.Title == "/P"

    builder, page = _builder(title="Annual Report")
    for elem in [_heading(1, "Annual report"), _heading(2, "Introduction")]:
        _allocate_fragment_mcid(builder, elem, 0, page, {}, set())
    builder.finalize()
    assert _roles(builder) == ["/H1", "/H2"]
    assert "/RoleMap" not in builder.struct_tree_root

    # Shown twice, the title is an H1 once (BPG 4.2.2.2).
    builder, page = _builder(title="Annual Report")
    for elem in [_heading(1, "Annual report"), _heading(2, "Introduction"),
                 _heading(1, "Annual Report"), _heading(2, "Contact")]:
        _allocate_fragment_mcid(builder, elem, 0, page, {}, set())
    builder.finalize()
    assert _roles(builder) == ["/H1", "/H2", "/Title", "/H2"]


def test_the_structure_steps_title_block_counts_as_the_title():
    builder, page = _builder()
    for elem in [_heading(1, "Cover words", _is_title=True), _heading(1, "Chapter")]:
        _allocate_fragment_mcid(builder, elem, 0, page, {}, set())
    builder.finalize()
    assert _roles(builder) == ["/Title", "/H1"]


@pytest.mark.asyncio
async def test_header_rows_are_a_thead_and_the_other_rows_a_tbody(tmp_path):
    rows = [["Week", "Date", "Topic"], ["1", "9/1", "Course introduction"],
            ["2", "9/8", "Research and discussion"]]
    with pikepdf.open(await _tag(tmp_path, rows, style="bold")) as pdf:
        (table,) = _tables(pdf.Root.StructTreeRoot)
        assert [(str(group.S), len(group.K)) for group in table.K] == [("/THead", 1), ("/TBody", 2)]
        assert all(row.P == group and row.S == "/TR" for group in table.K for row in group.K)
    # With no header row, the rows stay the table's own children.
    with pikepdf.open(await _tag(tmp_path, rows)) as pdf:
        (table,) = _tables(pdf.Root.StructTreeRoot)
        assert [str(row.S) for row in table.K] == ["/TR"] * 3


def _layout(node) -> pikepdf.Dictionary:
    attributes = node.A if isinstance(node.A, pikepdf.Array) else [node.A]
    (layout,) = [a for a in attributes if a.get("/O") == "/Layout"]
    return layout


@pytest.mark.asyncio
async def test_a_table_gets_a_layout_box_beside_its_table_attributes(tmp_path):
    source, output = tmp_path / "input.pdf", tmp_path / "tagged.pdf"
    rows = [["Week", "Date"], ["1", "9/1"], ["2", "9/8"]]
    structure = _fixture(source, rows, headers={(0, 0): "Column", (0, 1): "Column"})
    structure["elements"][0]["table_summary"] = "When each week meets."
    await tag_pdf(source, output, structure, [], language="en")
    assert rendered(source) == rendered(output)
    # The fixture's cell boxes are their glyphs' boxes grown by a point.
    glyphs = [cell["bbox"] for cell in structure["elements"][0]["cells"]]
    expected = [min(b["l"] for b in glyphs) + 1, min(b["b"] for b in glyphs) + 1,
                max(b["r"] for b in glyphs) - 1, max(b["t"] for b in glyphs) - 1]
    with pikepdf.open(output) as pdf:
        (table,) = _tables(pdf.Root.StructTreeRoot)
        layout = _layout(table)
        assert layout.Placement == "/Block"
        assert [float(v) for v in layout.BBox] == pytest.approx(expected, abs=0.6)
        (summary,) = [a for a in table.A if a.get("/O") == "/Table"]
        assert str(summary.Summary) == "When each week meets."


def _figure_boxes(path) -> dict[str, list[float]]:
    with pikepdf.open(path) as pdf:
        return {
            str(node.Alt): [float(v) for v in _layout(node).BBox]
            for node in _elements(pdf.Root.StructTreeRoot.K) if node.S == "/Figure"
        }


@pytest.mark.asyncio
async def test_a_figure_gets_the_box_of_the_picture_it_shows(tmp_path):
    (tmp_path / "whole").mkdir()
    (tmp_path / "parts").mkdir()
    # A whole image: the box it is placed in.
    source = page_with_images(tmp_path / "whole" / "banner.pdf", place("Im0", 100, 120, 200, 100))
    output = await tagged(
        source, figure(0, {"l": 115, "b": 130, "r": 285, "t": 210}),
        alt_texts=[approved(0, "Banner")],
    )
    assert _figure_boxes(output) == {"Banner": pytest.approx([100, 120, 300, 220], abs=0.01)}
    # Described parts of a larger image, each painted again within its clip.
    source = page_with_images(tmp_path / "parts" / "poster.pdf", place("Im0", *POSTER))
    output = await tagged(
        source, figure(0, LOGO), figure(1, CODE),
        alt_texts=[approved(0, "College logo"), approved(1, "Code to scan")],
    )
    boxes = _figure_boxes(output)
    assert boxes["College logo"] == pytest.approx([60, 110, 120, 150], abs=0.01)
    assert boxes["Code to scan"] == pytest.approx([280, 110, 330, 160], abs=0.01)


def _one_line(path, text: bytes, *, to_unicode: bytes | None = None, times: int = 1):
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(300, 200))
    font = helvetica(pdf)
    if to_unicode is not None:
        font.ToUnicode = pdf.make_stream(to_unicode)
    page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))
    page.Contents = pdf.make_stream(b" ".join([b"BT /F1 12 Tf 40 100 Td " + text + b" TJ ET"] * times))
    pdf.save(path)


async def _read_paragraph(tmp_path, text: str) -> tuple[pikepdf.Pdf, list, str]:
    source, output = tmp_path / "source.pdf", tmp_path / "tagged.pdf"
    await tag_pdf(source, output, {"elements": [{
        "type": "paragraph", "page": 0, "text": text,
        "bbox": {"l": 35, "b": 95, "r": 220, "t": 115},
    }]}, [], language="en")
    assert rendered(source) == rendered(output)
    pdf = pikepdf.open(output)
    spans = [
        str(instruction.operands[1].ActualText)
        for instruction in pikepdf.parse_content_stream(pdf.pages[0])
        if str(instruction.operator) == "BDC" and instruction.operands[0] == "/Span"
    ]
    return pdf, spans, screen_reader_text(output)


@pytest.mark.asyncio
@pytest.mark.parametrize(("drawn", "text", "spans"), [
    # TeX draws an acute after its e, moved back over it,
    (rb"[(The cafe) 556 (\264) -223 ( au lait)]", "The café au lait", ["é"]),
    # and a diaeresis before its o, which is then drawn under it.
    (rb"[(M) (\250) 333 (obius strip)]", "Möbius strip", ["ö"]),
    # An accent drawn beside a letter, not over it, stays a character.
    (rb"[(Don) (\264) (t tag it)]", "Don´t tag it", []),
    # A pair drawn by two instructions is one Span around both, never a
    # Span each, one with an empty /ActualText that PDFium would ignore;
    (rb"[(The cafe)] TJ /F1 12 Tf [556 (\264) -223 ( au lait)]", "The café au lait", ["é"]),
    # but not when the accent comes first, as PDFium would read the letter
    # in the accent's place and split the word.
    (rb"[(M) (\250)] TJ /F1 12 Tf [333 (obius strip)]", "M¨obius strip", []),
])
async def test_an_accent_drawn_over_its_letter_reads_with_it_on_a_span(tmp_path, drawn, text, spans):
    _one_line(tmp_path / "source.pdf", drawn)
    pdf, found, heard = await _read_paragraph(tmp_path, text)
    with pdf:
        (paragraph,) = [e for e in _elements(pdf.Root.StructTreeRoot.K) if e.S == "/P"]
        # The paragraph keeps its own glyphs; only the accented letter is
        # replaced, by Span marked content (BPG 5.5.3, Example A).
        assert all("/ActualText" not in e for e in _elements(paragraph))
        assert found == spans
    assert text in heard


@pytest.mark.asyncio
@pytest.mark.parametrize("times", [1, 2])
async def test_a_ligature_reads_as_its_letters_on_a_span(tmp_path, times):
    cmap = (
        b"/CIDInit /ProcSet findresource begin 12 dict begin begincmap\n"
        b"/CMapName /Ligature def /CMapType 2 def\n"
        b"1 begincodespacerange <00> <FF> endcodespacerange\n"
        b"1 beginbfchar <80> <FB01> endbfchar\n"
        b"endcmap CMapName currentdict /CMap defineresource pop end end"
    )
    # Code 128 draws the Euro sign, but reads as the fi ligature.
    # Drawn twice over itself (fake bold), each drawing reads as its own.
    _one_line(tmp_path / "source.pdf", rb"[(A \200rst look)]", to_unicode=cmap, times=times)
    pdf, spans, heard = await _read_paragraph(tmp_path, "A first look")
    with pdf:
        (paragraph,) = [e for e in _elements(pdf.Root.StructTreeRoot.K) if e.S == "/P"]
        assert all("/ActualText" not in e for e in _elements(paragraph))
        assert spans == ["fi"] * times
    assert "A first look" in heard


@pytest.mark.asyncio
async def test_a_corrected_cell_keeps_its_role_and_reads_its_correction(tmp_path):
    source, output = tmp_path / "input.pdf", tmp_path / "tagged.pdf"
    structure = _fixture(source, [["Code", "Amount"], ["A17", "42"], ["B92", "67"]])
    structure["elements"][0]["cells"][2]["actual_text"] = "AI7"
    await tag_pdf(source, output, structure, [], language="en")
    with pikepdf.open(output) as pdf:
        (cell,) = [
            e for e in _elements(pdf.Root.StructTreeRoot.K)
            if e.S in {"/TD", "/TH"} and any("/ActualText" in k for k in _elements(e.K))
        ]
        # On a Span inside the cell (BPG 5.5.3.1, Example B), not the cell.
        assert "/ActualText" not in cell
        (span,) = _elements(cell.K)
        assert span.S == "/Span" and str(span.ActualText) == "AI7"
    assert "AI7" in screen_reader_text(output)


@pytest.mark.asyncio
async def test_unowned_paint_is_a_typed_artifact_with_its_box(tmp_path):
    source, output = tmp_path / "source.pdf", tmp_path / "tagged.pdf"
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(300, 200))
    page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=helvetica(pdf)))
    page.Contents = pdf.make_stream(
        b"BT /F1 12 Tf 40 100 Td (Body text) Tj ET 2 w 40 80 m 240 80 l S"
    )
    pdf.save(source)
    await tag_pdf(source, output, {"elements": [{
        "type": "paragraph", "page": 0, "text": "Body text",
        "bbox": {"l": 35, "b": 95, "r": 120, "t": 115},
    }]}, [], language="en")
    assert rendered(source) == rendered(output)
    with pikepdf.open(output) as tagged_pdf:
        (artifact,) = [
            instruction.operands for instruction in pikepdf.parse_content_stream(tagged_pdf.pages[0])
            if instruction.operands and instruction.operands[0] == "/Artifact"
        ]
    assert str(artifact[1].Type) == "/Layout"
    left, bottom, right, top = (float(v) for v in artifact[1].BBox)
    assert left <= 40 and right >= 240 and bottom <= 80 <= top
