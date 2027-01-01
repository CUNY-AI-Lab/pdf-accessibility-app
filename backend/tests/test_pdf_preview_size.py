from io import BytesIO

import pikepdf
import pypdfium2 as pdfium
import pytest
from PIL import Image

from app.pipeline.page_frame import PageFrame
from app.services import pdf_preview


def _page(path, width_points, height_points, rotate=0):
    with pikepdf.new() as pdf:
        page = pdf.add_blank_page(page_size=(width_points, height_points))
        if rotate:
            page.obj.Rotate = rotate
        page.Contents = pdf.make_stream(b"0 0 1 rg 10 10 50 50 re f")
        pdf.save(path)
    return path


def _render(path, monkeypatch):
    requested = []
    real_run = pdf_preview.run_bounded

    def run(cmd, **kwargs):
        requested.append(float(cmd[cmd.index("-r") + 1]))
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(pdf_preview, "run_bounded", run)
    png = pdf_preview.render_page_png_bytes(path, 1)
    with Image.open(BytesIO(png)) as image:
        return requested[0], image.size


def test_a_poster_page_renders_at_its_preview_width(tmp_path, monkeypatch):
    # 100 x 50 inches: 144 dpi would be a 14,400-pixel-wide render.
    dpi, (width, _) = _render(_page(tmp_path / "poster.pdf", 7200, 3600), monkeypatch)
    assert dpi <= 14.0
    assert pdf_preview.MAX_IMAGE_WIDTH - 1 <= width <= pdf_preview.MAX_IMAGE_WIDTH


def test_a_rotated_poster_uses_its_displayed_width(tmp_path, monkeypatch):
    # Rotated a quarter turn, the 7,200-point side is the height on screen.
    dpi, (width, height) = _render(_page(tmp_path / "rotated.pdf", 7200, 3600, rotate=90), monkeypatch)
    assert dpi <= 28.0
    assert height > width


def test_a_letter_page_keeps_the_preview_resolution(tmp_path, monkeypatch):
    dpi, (width, _) = _render(_page(tmp_path / "letter.pdf", 612, 792), monkeypatch)
    assert dpi == pdf_preview.RENDER_DPI
    assert width == 1224


@pytest.mark.parametrize("rotate", [0, 90, 180, 270])
@pytest.mark.parametrize("cropped", [False, True])
@pytest.mark.parametrize("unit", [1, 2])
def test_a_crop_shows_its_part_of_the_page_as_displayed(tmp_path, rotate, cropped, unit):
    path = tmp_path / "page.pdf"
    with pikepdf.new() as pdf:
        page = pdf.add_blank_page(page_size=(612, 792))
        page.obj.Rotate = rotate
        if unit != 1:
            page.obj.UserUnit = unit
        if cropped:
            page.obj.CropBox = [100, 150, 500, 700]
        page.Contents = pdf.make_stream(b"0 0 1 rg 130 500 60 40 re f")
        pdf.save(path)
    with pdfium.PdfDocument(path) as document:
        box = PageFrame.of(document[0]).to_docling({"l": 130, "b": 500, "r": 190, "t": 540})

    png = pdf_preview.render_bbox_preview_png_bytes(path, 1, box, crop_margin_points=0, highlight=False)

    with Image.open(BytesIO(png)) as image:
        colors = image.convert("RGB").getcolors(image.width * image.height)
        blue = sum(count for count, (red, _, blue) in colors if blue > 200 and red < 50)
        assert blue / (image.width * image.height) > 0.5
