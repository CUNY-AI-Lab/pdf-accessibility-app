from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pikepdf

OCR_SCAN_METADATA_MARKERS = ("ocrmypdf", "paper capture", "tesseract")


@dataclass(frozen=True)
class PdfUploadPreflightReport:
    page_count: int
    max_page_render_pixels: int
    max_image_pixels: int
    total_image_pixels: int
    image_heavy_pages: int
    creator: str = ""
    producer: str = ""
    has_structure_tree: bool = False
    has_acroform: bool = False

    @property
    def is_ocr_scan_like(self) -> bool:
        metadata = f"{self.creator} {self.producer}".casefold()
        return any(marker in metadata for marker in OCR_SCAN_METADATA_MARKERS)


class PdfUploadPreflightError(ValueError):
    def __init__(
        self,
        detail: str,
        *,
        status_code: int = 413,
        report: PdfUploadPreflightReport | None = None,
    ):
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code
        self.report = report


def _setting_int(settings: Any, name: str, default: int) -> int:
    try:
        value = int(getattr(settings, name, default))
    except (TypeError, ValueError):
        value = default
    return max(1, value)


def _megapixels(pixels: int) -> str:
    return f"{pixels / 1_000_000:.0f} MP"


def _metadata_text(info: Any, key: str) -> str:
    try:
        value = info.get(key, "")
    except Exception:
        return ""
    return str(value or "").strip()


def _object_key(obj: Any) -> tuple[int, int] | int:
    try:
        objgen = tuple(obj.objgen)
        return objgen if objgen != (0, 0) else id(obj)
    except Exception:
        return id(obj)


def _image_pixels(image: Any) -> int:
    try:
        width = int(image.get("/Width", 0) or 0)
        height = int(image.get("/Height", 0) or 0)
    except (TypeError, ValueError):
        return 0
    return max(0, width) * max(0, height)


def _iter_resource_image_pixels(resources: Any, *, visited: set[tuple[int, int] | int], depth: int = 0):
    if depth > 64:
        raise PdfUploadPreflightError("PDF form nesting exceeds the supported depth.")
    if not hasattr(resources, "get"):
        return

    xobjects = resources.get("/XObject")
    if not hasattr(xobjects, "values"):
        return

    for xobject in xobjects.values():
        if not hasattr(xobject, "get"):
            continue

        key = _object_key(xobject)
        if key in visited:
            continue
        visited.add(key)

        subtype = xobject.get("/Subtype")
        if subtype == pikepdf.Name("/Image"):
            yield _image_pixels(xobject)
        elif subtype == pikepdf.Name("/Form"):
            yield from _iter_resource_image_pixels(
                xobject.get("/Resources"),
                visited=visited, depth=depth + 1,
            )


def _page_render_pixels(page: pikepdf.Page, *, dpi: int) -> int:
    try:
        mediabox = page.mediabox
        width_points = max(0.0, float(mediabox[2]) - float(mediabox[0]))
        height_points = max(0.0, float(mediabox[3]) - float(mediabox[1]))
    except Exception:
        return 0

    width_pixels = width_points / 72.0 * dpi
    height_pixels = height_points / 72.0 * dpi
    return int(width_pixels * height_pixels)


def page_image_pixels_of(page: Any) -> int:
    """The pixels of every image a page draws, forms included."""
    resources = page.get("/Resources", {}) if hasattr(page, "get") else page.obj.get("/Resources")
    return sum(_iter_resource_image_pixels(resources, visited=set()))


def inspect_pdf_upload(path: Path, *, settings: Any) -> PdfUploadPreflightReport:
    dpi = _setting_int(settings, "upload_preflight_render_dpi", 300)

    try:
        with pikepdf.open(str(path)) as pdf:
            if len(pdf.objects) > 500_000:
                raise PdfUploadPreflightError("PDF has too many indirect objects to process.")
            page_count = len(pdf.pages)
            creator = _metadata_text(pdf.docinfo, "/Creator")
            producer = _metadata_text(pdf.docinfo, "/Producer")
            has_structure_tree = "/StructTreeRoot" in pdf.Root
            has_acroform = "/AcroForm" in pdf.Root
            max_page_render_pixels = 0
            max_image_pixels = 0
            total_image_pixels = 0
            image_heavy_pages = 0
            image_heavy_page_min_pixels = _setting_int(
                settings,
                "upload_image_heavy_page_min_pixels",
                4_000_000,
            )

            for page in pdf.pages:
                max_page_render_pixels = max(
                    max_page_render_pixels,
                    _page_render_pixels(page, dpi=dpi),
                )
                page_image_pixels = page_image_pixels_of(page)
                total_image_pixels += page_image_pixels
                max_image_pixels = max(max_image_pixels, page_image_pixels)
                if page_image_pixels >= image_heavy_page_min_pixels:
                    image_heavy_pages += 1
    except pikepdf.PdfError as exc:
        raise PdfUploadPreflightError(
            "File is not a readable PDF",
            status_code=400,
        ) from exc

    return PdfUploadPreflightReport(
        page_count=page_count,
        max_page_render_pixels=max_page_render_pixels,
        max_image_pixels=max_image_pixels,
        total_image_pixels=total_image_pixels,
        image_heavy_pages=image_heavy_pages,
        creator=creator,
        producer=producer,
        has_structure_tree=has_structure_tree,
        has_acroform=has_acroform,
    )


def preflight_pdf_upload(path: Path, *, settings: Any) -> PdfUploadPreflightReport:
    report = inspect_pdf_upload(path, settings=settings)

    max_pages = _setting_int(settings, "max_upload_pages", 300)
    max_page_render_pixels = _setting_int(settings, "max_upload_page_render_pixels", 75_000_000)
    max_image_pixels = _setting_int(settings, "max_upload_image_pixels", 75_000_000)
    max_total_image_pixels = _setting_int(
        settings,
        "max_upload_total_image_pixels",
        1_000_000_000,
    )
    max_image_heavy_pages = _setting_int(settings, "max_upload_image_heavy_pages", 75)
    max_ocr_scan_total_image_pixels = _setting_int(
        settings,
        "max_upload_ocr_scan_total_image_pixels",
        150_000_000,
    )
    max_ocr_scan_image_heavy_pages = _setting_int(
        settings,
        "max_upload_ocr_scan_image_heavy_pages",
        25,
    )

    reasons: list[str] = []
    if report.page_count > max_pages:
        reasons.append(f"{report.page_count} pages exceeds the {max_pages}-page limit")
    if report.max_page_render_pixels > max_page_render_pixels:
        reasons.append(
            f"the largest page would render at {_megapixels(report.max_page_render_pixels)}, "
            f"above the {_megapixels(max_page_render_pixels)} limit"
        )
    if report.max_image_pixels > max_image_pixels:
        reasons.append(
            f"the largest page embeds {_megapixels(report.max_image_pixels)} of image data, "
            f"above the {_megapixels(max_image_pixels)} limit"
        )
    if report.total_image_pixels > max_total_image_pixels:
        reasons.append(
            f"embedded image data totals {_megapixels(report.total_image_pixels)}, "
            f"above the {_megapixels(max_total_image_pixels)} limit"
        )
    if report.image_heavy_pages > max_image_heavy_pages:
        reasons.append(
            f"{report.image_heavy_pages} image-heavy pages exceeds the "
            f"{max_image_heavy_pages}-page self-service limit"
        )
    if (
        report.is_ocr_scan_like
        and report.total_image_pixels > max_ocr_scan_total_image_pixels
    ):
        reasons.append(
            "this OCR/Paper Capture PDF embeds "
            f"{_megapixels(report.total_image_pixels)} of scan image data, "
            f"above the {_megapixels(max_ocr_scan_total_image_pixels)} "
            "self-service limit"
        )
    if (
        report.is_ocr_scan_like
        and report.image_heavy_pages > max_ocr_scan_image_heavy_pages
    ):
        reasons.append(
            f"this OCR/Paper Capture PDF has {report.image_heavy_pages} "
            "image-heavy pages, above the "
            f"{max_ocr_scan_image_heavy_pages}-page self-service limit"
        )

    if reasons:
        raise PdfUploadPreflightError(
            "This PDF is too large or image-heavy for self-service processing: "
            + "; ".join(reasons)
            + ". Split it into smaller sections, downsample scan images, "
            "or contact the CUNY AI Lab for assisted remediation.",
            report=report,
        )

    return report
