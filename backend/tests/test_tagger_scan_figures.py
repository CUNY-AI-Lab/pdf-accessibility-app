"""Approved descriptions of regions in a scan OCRmyPDF has read.

OCRmyPDF leaves the page's own content stream without text: it calls an
``/OCR-…`` form XObject holding the hidden text, then paints the scan.
"""

import pikepdf
import pytest

from app.pipeline.tagger import tag_pdf
from app.services.structure_text import screen_reader_text
from tests.pdf_fixtures import helvetica, rendered

WIDTH, HEIGHT = 400, 300
LINES = [(30, 250, "First passage"), (30, 60, "Last passage")]
DRAWING = {"l": 40, "b": 100, "r": 180, "t": 220}
STAMP = {"l": 220, "b": 100, "r": 360, "t": 220}


def ocrmypdf_scan(
    path, *, lines=LINES, box=(0, 0, WIDTH, HEIGHT), unwrapped_scale=False, over_scan=b"",
    soft_mask=False,
):
    """A synthetic scanned page in the layout OCRmyPDF writes.

    ``box`` is where the scan is painted (x, y, width, height) and
    ``over_scan`` is painted after it. ``unwrapped_scale`` sets the page's
    scale without q/Q, as print producers do."""
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(WIDTH, HEIGHT))
    # A different grey in every cell, so a misplaced repaint shows.
    scan = pdf.make_stream(bytes((x * 23 + y * 41) % 200 + 40 for y in range(30) for x in range(40)))
    scan.Type, scan.Subtype = pikepdf.Name.XObject, pikepdf.Name.Image
    scan.Width, scan.Height, scan.BitsPerComponent = 40, 30, 8
    scan.ColorSpace = pikepdf.Name.DeviceGray
    font = pikepdf.Dictionary(F1=helvetica(pdf))
    ocr = pdf.make_stream(b"\n".join(
        f"BT 3 Tr /F1 10 Tf 1 0 0 1 {x} {y} Tm ({text}) Tj ET".encode() for x, y, text in lines
    ))
    ocr.Type, ocr.Subtype = pikepdf.Name.XObject, pikepdf.Name.Form
    ocr.BBox = [0, 0, WIDTH, HEIGHT]
    ocr.Resources = pikepdf.Dictionary(Font=font)
    page.Resources = pikepdf.Dictionary(Font=font, XObject=pikepdf.Dictionary(Im0=scan))
    page.Resources.XObject["/OCR-synthetic"] = ocr
    if soft_mask:
        mask = pdf.make_stream(bytes([128]))
        mask.Type, mask.Subtype = pikepdf.Name.XObject, pikepdf.Name.Image
        mask.Width, mask.Height, mask.BitsPerComponent = 1, 1, 8
        mask.ColorSpace = pikepdf.Name.DeviceGray
        scan.SMask = mask
    x, y, width, height = box
    paint = (
        b".5 0 0 .5 0 0 cm %d 0 0 %d %d %d cm /Im0 Do" % (width * 2, height * 2, x * 2, y * 2)
        if unwrapped_scale
        else b"q\n%d 0 0 %d %d %d cm\n/Im0 Do\nQ" % (width, height, x, y)
    )
    page.Contents = pdf.make_stream(b"q\n/OCR-synthetic Do\n\nQ\n" + paint + b"\n" + over_scan)
    pdf.save(path)
    return path


def scan_elements(*figures):
    """The page's two passages with the given (index, box) figures between."""
    return [
        {"type": "paragraph", "page": 0, "bbox": {"l": 25, "b": 245, "r": 120, "t": 262}},
        *({"type": "figure", "page": 0, "figure_index": i, "bbox": box} for i, box in figures),
        {"type": "paragraph", "page": 0, "bbox": {"l": 25, "b": 55, "r": 120, "t": 72}},
    ]


def approved(index, text):
    return {"figure_index": index, "status": "approved", "text": text}


def heard(path):
    return " ".join(screen_reader_text(path).split())


def figures(path):
    """Each Figure's /Alt, after checking that it points to content of its own."""
    with pikepdf.open(path) as pdf:
        marked = {
            int(instruction.operands[1].MCID): str(instruction.operands[0])
            for instruction in pikepdf.parse_content_stream(pdf.pages[0])
            if str(instruction.operator) == "BDC" and "/MCID" in instruction.operands[1]
        }
        found = [
            kid for kid in pdf.Root.StructTreeRoot.K[0].K if kid.S == pikepdf.Name.Figure
        ]
        for figure in found:
            kids = figure.K if isinstance(figure.K, pikepdf.Array) else [figure.K]
            assert {marked[int(kid.MCID)] for kid in kids} == {"/Figure"}
        return [str(figure.Alt) for figure in found]


async def test_approved_descriptions_on_an_ocrmypdf_page_become_figures(tmp_path):
    source, output = ocrmypdf_scan(tmp_path / "scan.pdf"), tmp_path / "tagged.pdf"
    result = await tag_pdf(
        source, output, {"elements": scan_elements((0, DRAWING), (1, STAMP))},
        [approved(0, "Pencil drawing of two garden beds"), approved(1, "Date stamp")],
    )
    assert figures(output) == ["Pencil drawing of two garden beds", "Date stamp"]
    assert result.figures_tagged == 2
    # Read between the passages, whose text is unchanged.
    with pikepdf.open(output) as pdf:
        assert [str(kid.S) for kid in pdf.Root.StructTreeRoot.K[0].K] == [
            "/P", "/Figure", "/Figure", "/P",
        ]
    assert heard(output) == "First passage Last passage"
    assert rendered(output) == rendered(source)


async def test_region_full_of_misread_handwriting_gets_its_description(tmp_path):
    # OCR of handwriting covers the region with glyphs, which over a scan is
    # no evidence that the region is text rather than a picture.
    noise = [(45, y, "wr em ae ie to ae ea nw ma es") for y in range(102, 215, 10)]
    source = ocrmypdf_scan(tmp_path / "scan.pdf", lines=[LINES[0], *noise, LINES[1]])
    output = tmp_path / "tagged.pdf"
    await tag_pdf(
        source, output, {"elements": scan_elements((0, DRAWING))},
        [approved(0, "Handwritten letter, two paragraphs")],
    )
    assert figures(output) == ["Handwritten letter, two paragraphs"]
    assert heard(output).count("wr em ae") == len(noise)
    assert rendered(output) == rendered(source)


async def test_regions_of_a_scan_smaller_than_its_page_each_get_a_figure(tmp_path):
    source = ocrmypdf_scan(tmp_path / "clipping.pdf", box=(30, 80, 340, 150))
    output = tmp_path / "tagged.pdf"
    await tag_pdf(
        source, output, {"elements": scan_elements((0, DRAWING), (1, STAMP))},
        [approved(0, "Pencil drawing of two garden beds"), approved(1, "Date stamp")],
    )
    assert figures(output) == ["Pencil drawing of two garden beds", "Date stamp"]
    assert rendered(output) == rendered(source)


@pytest.mark.parametrize("unwrapped_scale", [False, True])
async def test_content_painted_over_the_scan_stays_on_top(tmp_path, unwrapped_scale):
    scale = 2 if unwrapped_scale else 1
    source = ocrmypdf_scan(
        tmp_path / "scan.pdf", unwrapped_scale=unwrapped_scale,
        over_scan=b"q 1 0 0 rg %d %d %d %d re f Q" % tuple(v * scale for v in (60, 120, 80, 40)),
    )
    output = tmp_path / "tagged.pdf"
    await tag_pdf(
        source, output, {"elements": scan_elements((0, DRAWING))},
        [approved(0, "Pencil drawing with a red label")],
    )
    assert figures(output) == ["Pencil drawing with a red label"]
    assert rendered(output) == rendered(source)


async def test_a_translucent_scan_is_not_painted_twice(tmp_path):
    source = ocrmypdf_scan(tmp_path / "scan.pdf", soft_mask=True)
    output = tmp_path / "tagged.pdf"
    await tag_pdf(
        source, output, {"elements": scan_elements((0, DRAWING))}, [approved(0, "Pencil drawing")],
    )
    assert rendered(output) == rendered(source)


@pytest.mark.parametrize(
    "decision", [[], [{"figure_index": 0, "status": "rejected", "text": "decorative"}]]
)
async def test_only_approved_descriptions_become_figures(tmp_path, decision):
    source, output = ocrmypdf_scan(tmp_path / "scan.pdf"), tmp_path / "tagged.pdf"
    await tag_pdf(
        source, output, {"elements": scan_elements((0, DRAWING), (1, STAMP))},
        [*decision, approved(1, "Date stamp")],
    )
    assert figures(output) == ["Date stamp"]
