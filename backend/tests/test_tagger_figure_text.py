"""A decorative image decision must not hide the PDF's live text."""

import random

import pikepdf
import pytest

from app.pipeline.page_glyphs import PdfGlyphReader, union_bbox
from app.pipeline.tagger import tag_pdf
from app.services.structure_text import screen_reader_text
from tests.pdf_fixtures import helvetica, rendered


def _structs(node):
    yield node
    kids = node.get("/K", [])
    for kid in list(kids) if isinstance(kids, pikepdf.Array) else [kids]:
        if isinstance(kid, pikepdf.Dictionary) and "/S" in kid:
            yield from _structs(kid)


def _marked(path):
    with PdfGlyphReader(path) as reader:
        return {
            key: "".join(g if isinstance(g, str) else g.text for g in glyphs)
            for key, glyphs in reader.page(0).marked.items()
        }


def _fixture(source, *, image=False, form=False):
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(400, 300))
    font = helvetica(pdf)
    page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))
    text = b"BT /F1 10 Tf 30 200 Td (Support students with a donation) Tj ET"
    if form:
        overlay = pdf.make_stream(text)
        overlay.Type = pikepdf.Name.XObject
        overlay.Subtype = pikepdf.Name.Form
        overlay.BBox = [0, 0, 400, 300]
        overlay.Resources = pikepdf.Dictionary(Font=page.Resources.Font)
        page.Resources.XObject = pikepdf.Dictionary(Overlay=overlay)
        text = b"/Overlay Do"
    if image:
        background = pdf.make_stream(bytes([210]))
        background.Type = pikepdf.Name.XObject
        background.Subtype = pikepdf.Name.Image
        background.Width = background.Height = 1
        background.ColorSpace = pikepdf.Name.DeviceGray
        background.BitsPerComponent = 8
        if "/XObject" not in page.Resources:
            page.Resources.XObject = pikepdf.Dictionary()
        page.Resources.XObject["/Banner"] = background
        text = b"q 350 0 0 120 20 140 cm /Banner Do Q\n" + text
    page.Contents = pdf.make_stream(
        b"BT /F1 10 Tf 30 270 Td (Before) Tj ET\n" + text + b"\nBT /F1 10 Tf 30 60 Td (After) Tj ET"
    )
    pdf.save(source)
    with PdfGlyphReader(source) as reader:
        ops = reader.page(0).ops
        quote = ops[("Overlay",) if form else ()][0 if form else 1]
        box = quote.bbox
        link_box = union_bbox(g.bbox for g in quote.glyphs if g.text.strip())
    page.Annots = pikepdf.Array(
        [
            pdf.make_indirect(
                pikepdf.Dictionary(
                    Type=pikepdf.Name.Annot,
                    Subtype=pikepdf.Name.Link,
                    Rect=[link_box["l"], link_box["b"], link_box["r"], link_box["t"]],
                    A=pikepdf.Dictionary(
                        S=pikepdf.Name.URI, URI=pikepdf.String("https://example.org/give")
                    ),
                )
            )
        ]
    )
    pdf.save(source)
    pdf.close()
    return [
        {"type": "paragraph", "bbox": {"l": 25, "b": 265, "r": 100, "t": 285}},
        {
            "type": "figure",
            "figure_index": 0,
            "bbox": {"l": 20, "b": 140, "r": 370, "t": 260} if image else box,
        },
        {"type": "paragraph", "bbox": {"l": 25, "b": 55, "r": 100, "t": 75}},
    ]


@pytest.mark.parametrize("status", ["rejected", "pending_review"])
async def test_text_box_mistaken_for_figure_is_paragraph_from_glyph_evidence(tmp_path, status):
    source, output = tmp_path / "source.pdf", tmp_path / "output.pdf"
    elements = _fixture(source)
    await tag_pdf(
        source,
        output,
        {"elements": [dict(e, page=0) for e in elements]},
        [{"figure_index": 0, "status": status, "text": ""}],
    )
    assert " ".join(screen_reader_text(output).split()) == (
        "Before Support students with a donation After"
    )
    marks = _marked(output)
    # Existing mappings stay fixed; recovered text gets appended MCIDs.
    assert marks[(), 0] == "Before"
    assert marks[(), 1] == "After"
    assert "Support students with a donation" in "".join(marks[k] for k in marks if k[1] >= 2)
    with pikepdf.open(output) as pdf:
        structs = list(_structs(pdf.Root.StructTreeRoot))
        assert not any(s.get("/S") == pikepdf.Name.Figure for s in structs)
        link = next(s for s in structs if s.get("/S") == pikepdf.Name.Link)
        assert link.P.S == pikepdf.Name.P
        assert any(k.get("/Type") == pikepdf.Name.OBJR for k in link.K)
        assert any(k.get("/Type") == pikepdf.Name.MCR for k in link.K)
    assert rendered(source) == rendered(output)


@pytest.mark.parametrize("form", [False, True])
async def test_live_text_over_decorative_banner_keeps_content_and_mcid_owners(tmp_path, form):
    source, output = tmp_path / "source.pdf", tmp_path / "output.pdf"
    elements = _fixture(source, image=True, form=form)
    await tag_pdf(
        source,
        output,
        {"elements": [dict(e, page=0) for e in elements]},
        [{"figure_index": 0, "status": "rejected", "text": ""}],
    )
    assert " ".join(screen_reader_text(output).split()) == (
        "Before Support students with a donation After"
    )
    marks = _marked(output)
    assert marks[(), 0] == "Before"
    assert marks[(), 1] == "After"
    if form:
        assert marks[("Overlay",), 0] == "Support students with a donation"
    with pikepdf.open(output) as pdf:
        stack = []
        for instruction in pikepdf.parse_content_stream(pdf.pages[0]):
            op = str(instruction.operator)
            if op in {"BMC", "BDC"}:
                stack.append(str(instruction.operands[0]))
            elif op == "EMC":
                stack.pop()
            elif op == "Do" and str(instruction.operands[0]) == "/Banner":
                assert stack == ["/Artifact"]
        assert not any(
            s.get("/S") == pikepdf.Name.Figure for s in _structs(pdf.Root.StructTreeRoot)
        )
    assert rendered(source) == rendered(output)


def _ground_pixels(ground):
    """A ground image's size and RGB samples."""
    if ground == "panel":
        return 1, 1, bytes((51, 102, 204))
    if ground == "plain":
        return 1, 1, bytes((255, 255, 255))
    if ground == "photo":
        noise = random.Random(7)
        return 48, 16, bytes(noise.randrange(256) for _ in range(48 * 16 * 3))
    if ground == "blob":
        # A soft round shape, like a shaded pie or a blurred photo: much ink,
        # little edge detail.
        width, height = 192, 64

        def shade(x, y):
            fade = min(1.0, ((x - 96) ** 2 / 4 + (y - 32) ** 2) / 1024)
            return (int(200 + 55 * fade), int(90 + 165 * fade), int(30 + 225 * fade))

        return (
            width,
            height,
            bytes(value for y in range(height) for x in range(width) for value in shade(x, y)),
        )
    if ground == "diagram":
        # A few thin lines on white: little ink, much edge detail.
        width, height = 140, 48
        return (
            width,
            height,
            bytes(
                value
                for y in range(height)
                for x in range(width)
                for value in ((0, 0, 0) if x % 35 == 0 or y % 24 == 0 else (255, 255, 255))
            ),
        )
    if ground == "icon":
        # A small logo at the left of a white strip, as beside a social handle.
        width, height = 140, 48

        def mark(x, y):
            if not (2 <= x < 12 and 2 <= y < 12):
                return (255, 255, 255)
            stem = 5 <= x < 7 or (y == 5 and 3 <= x < 9)
            return (255, 255, 255) if stem else (59, 89, 152)

        return (
            width,
            height,
            bytes(value for y in range(height) for x in range(width) for value in mark(x, y)),
        )
    # A bar chart: seven bars of different heights and colours on white.
    width, height = 36, 12
    rows = []
    for y in range(height):
        for x in range(width):
            bar, offset = divmod(x, 5)
            tall = (3, 7, 5, 10, 6, 8, 2)[bar] if bar < 7 else 0
            filled = offset < 4 and height - y <= tall
            rows.append((40 * bar, 120, 220 - 30 * bar) if filled else (255, 255, 255))
    return width, height, bytes(value for pixel in rows for value in pixel)


def _figure_on_ground(source, ground, text, *, lines=1, form=False, rotate=0):
    """A described picture at (20, 140)-(370, 260) holding ``lines`` lines of
    live text, which cover less than half of it, over ``ground``."""
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(400, 300))
    font = helvetica(pdf)
    page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))
    width, height, samples = _ground_pixels(ground)
    picture = pdf.make_stream(samples)
    picture.Type = pikepdf.Name.XObject
    picture.Subtype = pikepdf.Name.Image
    picture.Width, picture.Height = width, height
    picture.ColorSpace = pikepdf.Name.DeviceRGB
    picture.BitsPerComponent = 8
    page.Resources.XObject = pikepdf.Dictionary(Picture=picture)
    colour = b"1 1 1 rg" if ground in {"panel", "photo"} else b"0 0 0 rg"
    line = (
        b"BT /F1 10 Tf "
        + colour
        + b" 30 245 Td 0 -16 TD"
        + b" T*".join(b" (" + text.encode() + b") Tj" for _ in range(lines))
        + b" ET"
    )
    if form:
        overlay = pdf.make_stream(line)
        overlay.Type = pikepdf.Name.XObject
        overlay.Subtype = pikepdf.Name.Form
        overlay.BBox = [0, 0, 400, 300]
        overlay.Resources = pikepdf.Dictionary(Font=page.Resources.Font)
        page.Resources.XObject["/Overlay"] = overlay
        line = b"/Overlay Do"
    page.Contents = pdf.make_stream(
        b"BT /F1 10 Tf 30 270 Td (Before) Tj ET\n"
        + b"q 350 0 0 120 20 140 cm /Picture Do Q\n"
        + line
        + b"\nBT /F1 10 Tf 30 60 Td (After) Tj ET"
    )
    if rotate:
        page.Rotate = rotate
    pdf.save(source)
    pdf.close()
    return [
        {"type": "paragraph", "page": 0, "bbox": {"l": 25, "b": 265, "r": 100, "t": 285}},
        {
            "type": "figure",
            "page": 0,
            "figure_index": 0,
            "bbox": {"l": 20, "b": 140, "r": 370, "t": 260},
        },
        {"type": "paragraph", "page": 0, "bbox": {"l": 25, "b": 55, "r": 100, "t": 75}},
    ]


async def _tag_described(tmp_path, elements):
    import pypdfium2

    from app.pipeline.page_frame import PageFrame

    source, output = tmp_path / "source.pdf", tmp_path / "output.pdf"
    document = pypdfium2.PdfDocument(source)
    frame = PageFrame.of(document[0])
    document.close()
    # Boxes are given in user space; the structure is in Docling's frame.
    elements = [dict(e, bbox=frame.to_docling(e["bbox"])) for e in elements]
    await tag_pdf(
        source,
        output,
        {"elements": elements},
        [{"figure_index": 0, "status": "approved", "text": "A described figure."}],
    )
    with pikepdf.open(output) as pdf:
        figures = [
            str(s.get("/Alt"))
            for s in _structs(pdf.Root.StructTreeRoot)
            if s.get("/S") == pikepdf.Name.Figure
        ]
    return " ".join(screen_reader_text(output).split()), figures


@pytest.mark.parametrize("form", [False, True])
@pytest.mark.parametrize("rotate", [0, 90])
async def test_described_figure_that_is_text_on_a_panel_is_read_as_text(tmp_path, form, rotate):
    elements = _figure_on_ground(
        tmp_path / "source.pdf",
        "panel",
        "Support students with a donation",
        lines=2,
        form=form,
        rotate=rotate,
    )
    text, figures = await _tag_described(tmp_path, elements)
    assert figures == []
    assert text == "Before " + "Support students with a donation " * 2 + "After"
    assert rendered(tmp_path / "source.pdf") == rendered(tmp_path / "output.pdf")


@pytest.mark.parametrize(
    "ground,text,lines",
    [
        ("chart", "Enrollment by year", 1),
        ("photo", "Students at the fair", 1),
        # Hiding the labels removes most of the ink but leaves the lines.
        ("diagram", "Forces on the incline and the angle", 6),
        # Hiding the labels removes most of the edges but leaves the shape.
        ("blob", "Share of students by campus", 6),
        # Glyphs that plot a chart are not words, even on a plain ground.
        ("plain", "X  X  X  3/20  3/21  3/24", 1),
        # A logo names what the handle beside it belongs to.
        ("icon", "@HunterSchoolofEd", 4),
    ],
)
async def test_a_picture_with_some_text_stays_a_described_figure(tmp_path, ground, text, lines):
    elements = _figure_on_ground(tmp_path / "source.pdf", ground, text, lines=lines)
    _text, figures = await _tag_described(tmp_path, elements)
    assert figures == ["A described figure."]


def _face(pdf, name, slant):
    """A font that is not one of the standard 14, so its descriptor counts."""
    descriptor = pikepdf.Dictionary(
        Type=pikepdf.Name.FontDescriptor, FontName=pikepdf.Name("/" + name), Flags=32,
        ItalicAngle=slant, FontBBox=[0, -200, 1000, 900], Ascent=900, Descent=-200,
        CapHeight=700, StemV=80,
    )
    return pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1, BaseFont=pikepdf.Name("/" + name),
            Encoding=pikepdf.Name.WinAnsiEncoding, FirstChar=32, LastChar=126,
            Widths=[556] * 95, FontDescriptor=pdf.make_indirect(descriptor),
        )
    )


def _page_with_text_box(source, box_text, box_size, *, title=True, face=None):
    """A page with an optional 24-point title, body text in 10 points, and a
    line of `box_text` in `box_size` points that layout took for a picture:
    drawn invisible as OCR text is, or in a slanted or a named script face,
    as `face` says."""
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(400, 300))
    fonts = {
        "/F1": helvetica(pdf),
        "/F2": _face(pdf, "Signature", -41) if face == "slanted"
        else _face(pdf, "SignatureScript", 0) if face == "named"
        else helvetica(pdf),
    }
    page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(fonts))
    lines = [
        (30, 130, 10, "Body text that runs on for a good many words"),
        (30, 110, 10, "and then some more words of body text"),
    ]
    if title:
        lines.insert(0, (30, 250, 24, "Main title"))
    lines.append((30, 190, box_size, box_text))
    page.Contents = pdf.make_stream(
        b"\n".join(
            (
                f"BT /F2 {size} Tf {'3 Tr ' if face == 'invisible' else ''}{x} {y} Td "
                if text == box_text and y == 190
                else f"BT /F1 {size} Tf {x} {y} Td "
            ).encode()
            + pikepdf.unparse_content_stream(
                [pikepdf.ContentStreamInstruction([pikepdf.String(text)], pikepdf.Operator("Tj"))]
            )
            + b" ET"
            for x, y, size, text in lines
        )
    )
    pdf.save(source)
    pdf.close()
    with PdfGlyphReader(source) as reader:
        boxes = [op.bbox for op in reader.page(0).ops[()]]
    elements = [
        {"type": "paragraph", "bbox": boxes[-3]},
        {"type": "paragraph", "bbox": boxes[-2]},
        {"type": "figure", "figure_index": 0, "bbox": boxes[-1]},
    ]
    if title:
        elements.insert(0, {"type": "heading", "level": 1, "bbox": boxes[0]})
    return elements


@pytest.mark.parametrize(
    ("box_text", "box_size", "title", "heard"),
    [
        # Larger than the body, smaller than the title: one level below it.
        ("Scan to join us", 16, True, "## Scan to join us"),
        # Set like the title: its level.
        ("Second title", 24, True, "# Second title"),
        # No headings to place it under: the top level.
        ("Scan to join us", 16, False, "# Scan to join us"),
        # Body size, or a sentence: a paragraph.
        ("Scan to join us", 10, True, "Scan to join us"),
        ("Scan the code to join us.", 16, True, "Scan the code to join us."),
    ],
)
async def test_text_box_set_as_a_heading_is_tagged_as_one(
    tmp_path, box_text, box_size, title, heard
):
    source, output = tmp_path / "source.pdf", tmp_path / "output.pdf"
    elements = _page_with_text_box(source, box_text, box_size, title=title)
    await tag_pdf(
        source,
        output,
        {"elements": [dict(e, page=0) for e in elements]},
        [{"figure_index": 0, "status": "rejected", "text": ""}],
    )
    lines = [line.strip() for line in screen_reader_text(output, markdown=True).split("\n")]
    assert heard in lines
    with pikepdf.open(output) as pdf:
        roles = [str(s.get("/S")) for s in _structs(pdf.Root.StructTreeRoot)]
    assert "/Figure" not in roles
    assert rendered(source) == rendered(output)


@pytest.mark.parametrize("face", ["invisible", "slanted", "named"])
async def test_ocr_text_and_script_faces_in_a_text_box_stay_paragraphs(tmp_path, face):
    # An OCR layer over a logo, or a signature, set large.
    source, output = tmp_path / "source.pdf", tmp_path / "output.pdf"
    elements = _page_with_text_box(source, "Scan to join us", 16, face=face)
    await tag_pdf(
        source,
        output,
        {"elements": [dict(e, page=0) for e in elements]},
        [{"figure_index": 0, "status": "rejected", "text": ""}],
    )
    lines = [line.strip() for line in screen_reader_text(output, markdown=True).split("\n")]
    assert "Scan to join us" in lines
    assert "# Main title" in lines
    assert rendered(source) == rendered(output)



async def test_recovered_heading_goes_below_the_nearest_larger_heading_before_it(tmp_path):
    # A 24-point title, a 20-point section heading, a 16-point text box, and
    # after it a 16-point heading at the top level: the box belongs to the
    # section before it, not with the later heading of its size.
    source, output = tmp_path / "source.pdf", tmp_path / "output.pdf"
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(400, 300))
    page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=helvetica(pdf)))
    lines = [
        (270, 24, "Main title"), (240, 20, "Part one"), (210, 16, "Scan to join us"),
        (180, 16, "Appendix"),
        (130, 10, "Body text that runs on for a good many words"),
        (110, 10, "and then some more words of body text"),
    ]
    page.Contents = pdf.make_stream(
        b"\n".join(
            f"BT /F1 {size} Tf 30 {y} Td ".encode()
            + pikepdf.unparse_content_stream(
                [pikepdf.ContentStreamInstruction([pikepdf.String(text)], pikepdf.Operator("Tj"))]
            )
            + b" ET"
            for y, size, text in lines
        )
    )
    pdf.save(source)
    pdf.close()
    with PdfGlyphReader(source) as reader:
        title, part, box, appendix, body, more = (op.bbox for op in reader.page(0).ops[()])
    elements = [
        {"type": "heading", "level": 1, "bbox": title},
        {"type": "heading", "level": 2, "bbox": part},
        {"type": "figure", "figure_index": 0, "bbox": box},
        {"type": "heading", "level": 1, "bbox": appendix},
        {"type": "paragraph", "bbox": body},
        {"type": "paragraph", "bbox": more},
    ]
    await tag_pdf(
        source,
        output,
        {"elements": [dict(e, page=0) for e in elements]},
        [{"figure_index": 0, "status": "rejected", "text": ""}],
    )
    heard = [line.strip() for line in screen_reader_text(output, markdown=True).split("\n")]
    assert [line for line in heard if line.startswith("#")] == [
        "# Main title", "## Part one", "### Scan to join us", "# Appendix",
    ]
