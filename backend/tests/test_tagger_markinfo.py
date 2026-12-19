from pathlib import Path

import pikepdf
import pytest

from app.pipeline.tagger import (
    StructTreeBuilder,
    _allocate_fragment_mcid,
    _complete_table_grid_cells,
    _save_pdf_for_viewer_compatibility,
    _table_summary_text,
    tag_pdf,
)
from app.services.structure_text import screen_reader_text
from tests.fixtures import TEST_SAMPLE_PDF
from tests.pdf_fixtures import helvetica

_CONTENT_PAINT_OPERATORS = frozenset({
    "Tj",
    "TJ",
    "'",
    '"',
    "Do",
    "f",
    "F",
    "f*",
    "S",
    "s",
    "B",
    "B*",
    "b",
    "b*",
    "sh",
    "INLINE IMAGE",
})


def _unmarked_paint_operators(page) -> list[str]:
    depth = 0
    unmarked: list[str] = []
    for instr in pikepdf.parse_content_stream(page):
        op = str(instr.operator)
        if op in {"BDC", "BMC"}:
            depth += 1
        elif op == "EMC":
            depth = max(0, depth - 1)
        elif op in _CONTENT_PAINT_OPERATORS and depth == 0:
            unmarked.append(op)
    return unmarked


@pytest.mark.asyncio
async def test_tag_pdf_sets_markinfo_suspects_false(tmp_path):
    input_pdf = TEST_SAMPLE_PDF
    output_pdf = tmp_path / "tagged.pdf"

    await tag_pdf(
        input_path=input_pdf,
        output_path=output_pdf,
        structure_json={"elements": [], "title": "Test Sample"},
        alt_texts=[],
        language="en",
        original_filename=input_pdf.name,
    )

    with pikepdf.open(output_pdf) as pdf:
        mark_info = pdf.Root["/MarkInfo"]
        assert mark_info["/Marked"] is True
        assert mark_info["/Suspects"] is False
        assert all(page.get("/Tabs") == pikepdf.Name("/S") for page in pdf.pages)


@pytest.mark.asyncio
async def test_tag_pdf_saves_linearized_output_and_sanitizes_leaf_bookmarks(tmp_path):
    input_pdf = tmp_path / "heading.pdf"
    output_pdf = tmp_path / "tagged.pdf"
    _build_single_text_pdf(input_pdf, "Accessible Heading")

    await tag_pdf(
        input_path=input_pdf,
        output_path=output_pdf,
        structure_json={
            "elements": [
                {
                    "type": "heading",
                    "text": "Accessible Heading",
                    "page": 0,
                    "bbox": {"l": 18, "b": 156, "r": 150, "t": 176},
                    "level": 1,
                },
            ],
            "title": "Accessible Heading",
        },
        alt_texts=[],
        language="en",
        original_filename=input_pdf.name,
    )

    with pikepdf.open(output_pdf) as pdf:
        assert pdf.check_linearization() is True
        first_bookmark = pdf.Root["/Outlines"]["/First"]
        assert str(first_bookmark["/Title"]) == "Accessible Heading"
        assert "/Count" not in first_bookmark


def _write_sparse_object_stream_pdf(path: Path, highest: int = 400) -> None:
    """One page whose catalog, page tree and page are in an object stream,
    with most object numbers below ``highest`` unused, as in a form saved
    again by Acrobat."""
    compressed = {
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        2: b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        3: b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] /Contents 4 0 R >>",
    }
    index, body = b"", b""
    for number, data in compressed.items():
        index += b"%d %d " % (number, len(body))
        body += data + b"\n"
    content = b"0 0 m 100 100 l S"
    xref = highest + 1
    out = bytearray(b"%PDF-1.7\n")
    offsets = {}
    for number, data in (
        (4, b"<< /Length %d >>\nstream\n%s\nendstream" % (len(content), content)),
        (
            5,
            b"<< /Type /ObjStm /N %d /First %d /Length %d >>\nstream\n%s%s\nendstream"
            % (len(compressed), len(index), len(index + body), index, body),
        ),
        (highest, b"<< /Producer (sparse) >>"),
    ):
        offsets[number] = len(out)
        out += b"%d 0 obj\n%s\nendobj\n" % (number, data)
    offsets[xref] = len(out)
    position = {number: slot for slot, number in enumerate(compressed)}
    rows = bytearray()
    for number in range(xref + 1):
        if number in position:
            rows += bytes([2]) + (5).to_bytes(2, "big") + position[number].to_bytes(2, "big")
        elif number in offsets:
            rows += bytes([1]) + offsets[number].to_bytes(2, "big") + bytes(2)
        else:
            rows += bytes([0]) + bytes(2) + (65535 if number == 0 else 0).to_bytes(2, "big")
    out += (
        b"%d 0 obj\n<< /Type /XRef /Size %d /W [1 2 2] /Root 1 0 R /Info %d 0 R /Length %d >>\n"
        b"stream\n%s\nendstream\nendobj\nstartxref\n%d\n%%%%EOF\n"
        % (xref, xref + 1, highest, len(rows), bytes(rows), offsets[xref])
    )
    path.write_bytes(bytes(out))


def test_linearized_save_keeps_objects_created_after_reading(tmp_path):
    source = tmp_path / "sparse.pdf"
    output = tmp_path / "saved.pdf"
    _write_sparse_object_stream_pdf(source)
    content = b"/Artifact BMC 0 0 m 100 100 l S EMC"
    with pikepdf.open(source) as pdf:
        assert len(pdf.objects) < 0.5 * max(obj.objgen[0] for obj in pdf.objects)
        root = pdf.make_indirect(pikepdf.Dictionary(Type=pikepdf.Name.StructTreeRoot))
        root.K = pikepdf.Array(
            pdf.make_indirect(
                pikepdf.Dictionary(Type=pikepdf.Name.StructElem, S=pikepdf.Name.P, P=root)
            )
            for _ in range(150)
        )
        pdf.Root.StructTreeRoot = root
        pdf.pages[0].Contents = pdf.make_stream(content)
        _save_pdf_for_viewer_compatibility(pdf, output)

    with pikepdf.open(output) as saved:
        assert saved.is_linearized
        kids = saved.Root.StructTreeRoot.K
        assert len(kids) == 150
        assert all(isinstance(kid, pikepdf.Dictionary) and kid.S == "/P" for kid in kids)
        assert saved.pages[0].Contents.read_bytes() == content
    assert sorted(path.name for path in tmp_path.iterdir()) == ["saved.pdf", "sparse.pdf"]


def _build_ocr_form_text_pdf(
    path: Path,
    *,
    invocation_cm: tuple[int, int, int, int, int, int] | None = None,
) -> None:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(200, 200))
    font = pdf.make_indirect(
        pikepdf.Dictionary(
            {
                "/Type": pikepdf.Name("/Font"),
                "/Subtype": pikepdf.Name("/Type1"),
                "/BaseFont": pikepdf.Name("/Helvetica"),
            }
        )
    )
    font_name = pikepdf.Name("/F1")
    form = pdf.make_stream(
        pikepdf.unparse_content_stream(
            [
                pikepdf.ContentStreamInstruction([], pikepdf.Operator("BT")),
                pikepdf.ContentStreamInstruction([font_name, 12], pikepdf.Operator("Tf")),
                pikepdf.ContentStreamInstruction([20, 160], pikepdf.Operator("Td")),
                pikepdf.ContentStreamInstruction([pikepdf.String("Accessible Heading")], pikepdf.Operator("Tj")),
                pikepdf.ContentStreamInstruction([], pikepdf.Operator("ET")),
                pikepdf.ContentStreamInstruction([], pikepdf.Operator("BT")),
                pikepdf.ContentStreamInstruction([font_name, 12], pikepdf.Operator("Tf")),
                pikepdf.ContentStreamInstruction([20, 120], pikepdf.Operator("Td")),
                pikepdf.ContentStreamInstruction([pikepdf.String("Body text")], pikepdf.Operator("Tj")),
                pikepdf.ContentStreamInstruction([], pikepdf.Operator("ET")),
            ]
        )
    )
    form["/Type"] = pikepdf.Name("/XObject")
    form["/Subtype"] = pikepdf.Name("/Form")
    form["/BBox"] = pikepdf.Array([0, 0, 200, 200])
    form["/Resources"] = pikepdf.Dictionary({"/Font": pikepdf.Dictionary({"/F1": font})})

    page["/Resources"] = pikepdf.Dictionary({"/XObject": pikepdf.Dictionary({"/OCR0": form})})
    page_instructions = [pikepdf.ContentStreamInstruction([], pikepdf.Operator("q"))]
    if invocation_cm is not None:
        page_instructions.append(
            pikepdf.ContentStreamInstruction(list(invocation_cm), pikepdf.Operator("cm"))
        )
    page_instructions.extend(
        [
            pikepdf.ContentStreamInstruction([pikepdf.Name("/OCR0")], pikepdf.Operator("Do")),
            pikepdf.ContentStreamInstruction([], pikepdf.Operator("Q")),
        ]
    )
    page["/Contents"] = pdf.make_stream(pikepdf.unparse_content_stream(page_instructions))
    pdf.save(path)


def _build_page_level_ocr_text_pdf(path: Path) -> None:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(200, 200))
    font = pdf.make_indirect(
        pikepdf.Dictionary(
            {
                "/Type": pikepdf.Name("/Font"),
                "/Subtype": pikepdf.Name("/Type1"),
                "/BaseFont": pikepdf.Name("/Helvetica"),
            }
        )
    )
    image = pdf.make_stream(bytes([255]))
    image["/Type"] = pikepdf.Name("/XObject")
    image["/Subtype"] = pikepdf.Name("/Image")
    image["/Width"] = 1
    image["/Height"] = 1
    image["/ColorSpace"] = pikepdf.Name("/DeviceGray")
    image["/BitsPerComponent"] = 8

    page["/Resources"] = pikepdf.Dictionary({
        "/Font": pikepdf.Dictionary({"/F1": font}),
        "/XObject": pikepdf.Dictionary({"/Im0": image}),
    })
    page["/Contents"] = pdf.make_stream(
        pikepdf.unparse_content_stream(
            [
                pikepdf.ContentStreamInstruction([], pikepdf.Operator("q")),
                pikepdf.ContentStreamInstruction([200, 0, 0, 200, 0, 0], pikepdf.Operator("cm")),
                pikepdf.ContentStreamInstruction([pikepdf.Name("/Im0")], pikepdf.Operator("Do")),
                pikepdf.ContentStreamInstruction([], pikepdf.Operator("Q")),
                pikepdf.ContentStreamInstruction([], pikepdf.Operator("BT")),
                pikepdf.ContentStreamInstruction([pikepdf.Name("/F1"), 12], pikepdf.Operator("Tf")),
                pikepdf.ContentStreamInstruction([3], pikepdf.Operator("Tr")),
                pikepdf.ContentStreamInstruction([1, 0, 0, 1, 20, 160], pikepdf.Operator("Tm")),
                pikepdf.ContentStreamInstruction([pikepdf.String("Accessible Heading")], pikepdf.Operator("Tj")),
                pikepdf.ContentStreamInstruction([1, 0, 0, 1, 20, 130], pikepdf.Operator("Tm")),
                pikepdf.ContentStreamInstruction([pikepdf.String("First paragraph text")], pikepdf.Operator("Tj")),
                pikepdf.ContentStreamInstruction([1, 0, 0, 1, 20, 110], pikepdf.Operator("Tm")),
                pikepdf.ContentStreamInstruction([pikepdf.String("Second paragraph text")], pikepdf.Operator("Tj")),
                pikepdf.ContentStreamInstruction([], pikepdf.Operator("ET")),
            ]
        )
    )
    pdf.save(path)


def _add_unmatched_page_drawing(path: Path) -> None:
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        page = pdf.pages[0]
        instructions = list(pikepdf.parse_content_stream(page))
        decorative_prefix = [
            pikepdf.ContentStreamInstruction([], pikepdf.Operator("q")),
            pikepdf.ContentStreamInstruction([0.9, 0.9, 0.9], pikepdf.Operator("rg")),
            pikepdf.ContentStreamInstruction([0, 0, 12, 12], pikepdf.Operator("re")),
            pikepdf.ContentStreamInstruction([], pikepdf.Operator("f")),
            pikepdf.ContentStreamInstruction([], pikepdf.Operator("Q")),
        ]
        decorative_suffix = [
            pikepdf.ContentStreamInstruction([], pikepdf.Operator("q")),
            pikepdf.ContentStreamInstruction([0, 0, 0], pikepdf.Operator("RG")),
            pikepdf.ContentStreamInstruction([1], pikepdf.Operator("w")),
            pikepdf.ContentStreamInstruction([0, 0], pikepdf.Operator("m")),
            pikepdf.ContentStreamInstruction([20, 0], pikepdf.Operator("l")),
            pikepdf.ContentStreamInstruction([], pikepdf.Operator("S")),
            pikepdf.ContentStreamInstruction([], pikepdf.Operator("Q")),
        ]
        page["/Contents"] = pdf.make_stream(
            pikepdf.unparse_content_stream(
                decorative_prefix + instructions + decorative_suffix
            )
        )
        pdf.save(path)


def _add_unmatched_inline_image(path: Path) -> None:
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        page = pdf.pages[0]
        original = bytes(page.Contents.read_bytes())
        inline_image = (
            b"q 12 0 0 12 0 0 cm "
            b"BI /W 1 /H 1 /BPC 1 /CS /DeviceGray ID \xff EI "
            b"Q\n"
        )
        page["/Contents"] = pdf.make_stream(inline_image + original)
        pdf.save(path)


def _build_single_text_pdf(path: Path, text: str = "Running header") -> None:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(200, 200))
    font = pdf.make_indirect(
        pikepdf.Dictionary(
            {
                "/Type": pikepdf.Name("/Font"),
                "/Subtype": pikepdf.Name("/Type1"),
                "/BaseFont": pikepdf.Name("/Helvetica"),
            }
        )
    )
    page["/Resources"] = pikepdf.Dictionary({"/Font": pikepdf.Dictionary({"/F1": font})})
    page["/Contents"] = pdf.make_stream(
        pikepdf.unparse_content_stream(
            [
                pikepdf.ContentStreamInstruction([], pikepdf.Operator("BT")),
                pikepdf.ContentStreamInstruction([pikepdf.Name("/F1"), 12], pikepdf.Operator("Tf")),
                pikepdf.ContentStreamInstruction([1, 0, 0, 1, 20, 160], pikepdf.Operator("Tm")),
                pikepdf.ContentStreamInstruction([pikepdf.String(text)], pikepdf.Operator("Tj")),
                pikepdf.ContentStreamInstruction([], pikepdf.Operator("ET")),
            ]
        )
    )
    pdf.save(path)


def _artifact_property_dicts(page) -> list[pikepdf.Dictionary]:
    property_dicts: list[pikepdf.Dictionary] = []
    for instr in pikepdf.parse_content_stream(page):
        if str(instr.operator) != "BDC":
            continue
        operands = list(instr.operands)
        if len(operands) >= 2 and operands[0] == pikepdf.Name("/Artifact"):
            property_dicts.append(operands[1])
    return property_dicts


def test_complete_table_grid_cells_requires_explicit_dimensions():
    cells = [{"row": 0, "col": 0, "text": "Header", "is_header": True}]

    assert _complete_table_grid_cells(cells, num_rows=0, num_cols=1) == []
    assert _complete_table_grid_cells(cells, num_rows=1, num_cols=0) == []


def test_complete_table_grid_cells_adds_empty_placeholders_only():
    cells = [
        {"row": 0, "col": 0, "text": "Header", "is_header": True},
        {"row": 1, "col": 1, "text": "Value"},
    ]

    completed = _complete_table_grid_cells(cells, num_rows=2, num_cols=2)

    assert len(completed) == 4
    placeholders = [cell for cell in completed if cell.get("_generated_empty")]
    assert placeholders == [
        {"row": 0, "col": 1, "row_span": 1, "col_span": 1, "text": "", "is_header": False, "_generated_empty": True},
        {"row": 1, "col": 0, "row_span": 1, "col_span": 1, "text": "", "is_header": False, "_generated_empty": True},
    ]
    assert any(cell["text"] == "Header" and cell["is_header"] is True for cell in completed)
    assert any(cell["text"] == "Value" for cell in completed)


def test_table_summary_keeps_only_what_is_not_read_elsewhere():
    # A summary given with the table that says something of its own is kept.
    assert _table_summary_text({
        "caption": "Table 2: Rates",
        "table_summary": "Rates by facility, per year.",
    }) == "Rates by facility, per year."
    # The caption is read as the table's Caption, so a summary that only
    # repeats it adds nothing; the table review's note on its header
    # decision is not addressed to a reader.
    assert _table_summary_text({"caption": "Table 2: Results", "summary": "Table 2 - results"}) == ""
    assert _table_summary_text({
        "table_llm_confirmed": True,
        "table_llm_summary": "Current header row is sufficient.",
    }) == ""
    assert _table_summary_text({}) == ""


def _build_source_alt_figure_pdf(path: Path) -> None:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(200, 200))

    image = pdf.make_stream(bytes([128]))
    image["/Type"] = pikepdf.Name("/XObject")
    image["/Subtype"] = pikepdf.Name("/Image")
    image["/Width"] = 1
    image["/Height"] = 1
    image["/ColorSpace"] = pikepdf.Name("/DeviceGray")
    image["/BitsPerComponent"] = 8

    page["/Resources"] = pikepdf.Dictionary({"/XObject": pikepdf.Dictionary({"/Im0": image})})
    page["/Contents"] = pdf.make_stream(
        pikepdf.unparse_content_stream(
            [
                pikepdf.ContentStreamInstruction([pikepdf.Name("/Figure"), pikepdf.Dictionary(MCID=0)], pikepdf.Operator("BDC")),
                pikepdf.ContentStreamInstruction([], pikepdf.Operator("q")),
                pikepdf.ContentStreamInstruction([50, 0, 0, 50, 20, 20], pikepdf.Operator("cm")),
                pikepdf.ContentStreamInstruction([pikepdf.Name("/Im0")], pikepdf.Operator("Do")),
                pikepdf.ContentStreamInstruction([], pikepdf.Operator("Q")),
                pikepdf.ContentStreamInstruction([], pikepdf.Operator("EMC")),
            ]
        )
    )

    struct_root = pdf.make_indirect(
        pikepdf.Dictionary(
            {
                "/Type": pikepdf.Name("/StructTreeRoot"),
                "/K": pikepdf.Array([]),
                "/ParentTree": pdf.make_indirect(pikepdf.Dictionary({"/Nums": pikepdf.Array([])})),
            }
        )
    )
    doc_elem = pdf.make_indirect(
        pikepdf.Dictionary(
            {
                "/Type": pikepdf.Name("/StructElem"),
                "/S": pikepdf.Name("/Document"),
                "/P": struct_root,
                "/K": pikepdf.Array([]),
            }
        )
    )
    fig_elem = pdf.make_indirect(
        pikepdf.Dictionary(
            {
                "/Type": pikepdf.Name("/StructElem"),
                "/S": pikepdf.Name("/Figure"),
                "/P": doc_elem,
                "/Alt": pikepdf.String("Detailed source alt text"),
                "/K": pikepdf.Dictionary(
                    {
                        "/Type": pikepdf.Name("/MCR"),
                        "/Pg": page.obj,
                        "/MCID": 0,
                    }
                ),
            }
        )
    )
    doc_elem["/K"].append(fig_elem)
    struct_root["/K"] = pikepdf.Array([doc_elem])
    pdf.Root["/StructTreeRoot"] = struct_root
    pdf.Root["/MarkInfo"] = pikepdf.Dictionary({"/Marked": True})
    pdf.save(path)


def _collect_struct_types(root) -> list[str]:
    types: list[str] = []

    def _walk(node) -> None:
        if isinstance(node, pikepdf.Dictionary):
            struct_type = node.get("/S")
            if struct_type:
                types.append(str(struct_type))
            kids = node.get("/K")
            if isinstance(kids, pikepdf.Array):
                for child in kids:
                    _walk(child)
            elif isinstance(kids, pikepdf.Dictionary):
                _walk(kids)
        elif isinstance(node, pikepdf.Array):
            for child in node:
                _walk(child)

    _walk(root)
    return types


def _first_struct_elem(root, struct_type: str):
    if isinstance(root, pikepdf.Dictionary):
        if root.get("/S") == pikepdf.Name(f"/{struct_type}"):
            return root
        kids = root.get("/K")
        if isinstance(kids, pikepdf.Array):
            for child in kids:
                found = _first_struct_elem(child, struct_type)
                if found is not None:
                    return found
        elif isinstance(kids, pikepdf.Dictionary):
            return _first_struct_elem(kids, struct_type)
    elif isinstance(root, pikepdf.Array):
        for child in root:
            found = _first_struct_elem(child, struct_type)
            if found is not None:
                return found
    return None


@pytest.mark.asyncio
async def test_tag_pdf_tags_ocr_form_xobject_text(tmp_path):
    input_pdf = tmp_path / "ocr_form_text.pdf"
    output_pdf = tmp_path / "tagged.pdf"
    _build_ocr_form_text_pdf(input_pdf)

    await tag_pdf(
        input_path=input_pdf,
        output_path=output_pdf,
        structure_json={
            "elements": [
                {
                    "type": "heading",
                    "level": 1,
                    "text": "Accessible Heading",
                    "page": 0,
                    "bbox": {"l": 18, "b": 154, "r": 150, "t": 176},
                },
                {
                    "type": "paragraph",
                    "text": "Body text",
                    "page": 0,
                    "bbox": {"l": 18, "b": 114, "r": 100, "t": 136},
                },
            ],
            "title": "OCR Form Text",
        },
        alt_texts=[],
        language="en",
        original_filename=input_pdf.name,
    )

    with pikepdf.open(output_pdf) as pdf:
        page = pdf.pages[0]
        form = page["/Resources"]["/XObject"]["/OCR0"]
        struct_types = _collect_struct_types(pdf.Root["/StructTreeRoot"])
        page_stream = bytes(page.Contents.read_bytes())
        form_stream = bytes(form.read_bytes())

        assert "/H1" in struct_types
        assert "/P" in struct_types
        assert form.get("/StructParents") is not None
        assert page.get("/Tabs") == pikepdf.Name("/S")
        assert b"/Artifact" not in page_stream
        assert b"/H1" in form_stream
        assert b"/P" in form_stream


@pytest.mark.asyncio
async def test_tag_pdf_tags_transformed_ocr_form_xobject_text(tmp_path):
    input_pdf = tmp_path / "transformed_ocr_form_text.pdf"
    output_pdf = tmp_path / "tagged.pdf"
    _build_ocr_form_text_pdf(input_pdf, invocation_cm=(1, 0, 0, 1, 30, -20))

    await tag_pdf(
        input_path=input_pdf,
        output_path=output_pdf,
        structure_json={
            "elements": [
                {
                    "type": "heading",
                    "level": 1,
                    "text": "Accessible Heading",
                    "page": 0,
                    "bbox": {"l": 48, "b": 134, "r": 180, "t": 156},
                },
                {
                    "type": "paragraph",
                    "text": "Body text",
                    "page": 0,
                    "bbox": {"l": 48, "b": 94, "r": 130, "t": 116},
                },
            ],
            "title": "Transformed OCR Form Text",
        },
        alt_texts=[],
        language="en",
        original_filename=input_pdf.name,
    )

    with pikepdf.open(output_pdf) as pdf:
        form = pdf.pages[0]["/Resources"]["/XObject"]["/OCR0"]
        struct_types = _collect_struct_types(pdf.Root["/StructTreeRoot"])
        form_stream = bytes(form.read_bytes())

        assert "/H1" in struct_types
        assert "/P" in struct_types
        assert form.get("/StructParents") is not None
        assert b"/H1" in form_stream
        assert b"/P" in form_stream


@pytest.mark.asyncio
async def test_tag_pdf_tags_page_level_ocr_text_object(tmp_path):
    input_pdf = tmp_path / "page_level_ocr_text.pdf"
    output_pdf = tmp_path / "tagged.pdf"
    _build_page_level_ocr_text_pdf(input_pdf)

    await tag_pdf(
        input_path=input_pdf,
        output_path=output_pdf,
        structure_json={
            "elements": [
                {
                    "type": "heading",
                    "level": 1,
                    "text": "Accessible Heading",
                    "page": 0,
                    "bbox": {"l": 18, "b": 154, "r": 150, "t": 176},
                },
                {
                    "type": "paragraph",
                    "text": "First paragraph text",
                    "page": 0,
                    "bbox": {"l": 18, "b": 124, "r": 140, "t": 146},
                },
                {
                    "type": "paragraph",
                    "text": "Second paragraph text",
                    "page": 0,
                    "bbox": {"l": 18, "b": 104, "r": 150, "t": 126},
                },
            ],
            "title": "Page OCR Text",
        },
        alt_texts=[],
        language="en",
        original_filename=input_pdf.name,
    )

    with pikepdf.open(output_pdf) as pdf:
        page = pdf.pages[0]
        struct_types = _collect_struct_types(pdf.Root["/StructTreeRoot"])
        stream = bytes(page.Contents.read_bytes())

        assert "/H1" in struct_types
        assert struct_types.count("/P") == 2
        assert "/Figure" not in struct_types
        assert page.get("/Tabs") == pikepdf.Name("/S")
        assert page.get("/StructParents") is not None
        assert b"/H1" in stream
        assert stream.count(b"/P") >= 2
        assert b"/Artifact" in stream
        assert b"/Im0 Do" in stream


@pytest.mark.asyncio
async def test_tag_pdf_tags_page_level_ocr_table_cells(tmp_path):
    input_pdf = tmp_path / "page_level_ocr_table.pdf"
    output_pdf = tmp_path / "tagged.pdf"
    _build_page_level_ocr_text_pdf(input_pdf)

    result = await tag_pdf(
        input_path=input_pdf,
        output_path=output_pdf,
        structure_json={
            "elements": [
                {
                    "type": "heading",
                    "level": 1,
                    "text": "Accessible Heading",
                    "page": 0,
                    "bbox": {"l": 18, "b": 154, "r": 150, "t": 176},
                },
                {
                    "type": "table",
                    "page": 0,
                    "bbox": {"l": 18, "b": 100, "r": 190, "t": 150},
                    "num_rows": 2,
                    "num_cols": 2,
                    "cells": [
                        {
                            "row": 0,
                            "col": 0,
                            "text": "First paragraph text",
                            "is_header": True,
                            "column_header": True,
                            "row_span": 1,
                            "col_span": 1,
                        },
                        {
                            "row": 0,
                            "col": 1,
                            "text": "Sparse header",
                            "is_header": True,
                            "column_header": True,
                            "row_span": 1,
                            "col_span": 1,
                        },
                        {
                            "row": 1,
                            "col": 0,
                            "text": "Second paragraph text",
                            "is_header": False,
                            "row_span": 1,
                            "col_span": 1,
                        },
                    ],
                },
            ],
            "title": "Page OCR Table",
        },
        alt_texts=[],
        language="en",
        original_filename=input_pdf.name,
    )

    with pikepdf.open(output_pdf) as pdf:
        page = pdf.pages[0]
        struct_root = pdf.Root["/StructTreeRoot"]
        struct_types = _collect_struct_types(struct_root)
        table = _first_struct_elem(struct_root, "Table")
        stream = bytes(page.Contents.read_bytes())

        assert result.tables_tagged == 1
        assert table is not None
        assert "/Table" in struct_types
        assert "/TR" in struct_types
        assert "/TH" in struct_types
        assert "/TD" in struct_types
        assert b"/TH" in stream
        assert b"/TD" in stream
        assert page.get("/Tabs") == pikepdf.Name("/S")


@pytest.mark.asyncio
async def test_tag_pdf_artifacts_unmatched_drawing_in_fragmented_rewrite(tmp_path):
    input_pdf = tmp_path / "page_level_ocr_table_with_decorative_drawing.pdf"
    output_pdf = tmp_path / "tagged.pdf"
    _build_page_level_ocr_text_pdf(input_pdf)
    _add_unmatched_page_drawing(input_pdf)

    await tag_pdf(
        input_path=input_pdf,
        output_path=output_pdf,
        structure_json={
            "elements": [
                {
                    "type": "heading",
                    "level": 1,
                    "text": "Accessible Heading",
                    "page": 0,
                    "bbox": {"l": 18, "b": 154, "r": 150, "t": 176},
                },
                {
                    "type": "table",
                    "page": 0,
                    "bbox": {"l": 18, "b": 100, "r": 190, "t": 150},
                    "num_rows": 2,
                    "num_cols": 2,
                    "cells": [
                        {
                            "row": 0,
                            "col": 0,
                            "text": "First paragraph text",
                            "is_header": True,
                            "column_header": True,
                            "row_span": 1,
                            "col_span": 1,
                        },
                        {
                            "row": 1,
                            "col": 0,
                            "text": "Second paragraph text",
                            "is_header": False,
                            "row_span": 1,
                            "col_span": 1,
                        },
                    ],
                },
            ],
            "title": "Page OCR Table",
        },
        alt_texts=[],
        language="en",
        original_filename=input_pdf.name,
    )

    with pikepdf.open(output_pdf) as pdf:
        assert _unmarked_paint_operators(pdf.pages[0]) == []


@pytest.mark.asyncio
async def test_tag_pdf_artifacts_unmatched_inline_image_in_fragmented_rewrite(tmp_path):
    input_pdf = tmp_path / "page_level_ocr_table_with_inline_image.pdf"
    output_pdf = tmp_path / "tagged.pdf"
    _build_page_level_ocr_text_pdf(input_pdf)
    _add_unmatched_inline_image(input_pdf)

    await tag_pdf(
        input_path=input_pdf,
        output_path=output_pdf,
        structure_json={
            "elements": [
                {
                    "type": "heading",
                    "level": 1,
                    "text": "Accessible Heading",
                    "page": 0,
                    "bbox": {"l": 18, "b": 154, "r": 150, "t": 176},
                },
                {
                    "type": "table",
                    "page": 0,
                    "bbox": {"l": 18, "b": 100, "r": 190, "t": 150},
                    "num_rows": 2,
                    "num_cols": 2,
                    "cells": [
                        {
                            "row": 0,
                            "col": 0,
                            "text": "First paragraph text",
                            "is_header": True,
                            "column_header": True,
                            "row_span": 1,
                            "col_span": 1,
                        },
                        {
                            "row": 1,
                            "col": 0,
                            "text": "Second paragraph text",
                            "is_header": False,
                            "row_span": 1,
                            "col_span": 1,
                        },
                    ],
                },
            ],
            "title": "Page OCR Table",
        },
        alt_texts=[],
        language="en",
        original_filename=input_pdf.name,
    )

    with pikepdf.open(output_pdf) as pdf:
        assert _unmarked_paint_operators(pdf.pages[0]) == []


@pytest.mark.asyncio
async def test_tag_pdf_preserves_pagination_artifact_metadata(tmp_path):
    input_pdf = tmp_path / "header.pdf"
    output_pdf = tmp_path / "tagged.pdf"
    _build_single_text_pdf(input_pdf)

    await tag_pdf(
        input_path=input_pdf,
        output_path=output_pdf,
        structure_json={
            "elements": [
                {
                    "type": "artifact",
                    "artifact_type": "page_header",
                    "text": "Running header",
                    "page": 0,
                    "bbox": {"l": 18, "b": 156, "r": 130, "t": 176},
                },
            ],
            "title": "Header Artifact",
        },
        alt_texts=[],
        language="en",
        original_filename=input_pdf.name,
    )

    with pikepdf.open(output_pdf) as pdf:
        artifact_props = _artifact_property_dicts(pdf.pages[0])
        assert artifact_props
        assert artifact_props[0]["/Type"] == pikepdf.Name("/Pagination")
        assert artifact_props[0]["/Subtype"] == pikepdf.Name("/Header")
        assert artifact_props[0]["/Attached"] == pikepdf.Array([pikepdf.Name("/Top")])
        assert list(artifact_props[0]["/BBox"]) == [18, 156, 130, 176]


@pytest.mark.asyncio
async def test_tag_pdf_uses_caption_and_bibliography_struct_types(tmp_path):
    caption_pdf = tmp_path / "caption.pdf"
    caption_output = tmp_path / "caption_tagged.pdf"
    _build_single_text_pdf(caption_pdf, "Figure 1. Results overview")

    await tag_pdf(
        input_path=caption_pdf,
        output_path=caption_output,
        structure_json={
            "elements": [
                {
                    "type": "caption",
                    "text": "Figure 1. Results overview",
                    "page": 0,
                    "bbox": {"l": 18, "b": 156, "r": 170, "t": 176},
                },
            ],
            "title": "Caption",
        },
        alt_texts=[],
        language="en",
        original_filename=caption_pdf.name,
    )

    reference_pdf = tmp_path / "reference.pdf"
    reference_output = tmp_path / "reference_tagged.pdf"
    _build_single_text_pdf(reference_pdf, "Smith, J. 2024. Accessible documents.")

    await tag_pdf(
        input_path=reference_pdf,
        output_path=reference_output,
        structure_json={
            "elements": [
                {
                    "type": "bib_entry",
                    "text": "Smith, J. 2024. Accessible documents.",
                    "page": 0,
                    "bbox": {"l": 18, "b": 156, "r": 190, "t": 176},
                },
            ],
            "title": "Reference",
        },
        alt_texts=[],
        language="en",
        original_filename=reference_pdf.name,
    )

    with pikepdf.open(caption_output) as pdf:
        assert _first_struct_elem(pdf.Root["/StructTreeRoot"], "Caption") is not None
    with pikepdf.open(reference_output) as pdf:
        assert _first_struct_elem(pdf.Root["/StructTreeRoot"], "BibEntry") is not None


@pytest.mark.asyncio
async def test_tag_pdf_sets_list_numbering_attribute(tmp_path):
    input_pdf = tmp_path / "list.pdf"
    output_pdf = tmp_path / "tagged.pdf"
    _build_single_text_pdf(input_pdf, "1. First item")

    await tag_pdf(
        input_path=input_pdf,
        output_path=output_pdf,
        structure_json={
            "elements": [
                {
                    "type": "list_item",
                    "text": "1. First item",
                    "page": 0,
                    "bbox": {"l": 18, "b": 156, "r": 120, "t": 176},
                    "marker": "1.",
                    "enumerated": True,
                    "list_group_ref": "list-1",
                },
            ],
            "title": "List",
        },
        alt_texts=[],
        language="en",
        original_filename=input_pdf.name,
    )

    with pikepdf.open(output_pdf) as pdf:
        list_elem = _first_struct_elem(pdf.Root["/StructTreeRoot"], "L")
        assert list_elem is not None
        attrs = list_elem["/A"]
        assert attrs["/O"] == pikepdf.Name("/List")
        assert attrs["/ListNumbering"] == pikepdf.Name("/Decimal")


@pytest.mark.asyncio
async def test_tag_pdf_clamps_heading_levels_to_h6(tmp_path):
    input_pdf = tmp_path / "heading.pdf"
    output_pdf = tmp_path / "tagged.pdf"
    _build_single_text_pdf(input_pdf, "Deep heading")

    await tag_pdf(
        input_path=input_pdf,
        output_path=output_pdf,
        structure_json={
            "elements": [
                {
                    "type": "heading",
                    "text": "Deep heading",
                    "page": 0,
                    "bbox": {"l": 18, "b": 156, "r": 120, "t": 176},
                    "level": 9,
                },
            ],
            "title": "Heading",
        },
        alt_texts=[],
        language="en",
        original_filename=input_pdf.name,
    )

    with pikepdf.open(output_pdf) as pdf:
        root = pdf.Root["/StructTreeRoot"]
        assert _first_struct_elem(root, "H1") is not None
        assert _first_struct_elem(root, "H9") is None


@pytest.mark.asyncio
async def test_tag_pdf_tags_clipped_scan_figure_when_alt_is_available(tmp_path):
    input_pdf = tmp_path / "page_level_ocr_text.pdf"
    output_pdf = tmp_path / "tagged.pdf"
    _build_page_level_ocr_text_pdf(input_pdf)

    await tag_pdf(
        input_path=input_pdf,
        output_path=output_pdf,
        structure_json={
            "elements": [
                {
                    "type": "heading",
                    "level": 1,
                    "text": "Accessible Heading",
                    "page": 0,
                    "bbox": {"l": 18, "b": 154, "r": 150, "t": 176},
                },
                {
                    "type": "paragraph",
                    "text": "First paragraph text",
                    "page": 0,
                    "bbox": {"l": 18, "b": 124, "r": 140, "t": 146},
                },
                {
                    "type": "paragraph",
                    "text": "Second paragraph text",
                    "page": 0,
                    "bbox": {"l": 18, "b": 104, "r": 150, "t": 126},
                },
                {
                    "type": "figure",
                    "figure_index": 0,
                    "page": 0,
                    "bbox": {"l": 80, "b": 40, "r": 150, "t": 90},
                },
            ],
            "title": "Page OCR Text",
        },
        alt_texts=[
            {
                "figure_index": 0,
                "text": "Gray scan figure region.",
                "status": "approved",
            }
        ],
        language="en",
        original_filename=input_pdf.name,
    )

    with pikepdf.open(output_pdf) as pdf:
        page = pdf.pages[0]
        struct_types = _collect_struct_types(pdf.Root["/StructTreeRoot"])
        figure = _first_struct_elem(pdf.Root["/StructTreeRoot"], "Figure")
        stream = bytes(page.Contents.read_bytes())

        assert "/Figure" in struct_types
        assert figure is not None
        assert str(figure.get("/Alt")) == "Gray scan figure region."
        assert b"/Figure" in stream
        assert b"/Im0 Do" in stream


@pytest.mark.asyncio
async def test_tag_pdf_does_not_create_clipped_scan_figure_without_alt_text(tmp_path):
    input_pdf = tmp_path / "page_level_ocr_text.pdf"
    output_pdf = tmp_path / "tagged.pdf"
    _build_page_level_ocr_text_pdf(input_pdf)

    await tag_pdf(
        input_path=input_pdf,
        output_path=output_pdf,
        structure_json={
            "elements": [
                {
                    "type": "heading",
                    "level": 1,
                    "text": "Accessible Heading",
                    "page": 0,
                    "bbox": {"l": 18, "b": 154, "r": 150, "t": 176},
                },
                {
                    "type": "paragraph",
                    "text": "First paragraph text",
                    "page": 0,
                    "bbox": {"l": 18, "b": 124, "r": 140, "t": 146},
                },
                {
                    "type": "paragraph",
                    "text": "Second paragraph text",
                    "page": 0,
                    "bbox": {"l": 18, "b": 104, "r": 150, "t": 126},
                },
                {
                    "type": "figure",
                    "figure_index": 0,
                    "page": 0,
                    "bbox": {"l": 80, "b": 40, "r": 150, "t": 90},
                },
            ],
            "title": "Page OCR Text",
        },
        alt_texts=[],
        language="en",
        original_filename=input_pdf.name,
    )

    with pikepdf.open(output_pdf) as pdf:
        struct_types = _collect_struct_types(pdf.Root["/StructTreeRoot"])
        assert "/Figure" not in struct_types


@pytest.mark.asyncio
async def test_tag_pdf_preserves_source_alt_when_generated_alt_is_generic(tmp_path):
    input_pdf = tmp_path / "source_alt_figure.pdf"
    output_pdf = tmp_path / "tagged.pdf"
    _build_source_alt_figure_pdf(input_pdf)

    await tag_pdf(
        input_path=input_pdf,
        output_path=output_pdf,
        structure_json={
            "elements": [
                {
                    "type": "figure",
                    "figure_index": 0,
                    "page": 0,
                    "bbox": {"l": 20, "b": 20, "r": 70, "t": 70},
                }
            ],
            "title": "Source Alt Figure",
        },
        alt_texts=[{"figure_index": 0, "text": "Element 2", "status": "approved"}],
        language="en",
        original_filename=input_pdf.name,
    )

    with pikepdf.open(output_pdf) as pdf:
        figure_elem = _first_struct_elem(pdf.Root["/StructTreeRoot"], "Figure")
        assert figure_elem is not None
        assert str(figure_elem.get("/Alt")) == "Detailed source alt text"


def _build_blank_image_only_pdf(path: Path) -> None:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(200, 200))

    empty_form = pdf.make_stream(b"")
    empty_form["/Type"] = pikepdf.Name("/XObject")
    empty_form["/Subtype"] = pikepdf.Name("/Form")
    empty_form["/FormType"] = 1
    empty_form["/BBox"] = pikepdf.Array([0, 0, 200, 200])
    empty_form["/Resources"] = pikepdf.Dictionary()

    white_image = pdf.make_stream(bytes([255]))
    white_image["/Type"] = pikepdf.Name("/XObject")
    white_image["/Subtype"] = pikepdf.Name("/Image")
    white_image["/Width"] = 1
    white_image["/Height"] = 1
    white_image["/ColorSpace"] = pikepdf.Name("/DeviceGray")
    white_image["/BitsPerComponent"] = 8

    page["/Resources"] = pikepdf.Dictionary({
        "/XObject": pikepdf.Dictionary({
            "/OCR0": empty_form,
            "/Im0": white_image,
        }),
    })
    page["/Contents"] = pdf.make_stream(
        b"q 1 0 0 1 0 0 cm\n/OCR0 Do\nQ\nq\n200 0 0 200 0 0 cm\n/Im0 Do\nQ\n"
    )
    pdf.save(path)


def _build_ocr_noise_only_pdf(path: Path, *, ocr_name: str = "/OCR-noise") -> None:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(200, 200))

    empty_form = pdf.make_stream(b"")
    empty_form["/Type"] = pikepdf.Name("/XObject")
    empty_form["/Subtype"] = pikepdf.Name("/Form")
    empty_form["/FormType"] = 1
    empty_form["/BBox"] = pikepdf.Array([0, 0, 200, 200])
    empty_form["/Resources"] = pikepdf.Dictionary()

    white_image = pdf.make_stream(bytes([255]))
    white_image["/Type"] = pikepdf.Name("/XObject")
    white_image["/Subtype"] = pikepdf.Name("/Image")
    white_image["/Width"] = 1
    white_image["/Height"] = 1
    white_image["/ColorSpace"] = pikepdf.Name("/DeviceGray")
    white_image["/BitsPerComponent"] = 8

    page["/Resources"] = pikepdf.Dictionary({
        "/XObject": pikepdf.Dictionary({
            ocr_name: empty_form,
            "/Im0": white_image,
        }),
    })
    page["/Contents"] = pdf.make_stream(
        f"q 1 0 0 1 0 0 cm\n{ocr_name} Do\nQ\n".encode()
        +
        b"q 200 0 0 200 0 0 cm\n/Im0 Do\nQ\n"
        b"q\n0 0 200 200 re\n0 0 200 200 re\nW*\nn\n"
        b"0.239 w\nq\n1 0 0 1 10 10 cm\n0 0 m\n0 25 l\nS\nQ\nQ\n"
    )
    pdf.save(path)


@pytest.mark.asyncio
async def test_tag_pdf_artifacts_visually_blank_image_only_pages(monkeypatch, tmp_path):
    input_pdf = tmp_path / "blank_image_only.pdf"
    output_pdf = tmp_path / "tagged.pdf"
    _build_blank_image_only_pdf(input_pdf)

    monkeypatch.setattr(
        "app.pipeline.tagger._render_page_ink_ratio",
        lambda *_args, **_kwargs: 0.0,
    )

    await tag_pdf(
        input_path=input_pdf,
        output_path=output_pdf,
        structure_json={"elements": [], "title": "Blank OCR Page"},
        alt_texts=[],
        language="en",
        original_filename=input_pdf.name,
    )

    with pikepdf.open(output_pdf) as pdf:
        stream = bytes(pdf.pages[0].Contents.read_bytes())
        assert b"/Artifact" in stream
        assert b"/OCR0 Do" in stream
        assert b"/Im0 Do" in stream


@pytest.mark.asyncio
async def test_tag_pdf_artifacts_ocr_noise_only_pages(monkeypatch, tmp_path):
    input_pdf = tmp_path / "ocr_noise_only.pdf"
    output_pdf = tmp_path / "tagged.pdf"
    _build_ocr_noise_only_pdf(input_pdf, ocr_name="/OCR0")

    monkeypatch.setattr(
        "app.pipeline.tagger._render_page_ink_ratio",
        lambda *_args, **_kwargs: 0.0,
    )

    await tag_pdf(
        input_path=input_pdf,
        output_path=output_pdf,
        structure_json={"elements": [], "title": "OCR Noise"},
        alt_texts=[],
        language="en",
        original_filename=input_pdf.name,
    )

    with pikepdf.open(output_pdf) as pdf:
        stream = bytes(pdf.pages[0].Contents.read_bytes())
        assert b"/Artifact" in stream
        assert b"/Im0 Do" in stream


@pytest.mark.asyncio
async def test_tag_pdf_does_not_artifact_nonblank_ocr_noise_only_pages(monkeypatch, tmp_path):
    input_pdf = tmp_path / "ocr_noise_only_nonblank.pdf"
    output_pdf = tmp_path / "tagged.pdf"
    _build_ocr_noise_only_pdf(input_pdf)

    monkeypatch.setattr(
        "app.pipeline.tagger._render_page_ink_ratio",
        lambda *_args, **_kwargs: 0.02,
    )

    await tag_pdf(
        input_path=input_pdf,
        output_path=output_pdf,
        structure_json={"elements": [], "title": "OCR Noise"},
        alt_texts=[],
        language="en",
        original_filename=input_pdf.name,
    )

    with pikepdf.open(output_pdf) as pdf:
        stream = bytes(pdf.pages[0].Contents.read_bytes())
        assert b"/Artifact" not in stream


def test_resolved_heading_text_is_actualtext_on_a_span_in_the_heading():
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(200, 200))
    builder = StructTreeBuilder(pdf)
    builder.setup()

    tag, _mcid, bdc_text = _allocate_fragment_mcid(
        builder,
        {"type": "heading", "level": 2, "text": "A B S T R A C T", "actual_text": "ABSTRACT"},
        0,
        page.obj,
        {},
        set(),
    )
    builder.finalize()

    (heading,) = builder.doc_elem["/K"][0]["/K"]
    assert tag == "H2"
    assert bdc_text is None
    # On a Span holding the heading's content, not on the heading.
    assert "/ActualText" not in heading
    (span,) = heading.K
    assert span.S == "/Span" and str(span.ActualText) == "ABSTRACT"
    assert span.K[0].MCID == _mcid

@pytest.mark.asyncio
async def test_a_drawn_path_is_marked_whole_construction_and_paint(tmp_path):
    """Marked content may not open between a path's construction and its
    painting operator (ISO 32000-1, 14.6), so a rule drawn beside text is
    one artifact from its first operator to its paint."""
    input_pdf = tmp_path / "rule.pdf"
    output_pdf = tmp_path / "tagged.pdf"
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(612, 792))
    page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=helvetica(pdf)))
    page.Contents = pdf.make_stream(
        b"BT /F1 12 Tf 72 720 Td (Body text) Tj ET\n72 700 200 1 re f\n0 0 m 10 10 l S\n"
    )
    pdf.save(input_pdf)

    await tag_pdf(
        input_path=input_pdf,
        output_path=output_pdf,
        structure_json={
            "elements": [
                {"type": "paragraph", "text": "Body text", "page": 0,
                 "bbox": {"l": 70, "b": 715, "r": 140, "t": 732}},
            ],
        },
        alt_texts=[],
        language="en",
    )

    with pikepdf.open(output_pdf) as tagged:
        depth, outside = 0, []
        for instr in pikepdf.parse_content_stream(tagged.pages[0]):
            op = str(instr.operator)
            if op in {"BDC", "BMC"}:
                depth += 1
            elif op == "EMC":
                depth -= 1
            elif op in {"re", "m", "l", "f", "S"} and depth == 0:
                outside.append(op)
        assert outside == []
        assert _unmarked_paint_operators(tagged.pages[0]) == []


@pytest.mark.asyncio
async def test_structure_follows_docling_reading_order_not_drawing_order(tmp_path):
    """The page draws the second column first; the structure tree, and so a
    screen reader, follows Docling's reading order."""
    input_pdf = tmp_path / "columns.pdf"
    output_pdf = tmp_path / "tagged.pdf"
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(612, 792))
    page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=helvetica(pdf)))
    page.Contents = pdf.make_stream(
        b"BT /F1 12 Tf 320 720 Td (Second column) Tj ET\n"
        b"BT /F1 12 Tf 72 720 Td (First column) Tj ET\n"
    )
    pdf.save(input_pdf)

    await tag_pdf(
        input_path=input_pdf,
        output_path=output_pdf,
        structure_json={
            "elements": [
                {"type": "paragraph", "text": "First column", "page": 0,
                 "bbox": {"l": 70, "b": 715, "r": 160, "t": 732}},
                {"type": "paragraph", "text": "Second column", "page": 0,
                 "bbox": {"l": 318, "b": 715, "r": 420, "t": 732}},
            ],
        },
        alt_texts=[],
        language="en",
    )

    assert screen_reader_text(output_pdf).split("\n") == ["First column", "Second column"]


@pytest.mark.asyncio
async def test_a_paragraph_continued_on_the_next_page_is_one_structure_element(tmp_path):
    input_pdf = tmp_path / "two_pages.pdf"
    output_pdf = tmp_path / "tagged.pdf"
    pdf = pikepdf.new()
    for words in (b"A paragraph that runs", b"onto the next page"):
        page = pdf.add_blank_page(page_size=(612, 792))
        page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=helvetica(pdf)))
        page.Contents = pdf.make_stream(b"BT /F1 12 Tf 72 720 Td (" + words + b") Tj ET\n")
    pdf.save(input_pdf)
    paragraph = {"type": "paragraph", "text": "A paragraph that runs onto the next page",
                 "page": 0, "bbox": {"l": 70, "b": 715, "r": 220, "t": 732},
                 "continued_ref": "#/texts/0"}
    continuation = {**paragraph, "page": 1, "continuation": True}

    await tag_pdf(
        input_path=input_pdf,
        output_path=output_pdf,
        structure_json={"elements": [paragraph, continuation]},
        alt_texts=[],
        language="en",
    )

    with pikepdf.open(output_pdf) as tagged:
        root_kids = tagged.Root.StructTreeRoot.K
        document = root_kids[0] if isinstance(root_kids, pikepdf.Array) else root_kids
        kids = document.K
        paragraphs = [kid for kid in (kids if isinstance(kids, pikepdf.Array) else [kids])
                      if kid.get("/S") == pikepdf.Name("/P")]
        assert len(paragraphs) == 1
        assert len(paragraphs[0].K) == 2
    assert " ".join(screen_reader_text(output_pdf).split()) == (
        "A paragraph that runs onto the next page"
    )
