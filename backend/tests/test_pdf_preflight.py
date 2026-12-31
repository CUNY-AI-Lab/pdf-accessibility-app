import random
from types import SimpleNamespace

import pikepdf
import pytest

from app.services.pdf_preflight import (
    PdfUploadPreflightError,
    inspect_pdf_upload,
    preflight_pdf_upload,
)


def _settings(**overrides):
    defaults = {
        "max_upload_pages": 300,
        "max_upload_page_render_pixels": 75_000_000,
        "upload_preflight_render_dpi": 300,
        "max_upload_image_pixels": 75_000_000,
        "max_upload_total_image_pixels": 1_000_000_000,
        "max_upload_image_heavy_pages": 75,
        "max_upload_ocr_scan_total_image_pixels": 150_000_000,
        "max_upload_ocr_scan_image_heavy_pages": 25,
        "upload_image_heavy_page_min_pixels": 4_000_000,
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def _write_image_pdf(
    path,
    *,
    pages: int = 1,
    image_width: int = 1000,
    image_height: int = 1000,
    creator: str | None = None,
    producer: str | None = None,
):
    pdf = pikepdf.Pdf.new()
    for _ in range(pages):
        page = pdf.add_blank_page(page_size=(612, 792))
        image = pdf.make_stream(b"\x00")
        image["/Type"] = pikepdf.Name("/XObject")
        image["/Subtype"] = pikepdf.Name("/Image")
        image["/Width"] = image_width
        image["/Height"] = image_height
        image["/ColorSpace"] = pikepdf.Name("/DeviceGray")
        image["/BitsPerComponent"] = 8
        page.obj["/Resources"] = pikepdf.Dictionary({
            "/XObject": pikepdf.Dictionary({"/Im0": image})
        })
        page.obj["/Contents"] = pdf.make_stream(b"q 612 0 0 792 0 0 cm /Im0 Do Q")
    if creator is not None:
        pdf.docinfo["/Creator"] = creator
    if producer is not None:
        pdf.docinfo["/Producer"] = producer
    pdf.save(path)


def test_preflight_reports_embedded_image_workload(tmp_path):
    path = tmp_path / "scan.pdf"
    _write_image_pdf(
        path,
        pages=2,
        image_width=2000,
        image_height=3000,
        creator="ocrmypdf 14.4.0",
        producer="Adobe Acrobat Paper Capture Plug-in",
    )

    report = inspect_pdf_upload(path, settings=_settings())

    assert report.page_count == 2
    assert report.max_image_pixels == 6_000_000
    assert report.total_image_pixels == 12_000_000
    assert report.image_heavy_pages == 2
    assert report.creator == "ocrmypdf 14.4.0"
    assert report.producer == "Adobe Acrobat Paper Capture Plug-in"
    assert report.is_ocr_scan_like


def test_preflight_rejects_single_huge_embedded_image(tmp_path):
    path = tmp_path / "huge-page.pdf"
    _write_image_pdf(path, image_width=10_000, image_height=10_000)

    with pytest.raises(PdfUploadPreflightError) as exc_info:
        preflight_pdf_upload(path, settings=_settings(max_upload_image_pixels=50_000_000))

    assert exc_info.value.status_code == 413
    assert "largest page embeds 100 MP" in exc_info.value.detail


def test_preflight_rejects_total_embedded_image_workload(tmp_path):
    path = tmp_path / "many-scans.pdf"
    _write_image_pdf(path, pages=3, image_width=2000, image_height=3000)

    with pytest.raises(PdfUploadPreflightError) as exc_info:
        preflight_pdf_upload(path, settings=_settings(max_upload_total_image_pixels=10_000_000))

    assert "embedded image data totals 18 MP" in exc_info.value.detail


def test_preflight_rejects_ocr_scan_total_workload_with_stricter_cap(tmp_path):
    path = tmp_path / "paper-capture-scan.pdf"
    _write_image_pdf(
        path,
        pages=12,
        image_width=5000,
        image_height=3500,
        creator="ocrmypdf 14.4.0 / Tesseract OCR-PDF",
        producer="Adobe Acrobat 26 Paper Capture Plug-in",
    )

    with pytest.raises(PdfUploadPreflightError) as exc_info:
        preflight_pdf_upload(path, settings=_settings())

    assert "OCR/Paper Capture PDF embeds 210 MP" in exc_info.value.detail
    assert "above the 150 MP self-service limit" in exc_info.value.detail


def test_preflight_allows_same_image_workload_without_ocr_scan_metadata(tmp_path):
    path = tmp_path / "image-rich-digital.pdf"
    _write_image_pdf(
        path,
        pages=12,
        image_width=5000,
        image_height=3500,
        producer="Report generator",
    )

    report = preflight_pdf_upload(path, settings=_settings())

    assert report.total_image_pixels == 210_000_000
    assert not report.is_ocr_scan_like


def test_preflight_rejects_oversized_page_render_area(tmp_path):
    path = tmp_path / "poster.pdf"
    pdf = pikepdf.Pdf.new()
    pdf.add_blank_page(page_size=(3000, 3000))
    pdf.save(path)

    with pytest.raises(PdfUploadPreflightError) as exc_info:
        preflight_pdf_upload(path, settings=_settings(max_upload_page_render_pixels=50_000_000))

    assert "largest page would render" in exc_info.value.detail


def _image(pdf, width, height):
    image = pdf.make_stream(b"\x00")
    image["/Type"] = pikepdf.Name("/XObject")
    image["/Subtype"] = pikepdf.Name("/Image")
    image["/Width"] = width
    image["/Height"] = height
    image["/ColorSpace"] = pikepdf.Name("/DeviceGray")
    image["/BitsPerComponent"] = 8
    return image


def test_preflight_counts_soft_mask_pixels(tmp_path):
    path = tmp_path / "masked.pdf"
    pdf = pikepdf.Pdf.new()
    page = pdf.add_blank_page(page_size=(612, 792))
    shown = _image(pdf, 100, 100)
    shown["/SMask"] = _image(pdf, 5000, 5000)
    page.obj["/Resources"] = pikepdf.Dictionary({"/XObject": pikepdf.Dictionary({"/Im0": shown})})
    page.obj["/Contents"] = pdf.make_stream(b"/Im0 Do")
    pdf.save(path)
    report = inspect_pdf_upload(path, settings=_settings())
    assert report.max_workload_image_pixels == 25_010_000
    # What classification reads stays what the page draws directly.
    assert report.max_image_pixels == 10_000
    with pytest.raises(PdfUploadPreflightError, match="largest page embeds"):
        preflight_pdf_upload(path, settings=_settings(max_upload_image_pixels=20_000_000))


def test_preflight_counts_images_in_annotation_appearances(tmp_path):
    path = tmp_path / "stamped.pdf"
    pdf = pikepdf.Pdf.new()
    page = pdf.add_blank_page(page_size=(612, 792))
    form = pdf.make_stream(b"/Im0 Do")
    form["/Type"] = pikepdf.Name("/XObject")
    form["/Subtype"] = pikepdf.Name("/Form")
    form["/BBox"] = [0, 0, 10, 10]
    form["/Resources"] = pikepdf.Dictionary(
        {"/XObject": pikepdf.Dictionary({"/Im0": _image(pdf, 4000, 4000)})}
    )
    stamp = pdf.make_indirect(
        pikepdf.Dictionary(
            {
                "/Type": pikepdf.Name("/Annot"),
                "/Subtype": pikepdf.Name("/Stamp"),
                "/Rect": [0, 0, 10, 10],
                "/AP": pikepdf.Dictionary({"/N": form}),
            }
        )
    )
    page.obj["/Annots"] = pdf.make_indirect(pikepdf.Array([stamp]))
    pdf.save(path)
    report = inspect_pdf_upload(path, settings=_settings())
    assert report.max_workload_image_pixels == 16_000_000
    assert report.total_workload_image_pixels == 16_000_000
    with pytest.raises(PdfUploadPreflightError, match="totals"):
        preflight_pdf_upload(path, settings=_settings(max_upload_total_image_pixels=10_000_000))


def test_preflight_scales_page_area_by_user_unit(tmp_path):
    path = tmp_path / "user-unit.pdf"
    pdf = pikepdf.Pdf.new()
    page = pdf.add_blank_page(page_size=(612, 792))
    # Letter-sized in units, but each unit is 10 points: a 85 x 110 inch page.
    page.obj["/UserUnit"] = 10
    pdf.save(path)
    report = inspect_pdf_upload(path, settings=_settings())
    assert report.max_page_render_pixels == int((612 * 10 / 72 * 300) * (792 * 10 / 72 * 300))
    with pytest.raises(PdfUploadPreflightError, match="largest page would render"):
        preflight_pdf_upload(path, settings=_settings())


def test_preflight_rejects_a_compressed_stream_that_expands_past_the_limit(tmp_path):
    import zlib

    path = tmp_path / "bomb.pdf"
    pdf = pikepdf.Pdf.new()
    page = pdf.add_blank_page(page_size=(612, 792))
    # 8 MB of spaces is a few KB compressed.
    page.obj["/Contents"] = pdf.make_stream(
        zlib.compress(b" " * 8_000_000), Filter=pikepdf.Name("/FlateDecode")
    )
    pdf.save(path, compress_streams=False)
    with pytest.raises(PdfUploadPreflightError, match="expands"):
        preflight_pdf_upload(path, settings=_settings(max_upload_decoded_stream_bytes=1_000_000))
    # Under the limit, the same file is fine.
    preflight_pdf_upload(path, settings=_settings(max_upload_decoded_stream_bytes=10_000_000))


@pytest.mark.parametrize("hidden", ["compressed twice", "called an image", "called a huge image"])
def test_preflight_rejects_a_stream_that_hides_how_far_it_expands(tmp_path, hidden):
    import zlib

    path = tmp_path / "bomb.pdf"
    pdf = pikepdf.Pdf.new()
    page = pdf.add_blank_page(page_size=(612, 792))
    content = zlib.compress(b" " * 8_000_000)
    if hidden == "compressed twice":
        filters = pikepdf.Array([pikepdf.Name("/FlateDecode")] * 2)
        page.obj["/Contents"] = pdf.make_stream(zlib.compress(content), Filter=filters)
    else:
        side = 10 if hidden == "called an image" else 100_000
        page.obj["/Contents"] = pdf.make_stream(
            content, Filter=pikepdf.Name("/FlateDecode"), Subtype=pikepdf.Name("/Image"), Width=side, Height=side
        )
    pdf.save(path, compress_streams=False, stream_decode_level=pikepdf.StreamDecodeLevel.none)
    limits = {"max_upload_image_pixels": 500_000}
    with pytest.raises(PdfUploadPreflightError, match="expands"):
        preflight_pdf_upload(path, settings=_settings(max_upload_decoded_stream_bytes=1_000_000, **limits))
    preflight_pdf_upload(path, settings=_settings(max_upload_decoded_stream_bytes=10_000_000, **limits))


def test_preflight_ends_where_compressed_data_does(tmp_path):
    import zlib

    path = tmp_path / "stray.pdf"
    pdf = pikepdf.Pdf.new()
    # More than is decoded at a time, and a byte after it that belongs to nothing.
    pdf.add_blank_page(page_size=(612, 792)).Contents = pdf.make_stream(
        zlib.compress(b"q Q " * 500_000) + b"\n", Filter=pikepdf.Name("/FlateDecode")
    )
    pdf.save(path, compress_streams=False, stream_decode_level=pikepdf.StreamDecodeLevel.none)
    assert preflight_pdf_upload(path, settings=_settings()).page_count == 1


def test_preflight_leaves_images_to_their_pixel_limits(tmp_path):
    path = tmp_path / "image.pdf"
    pdf = pikepdf.Pdf.new()
    page = pdf.add_blank_page(page_size=(612, 792))
    image = pdf.make_stream(
        bytes(1000 * 1000 * 3), Type=pikepdf.Name("/XObject"), Subtype=pikepdf.Name("/Image"),
        Width=1000, Height=1000, BitsPerComponent=8, ColorSpace=pikepdf.Name("/DeviceRGB"),
    )
    page.obj["/Resources"] = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))
    page.obj["/Contents"] = pdf.make_stream(b"/Im Do")
    pdf.save(path, compress_streams=True)
    preflight_pdf_upload(path, settings=_settings(max_upload_decoded_stream_bytes=1_000_000))


def test_preflight_bounds_total_decompressed_stream_data(tmp_path):
    import zlib

    path = tmp_path / "many.pdf"
    pdf = pikepdf.Pdf.new()
    for _ in range(4):
        page = pdf.add_blank_page(page_size=(612, 792))
        page.obj["/Contents"] = pdf.make_stream(
            zlib.compress(b" " * 600_000), Filter=pikepdf.Name("/FlateDecode")
        )
    pdf.save(path, compress_streams=False)
    with pytest.raises(PdfUploadPreflightError, match="streams expand past"):
        preflight_pdf_upload(
            path,
            settings=_settings(
                max_upload_decoded_stream_bytes=1_000_000,
                max_upload_decoded_total_bytes=2_000_000,
            ),
        )


def test_preflight_rejects_too_many_objects(tmp_path):
    path = tmp_path / "objects.pdf"
    _write_image_pdf(path, pages=30)
    with pytest.raises(PdfUploadPreflightError, match="objects"):
        preflight_pdf_upload(path, settings=_settings(max_upload_objects=50))
    preflight_pdf_upload(path, settings=_settings(max_upload_objects=10_000))


def test_preflight_refuses_deeply_nested_forms_in_annotation_appearances(tmp_path):
    path = tmp_path / "nested.pdf"
    pdf = pikepdf.Pdf.new()
    page = pdf.add_blank_page(page_size=(612, 792))
    inner = pdf.make_stream(b"")
    inner["/Type"] = pikepdf.Name("/XObject")
    inner["/Subtype"] = pikepdf.Name("/Form")
    inner["/BBox"] = [0, 0, 10, 10]
    for _ in range(80):
        outer = pdf.make_stream(b"/F Do")
        outer["/Type"] = pikepdf.Name("/XObject")
        outer["/Subtype"] = pikepdf.Name("/Form")
        outer["/BBox"] = [0, 0, 10, 10]
        outer["/Resources"] = pikepdf.Dictionary({"/XObject": pikepdf.Dictionary({"/F": inner})})
        inner = outer
    stamp = pdf.make_indirect(
        pikepdf.Dictionary(
            {
                "/Type": pikepdf.Name("/Annot"),
                "/Subtype": pikepdf.Name("/Stamp"),
                "/Rect": [0, 0, 10, 10],
                "/AP": pikepdf.Dictionary({"/N": inner}),
            }
        )
    )
    page.obj["/Annots"] = pdf.make_indirect(pikepdf.Array([stamp]))
    pdf.save(path)
    with pytest.raises(PdfUploadPreflightError, match="nesting"):
        inspect_pdf_upload(path, settings=_settings())


def test_preflight_counts_only_the_images_each_page_draws(tmp_path):
    path = tmp_path / "shared.pdf"
    pdf = pikepdf.Pdf.new()
    # As LibreOffice writes it: one dictionary of all the images for all pages.
    form = pdf.make_stream(b"/Photo2 Do")
    form["/Type"] = pikepdf.Name("/XObject")
    form["/Subtype"] = pikepdf.Name("/Form")
    form["/BBox"] = [0, 0, 612, 792]
    shared = pdf.make_indirect(
        pikepdf.Dictionary(
            {
                "/XObject": pikepdf.Dictionary(
                    {
                        "/Photo1": _image(pdf, 3000, 2000),
                        "/Photo2": _image(pdf, 1000, 1000),
                        "/InForm": form,
                    }
                )
            }
        )
    )
    for content in (b"/Photo1 Do", b"/InForm Do", *[b""] * 88):
        page = pdf.add_blank_page(page_size=(612, 792))
        page.obj["/Resources"] = shared
        page.obj["/Contents"] = pdf.make_stream(content)
    pdf.save(path)

    report = preflight_pdf_upload(path, settings=_settings())

    assert report.image_heavy_pages == 1
    assert report.total_image_pixels == report.total_workload_image_pixels == 7_000_000


def test_preflight_says_a_locked_pdf_needs_its_password(tmp_path):
    locked, broken = tmp_path / "locked.pdf", tmp_path / "broken.pdf"
    pdf = pikepdf.Pdf.new()
    pdf.add_blank_page(page_size=(612, 792))
    pdf.save(locked, encryption=pikepdf.Encryption(user="secret", owner="secret"))
    broken.write_bytes(b"not a PDF")

    for path, said in ((locked, "password"), (broken, "read this file as a PDF")):
        with pytest.raises(PdfUploadPreflightError, match=said) as refused:
            preflight_pdf_upload(path, settings=_settings())
        assert refused.value.status_code == 400


def test_preflight_refuses_a_pdf_whose_pages_are_not_what_it_holds(tmp_path):
    def saved(name, change):
        pdf = pikepdf.Pdf.new()
        pdf.add_blank_page(page_size=(612, 792))
        change(pdf)
        pdf.save(tmp_path / name)
        return tmp_path / name

    def attach(pdf):
        pdf.attachments["chapter.pdf"] = b"%PDF-1.7"

    def portfolio(pdf):
        attach(pdf)
        pdf.Root.Collection = pikepdf.Dictionary()

    def adobe_only_form(pdf):
        pdf.Root.NeedsRendering = True

    assert preflight_pdf_upload(saved("attached.pdf", attach), settings=_settings()).page_count == 1
    for name, change, said in (("portfolio.pdf", portfolio, "portfolio"), ("form.pdf", adobe_only_form, "form")):
        with pytest.raises(PdfUploadPreflightError, match=said) as refused:
            preflight_pdf_upload(saved(name, change), settings=_settings())
        assert refused.value.status_code == 400


@pytest.mark.parametrize("for_the_web", [False, True])
def test_preflight_refuses_a_download_that_was_cut_off(tmp_path, for_the_web):
    whole, cut = tmp_path / "whole.pdf", tmp_path / "cut.pdf"
    pdf = pikepdf.Pdf.new()
    for _ in range(9):
        pdf.add_blank_page(page_size=(612, 792)).Contents = pdf.make_stream(random.Random(1).randbytes(4000))
    pdf.save(whole, linearize=for_the_web)
    preflight_pdf_upload(whole, settings=_settings())
    data = whole.read_bytes()
    cut.write_bytes(data[: len(data) // 2])
    with pytest.raises(PdfUploadPreflightError, match="read this file as a PDF"):
        preflight_pdf_upload(cut, settings=_settings())
