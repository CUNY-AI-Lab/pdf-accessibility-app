import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pikepdf
import pytest

from app.pipeline import classify


def _write_blank_pdf(path: Path) -> None:
    pdf = pikepdf.new()
    pdf.add_blank_page(page_size=(200, 200))
    pdf.save(path)


def _write_text_image_pdf(
    path: Path,
    *,
    pages: int = 1,
    image_width: int = 2000,
    image_height: int = 3000,
    creator: str | None = None,
    producer: str | None = None,
    text: str = "Recognized text",
    render_mode: int = 0,
) -> None:
    pdf = pikepdf.new()
    font = pdf.make_indirect(
        pikepdf.Dictionary(
            {
                "/Type": pikepdf.Name("/Font"),
                "/Subtype": pikepdf.Name("/Type1"),
                "/BaseFont": pikepdf.Name("/Helvetica"),
            }
        )
    )
    for _ in range(pages):
        page = pdf.add_blank_page(page_size=(612, 792))
        image = pdf.make_stream(b"\x00")
        image["/Type"] = pikepdf.Name("/XObject")
        image["/Subtype"] = pikepdf.Name("/Image")
        image["/Width"] = image_width
        image["/Height"] = image_height
        image["/ColorSpace"] = pikepdf.Name("/DeviceGray")
        image["/BitsPerComponent"] = 8
        page.obj["/Resources"] = pikepdf.Dictionary(
            {
                "/Font": pikepdf.Dictionary({"/F1": font}),
                "/XObject": pikepdf.Dictionary({"/Im0": image}),
            }
        )
        page.obj["/Contents"] = pdf.make_stream(
            b"q 612 0 0 792 0 0 cm /Im0 Do Q\n"
            + f"BT /F1 12 Tf {render_mode} Tr 72 720 Td (".encode()
            + text.encode("latin-1")
            + b") Tj ET\n"
        )
    if creator is not None:
        pdf.docinfo["/Creator"] = creator
    if producer is not None:
        pdf.docinfo["/Producer"] = producer
    pdf.save(path)


def test_detect_language_from_text_uses_progressive_sample_tiers(monkeypatch, tmp_path):
    pdf_path = tmp_path / "mixed.pdf"
    calls = []

    def fake_extract_text(_path, *, page_numbers, maxpages):
        calls.append((tuple(page_numbers), maxpages))
        if maxpages == 3:
            return ""
        return "Bonjour tout le monde. Ce document est redige en francais canadien."

    monkeypatch.setattr("pdfminer.high_level.extract_text", fake_extract_text)
    monkeypatch.setattr(classify, "detect_language", lambda text: "fr" if "Bonjour" in text else None)

    assert classify._detect_language_from_text(pdf_path) == "fr"
    assert calls == [
        ((0, 1, 2), 3),
        ((0, 1, 2, 3, 4, 5, 6, 7, 8, 9), 10),
    ]


@pytest.mark.asyncio
async def test_classify_pdf_detects_ocr_scan_with_existing_text_layer(
    monkeypatch, tmp_path
):
    pdf_path = tmp_path / "paper-capture.pdf"
    _write_text_image_pdf(
        pdf_path,
        pages=3,
        creator="ocrmypdf 14.4.0 / Tesseract OCR-PDF",
        producer="Adobe Acrobat Paper Capture Plug-in",
    )

    async def fake_probe_ocr(_path):
        return None

    monkeypatch.setattr(classify, "_sample_pdf_language", AsyncMock(return_value=None))
    monkeypatch.setattr(classify, "_probe_ocr_detect", fake_probe_ocr)

    result = await classify.classify_pdf(pdf_path)

    assert result.type == "ocr_scan"
    assert result.pages_with_text == 3
    assert result.image_heavy_pages == 3
    assert result.total_image_pixels == 18_000_000
    assert result.ocr_scan_like is True


@pytest.mark.asyncio
async def test_classify_pdf_ocrs_pages_whose_text_is_in_their_images(monkeypatch, tmp_path):
    """A page that is one large image and a line of native text has its text
    in the image: the document is mixed and those pages are OCR'd (with
    --redo-ocr, which keeps the native line)."""
    pdf_path = tmp_path / "image-pages.pdf"
    _write_text_image_pdf(pdf_path, pages=3, producer="Report generator")

    async def fake_probe_ocr(_path):
        return None

    monkeypatch.setattr(classify, "_sample_pdf_language", AsyncMock(return_value=None))
    monkeypatch.setattr(classify, "_probe_ocr_detect", fake_probe_ocr)

    result = await classify.classify_pdf(pdf_path)

    assert result.type == "mixed"
    assert result.ocr_pages == [0, 1, 2]
    assert result.pages_with_text == 3
    assert result.image_heavy_pages == 3
    assert result.ocr_scan_like is False


@pytest.mark.asyncio
async def test_classify_pdf_leaves_a_page_with_an_ocr_layer_alone(monkeypatch, tmp_path):
    """Invisible text over a page image is an earlier OCR layer; --redo-ocr
    would replace it, so the page is not OCR'd again."""
    pdf_path = tmp_path / "clipping.pdf"
    _write_text_image_pdf(pdf_path, pages=1, producer="Report generator", render_mode=3)

    async def fake_probe_ocr(_path):
        return None

    monkeypatch.setattr(classify, "_sample_pdf_language", AsyncMock(return_value=None))
    monkeypatch.setattr(classify, "_probe_ocr_detect", fake_probe_ocr)

    result = await classify.classify_pdf(pdf_path)

    assert result.type == "digital"
    assert result.ocr_pages == []


@pytest.mark.asyncio
async def test_classify_pdf_ocrs_a_scanned_page_in_a_born_digital_document(monkeypatch, tmp_path):
    """Eleven text pages and one picture of a page: the document is OCR'd
    (OCRmyPDF's --skip-text then recognizes only the picture page)."""
    pdf_path = tmp_path / "with-scanned-insert.pdf"
    _write_text_image_pdf(pdf_path, pages=1, text="")
    with pikepdf.open(pdf_path, allow_overwriting_input=True) as pdf:
        scanned = pdf.pages[0]
        scanned.obj["/Contents"] = pdf.make_stream(b"q 612 0 0 792 0 0 cm /Im0 Do Q\n")
        font = scanned.obj["/Resources"]["/Font"]
        for _ in range(11):
            page = pdf.add_blank_page(page_size=(612, 792))
            page.obj["/Resources"] = pikepdf.Dictionary({"/Font": font})
            page.obj["/Contents"] = pdf.make_stream(b"BT /F1 12 Tf 72 720 Td (Body text) Tj ET\n")
        pdf.save(pdf_path)

    async def fake_probe_ocr(_path):
        return None

    monkeypatch.setattr(classify, "_sample_pdf_language", AsyncMock(return_value=None))
    monkeypatch.setattr(classify, "_probe_ocr_detect", fake_probe_ocr)

    result = await classify.classify_pdf(pdf_path)

    assert result.pages_with_text == 11
    assert result.type == "mixed"


@pytest.mark.asyncio
async def test_classify_pdf_keeps_a_text_rich_page_with_a_large_image_digital(
    monkeypatch, tmp_path
):
    pdf_path = tmp_path / "figure-page.pdf"
    _write_text_image_pdf(pdf_path, pages=1, text="A sentence of native body text. " * 60)

    async def fake_probe_ocr(_path):
        return None

    monkeypatch.setattr(classify, "_sample_pdf_language", AsyncMock(return_value=None))
    monkeypatch.setattr(classify, "_probe_ocr_detect", fake_probe_ocr)

    result = await classify.classify_pdf(pdf_path)

    assert result.type == "digital"
    assert result.ocr_pages == []


@pytest.mark.asyncio
async def test_classify_pdf_falls_back_to_probe_ocr_after_text_detection_timeout(
    monkeypatch, tmp_path
):
    pdf_path = tmp_path / "digital.pdf"
    _write_blank_pdf(pdf_path)

    async def slow_text_detection(_path):
        await asyncio.sleep(0.05)
        return "fr"

    async def fake_probe_ocr(_path):
        return "es"

    monkeypatch.setattr(classify, "_page_has_text", lambda _page: True)
    monkeypatch.setattr(classify, "_sample_pdf_language", slow_text_detection)
    monkeypatch.setattr(classify, "_probe_ocr_detect", fake_probe_ocr)
    monkeypatch.setattr(classify, "_TEXT_DETECT_TIMEOUT_SECONDS", 0.001)

    result = await classify.classify_pdf(pdf_path)

    assert result.type == "digital"
    assert result.pages_with_text == 1
    assert result.detected_language == "es"


@pytest.mark.asyncio
async def test_classify_pdf_continues_without_language_after_probe_ocr_timeout(
    monkeypatch, tmp_path
):
    pdf_path = tmp_path / "scanned.pdf"
    _write_blank_pdf(pdf_path)

    async def slow_probe_ocr(_path):
        await asyncio.sleep(0.05)
        return "es"

    monkeypatch.setattr(classify, "_page_has_text", lambda _page: False)
    monkeypatch.setattr(classify, "_probe_ocr_detect", slow_probe_ocr)
    monkeypatch.setattr(classify, "_PROBE_OCR_TIMEOUT_SECONDS", 0.001)

    result = await classify.classify_pdf(pdf_path)

    assert result.type == "scanned"
    assert result.pages_with_text == 0
    assert result.detected_language is None


def _write_sideways_layer_pdf(path: Path, *, turn: int, rotate: int = 0, visible: str = "", **kw) -> None:
    """A page image under an invisible text layer running ``turn`` quarter turns."""
    _write_text_image_pdf(path, **kw)
    a, b, c, d = [(1, 0, 0, 1), (0, 1, -1, 0), (-1, 0, 0, -1), (0, -1, 1, 0)][turn]
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        page = pdf.pages[-1]
        page.obj["/Contents"] = pdf.make_stream(
            b"q 612 0 0 792 0 0 cm /Im0 Do Q\n"
            + f"BT /F1 12 Tf 3 Tr {a} {b} {c} {d} 300 400 Tm (Recognized text) Tj ET\n".encode()
            + f"BT /F1 12 Tf 0 Tr 72 40 Td ({visible}) Tj ET\n".encode()
        )
        page.obj["/Rotate"] = rotate
        pdf.save(path)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "turn,rotate,visible,expected",
    [
        (3, 0, "", [0]),  # the layer runs down a page shown upright
        (1, 0, "", [0]),
        (0, 90, "", [0]),
        (0, 0, "", []),  # the layer runs as the page is shown
        (1, 90, "", []),
        (3, 0, "Page 3 of 12", []),  # visible text is not an OCR layer's to replace
    ],
)
async def test_classify_pdf_reads_again_a_scan_whose_ocr_layer_runs_sideways(
    monkeypatch, tmp_path, turn, rotate, visible, expected
):
    pdf_path = tmp_path / "scan.pdf"
    _write_sideways_layer_pdf(
        pdf_path, turn=turn, rotate=rotate, visible=visible, producer="Report generator"
    )
    monkeypatch.setattr(classify, "_sample_pdf_language", AsyncMock(return_value=None))
    monkeypatch.setattr(classify, "_probe_ocr_detect", AsyncMock(return_value=None))

    result = await classify.classify_pdf(pdf_path)

    assert result.ocr_pages == expected
    assert result.force_ocr_pages == []
    assert result.type == ("mixed" if expected else "digital")


@pytest.mark.asyncio
async def test_classify_pdf_rereads_only_the_sideways_page_of_an_ocr_scan(monkeypatch, tmp_path):
    pdf_path = tmp_path / "paper-capture.pdf"
    _write_sideways_layer_pdf(
        pdf_path,
        turn=3,
        pages=3,
        creator="ocrmypdf 14.4.0 / Tesseract OCR-PDF",
        producer="Adobe Acrobat Paper Capture Plug-in",
        render_mode=3,
    )
    monkeypatch.setattr(classify, "_sample_pdf_language", AsyncMock(return_value=None))
    monkeypatch.setattr(classify, "_probe_ocr_detect", AsyncMock(return_value=None))

    result = await classify.classify_pdf(pdf_path)

    assert result.type == "mixed"
    assert result.ocr_pages == [2]
