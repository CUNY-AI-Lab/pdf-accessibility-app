"""Recorded figure reply shapes and honest recovery of undescribed figures."""

import base64

import pytest
from PIL import Image

from app.pipeline import alt_text
from app.pipeline.orchestrator import _alt_text_entry_state
from app.pipeline.structure import FigureInfo, _save_docling_figures
from app.services import intelligence_semantics
from app.services.figure_decisions import normalize_figure_decision
from app.services.semantic_units import SemanticUnit


@pytest.mark.parametrize("field", ["action", "decision", "suggested_action"])
@pytest.mark.parametrize("action", ["set_alt_text", "mark_decorative", "reclassify_region"])
def test_observed_action_fields(field, action):
    result = normalize_figure_decision(
        {field: action, "alt_text": "Three bars rise from left to right."}
    )
    assert result["suggested_action"] == action
    assert result["alt_text"] == "Three bars rise from left to right."


@pytest.mark.asyncio
async def test_semantic_figure_parser_honors_recorded_decoration(monkeypatch):
    async def reply(**kwargs):
        return {"unit_id": "figure-6", "unit_type": "figure", "action": "mark_decorative"}

    monkeypatch.setattr(intelligence_semantics, "request_llm_json", reply)
    unit = SemanticUnit(
        unit_id="figure-6", unit_type="figure", page=1, accessibility_goal="Describe"
    )
    result = await intelligence_semantics.adjudicate_semantic_unit(
        job=None, unit=unit, llm_client=None
    )
    assert result.suggested_action == "mark_decorative"


@pytest.mark.parametrize("text", [True, 17, {"text": "A chart"}, ["A chart"]])
def test_nonstring_model_payloads_do_not_become_descriptions(text):
    result = normalize_figure_decision({"action": {"set_alt_text": True}, "alt_text": text})
    assert result["alt_text"] == ""
    assert result["suggested_action"] == "manual_only"


@pytest.mark.parametrize("field", ["set_alt_text", "resolved_alt_text", "resolved_text"])
def test_observed_description_payload_fields(field):
    result = normalize_figure_decision(
        {"action": "set_alt_text", field: "A face with numbered landmarks."}
    )
    assert result["alt_text"] == "A face with numbered landmarks."


@pytest.mark.parametrize(
    "placeholder", ["N/A", "No description available.", "Unable to describe", "[Generation failed]"]
)
def test_boilerplate_descriptions_and_captions_keep_the_hold(placeholder):
    result = alt_text.AltTextResult(figure_index=0, generated_text=placeholder)
    assert _alt_text_entry_state(result, caption=placeholder) == (
        "pending_review",
        "",
    )


@pytest.mark.parametrize('failed', [False, True])
def test_missing_docling_crop_keeps_its_index_and_pending_candidate(tmp_path, monkeypatch, failed):
    from app.pipeline.structure import ensure_figure_images
    from app.services import pdf_preview
    from tests.test_figure_descriptions import _figure_pdf
    source = _figure_pdf(tmp_path / 'source.pdf')
    calls = []
    def render(*args, **kwargs):
        calls.append(args)
        if failed:
            raise ValueError('unrenderable page')
        return b'crop'
    monkeypatch.setattr(pdf_preview, 'render_bbox_preview_png_bytes', render)
    structure = {'elements':[{'type':'figure','figure_index':7,'page':0,
                             'bbox':{'l':10,'b':20,'r':30,'t':40}}]}
    [figure] = ensure_figure_images(source,structure,[],tmp_path / 'figures')
    assert figure.index == 7
    assert figure.path.exists() is not failed
    assert calls[0][1] == 1


def _checkered_page(path, *, rotate=0):
    """A page drawing an 8x8 checkerboard image at user box (40, 100)-(120, 180)."""
    import pikepdf

    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(200, 300))
    pixels = bytes(255 * ((x + y) % 2) for y in range(8) for x in range(8))
    image = pdf.make_stream(pixels)
    image.update(
        {
            "/Type": pikepdf.Name("/XObject"),
            "/Subtype": pikepdf.Name("/Image"),
            "/Width": 8,
            "/Height": 8,
            "/ColorSpace": pikepdf.Name("/DeviceGray"),
            "/BitsPerComponent": 8,
        }
    )
    page["/Resources"] = pikepdf.Dictionary({"/XObject": pikepdf.Dictionary({"/Im0": image})})
    page["/Contents"] = pdf.make_stream(b"q 80 0 0 80 40 100 cm /Im0 Do Q\n")
    if rotate:
        page["/Rotate"] = rotate
    pdf.save(path)
    return path


def _docling_box(pdf_path, user_box):
    import pypdfium2 as pdfium

    from app.pipeline.page_frame import PageFrame

    document = pdfium.PdfDocument(str(pdf_path))
    try:
        return PageFrame.of(document[0]).to_docling(user_box)
    finally:
        document.close()


@pytest.mark.parametrize("rotate", [0, 90])
def test_docling_image_showing_less_than_the_page_is_replaced(tmp_path, rotate):
    from app.pipeline.structure import ensure_figure_images

    source = _checkered_page(tmp_path / "source.pdf", rotate=rotate)
    bbox = _docling_box(source, {"l": 40, "b": 100, "r": 120, "t": 180})
    path = tmp_path / "figure_0.png"
    Image.new("RGB", (160, 160), (190, 190, 190)).save(path)
    figure = FigureInfo(index=0, path=path, page=0, bbox=bbox)
    structure = {"elements": [{"type": "figure", "figure_index": 0, "page": 0, "bbox": bbox}]}
    [result] = ensure_figure_images(source, structure, [figure], tmp_path / "figures")
    assert result.path == path
    # The figure now shows the page's checkerboard: each cell black or white,
    # and each unlike its neighbour, whichever way the page is turned.
    with Image.open(path) as image:
        cells = image.convert("L").resize((8, 8), Image.Resampling.BOX)
    dark = [[cells.getpixel((x, y)) < 64 for x in range(8)] for y in range(8)]
    assert all(
        cells.getpixel((x, y)) < 64 or cells.getpixel((x, y)) > 191
        for x in range(8)
        for y in range(8)
    )
    assert all(dark[y][x] != dark[y][x + 1] for y in range(8) for x in range(7))
    assert all(dark[y][x] != dark[y + 1][x] for y in range(7) for x in range(8))


def _layered_scan_page(path):
    """A page drawn as a layered scan, at user box (40, 100)-(120, 180).

    The background image has each text line smudged into a grey block; a
    stencil mask over it paints the letter strokes black. Returns the page
    and the background alone, as Docling's image of the region shows it.
    """
    import pikepdf

    side = 160
    in_line = [10 <= y % 20 < 20 and 10 <= y < 150 for y in range(side)]
    background = bytes(
        128 if in_line[y] and 10 <= x < 150 else 255 for y in range(side) for x in range(side)
    )
    strokes = bytearray()  # 1 bit per pixel; 0 paints with the fill colour
    for y in range(side):
        bits = [0 if in_line[y] and 10 <= x < 150 and x % 4 < 2 else 1 for x in range(side)]
        for start in range(0, side, 8):
            strokes.append(int("".join(map(str, bits[start:start + 8])), 2))

    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(200, 300))
    common = {"/Type": pikepdf.Name("/XObject"), "/Subtype": pikepdf.Name("/Image"),
              "/Width": side, "/Height": side}
    background_image = pdf.make_stream(background)
    background_image.update({**common, "/ColorSpace": pikepdf.Name("/DeviceGray"),
                             "/BitsPerComponent": 8})
    mask = pdf.make_stream(bytes(strokes))
    mask.update({**common, "/ImageMask": True, "/BitsPerComponent": 1})
    page["/Resources"] = pikepdf.Dictionary(
        {"/XObject": pikepdf.Dictionary({"/Bg": background_image, "/Fg": mask})}
    )
    page["/Contents"] = pdf.make_stream(
        b"q 80 0 0 80 40 100 cm /Bg Do Q q 0 g 80 0 0 80 40 100 cm /Fg Do Q\n"
    )
    pdf.save(path)
    return path, Image.frombytes("L", (side, side), background)


def test_docling_image_of_a_layered_scans_background_is_replaced(tmp_path):
    from app.pipeline.structure import ensure_figure_images

    source, background = _layered_scan_page(tmp_path / "source.pdf")
    path = tmp_path / "figure_0.png"
    background.save(path)
    bbox = _docling_box(source, {"l": 40, "b": 100, "r": 120, "t": 180})
    figure = FigureInfo(index=0, path=path, page=0, bbox=bbox)
    structure = {"elements": [{"type": "figure", "figure_index": 0, "page": 0, "bbox": bbox}]}
    [result] = ensure_figure_images(source, structure, [figure], tmp_path / "figures")
    assert result.path == path
    # The figure now shows the strokes the page draws over the smudges.
    with Image.open(path) as image:
        ink = [image.convert("L").getpixel((x, 15)) < 64 for x in range(20, 140)]
    assert sum(a != b for a, b in zip(ink, ink[1:])) >= 40


def test_docling_image_matching_the_page_is_kept(tmp_path):
    from app.pipeline.structure import ensure_figure_images

    source = _checkered_page(tmp_path / "source.pdf")
    path = tmp_path / "figure_0.png"
    checks = Image.new("L", (8, 8))
    checks.putdata([255 * ((x + y) % 2) for y in range(8) for x in range(8)])
    checks.resize((160, 160), Image.Resampling.NEAREST).save(path)
    before = path.read_bytes()
    bbox = {"l": 40, "b": 100, "r": 120, "t": 180}
    ensure_figure_images(
        source, {"elements": []}, [FigureInfo(0, path, page=0, bbox=bbox)], tmp_path / "figures"
    )
    assert path.read_bytes() == before


@pytest.mark.parametrize("content", ["flat", "unreadable"])
def test_docling_image_kept_when_the_page_region_is_blank_or_unreadable(tmp_path, content):
    from app.pipeline.structure import ensure_figure_images

    source = _checkered_page(tmp_path / "source.pdf")
    path = tmp_path / "figure_0.png"
    if content == "flat":
        Image.new("RGB", (40, 40), (190, 190, 190)).save(path)
        bbox = {"l": 130, "b": 20, "r": 190, "t": 80}  # empty white page area
    else:
        path.write_bytes(b"not an image")
        bbox = {"l": 40, "b": 100, "r": 120, "t": 180}
    before = path.read_bytes()
    ensure_figure_images(
        source, {"elements": []}, [FigureInfo(0, path, page=0, bbox=bbox)], tmp_path / "figures"
    )
    assert path.read_bytes() == before


@pytest.mark.parametrize("modern", [True, False])
def test_structure_preserves_picture_classification(tmp_path, modern):
    path = tmp_path / "figure.png"
    Image.new("RGB", (40, 40), "blue").save(path)
    prediction = {"class_name": "bar_chart", "confidence": 0.9}
    picture = {
        "prov": [{"page_no": 1, "bbox": {"l": 40, "b": 40, "r": 140, "t": 140}}],
        "image": {"uri": "data:image/png;base64," + base64.b64encode(path.read_bytes()).decode()},
    }
    if modern:
        picture["meta"] = {"classification": {"predictions": [prediction]}}
    else:
        picture["annotations"] = [{"kind": "classification", "predicted_classes": [prediction]}]
    [saved] = _save_docling_figures({"pictures": [picture]}, tmp_path / "figures")
    assert saved.classification == "bar_chart"
