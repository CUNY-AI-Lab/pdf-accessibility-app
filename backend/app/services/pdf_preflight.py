import zlib
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from itertools import takewhile
from pathlib import Path
from typing import Any

import pikepdf
import pypdfium2 as pdfium

from app.pdfium_guard import PDFIUM_LOCK

DECODE_CHUNK_BYTES = 1024 * 1024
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
    # Image pixels a renderer must also decode: soft masks and images inside
    # annotation appearances. Limits use these; classification does not.
    max_workload_image_pixels: int = 0
    total_workload_image_pixels: int = 0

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


def _drawn_xobjects(owner: Any, resources: Any) -> list[Any]:
    """The images and forms a page or form draws, by its content.

    Resources can list more than that: LibreOffice gives every page one
    dictionary of all the document's images. Content that cannot be read
    counts as drawing everything it could.
    """
    xobjects = resources.get("/XObject") if hasattr(resources, "get") else None
    if not isinstance(xobjects, pikepdf.Dictionary) or not len(xobjects):
        return []
    try:
        names = {
            str(instruction.operands[0])
            for instruction in pikepdf.parse_content_stream(owner, "Do")
            if len(instruction.operands)
        }
    except pikepdf.PdfError:
        names = set(xobjects.keys())
    return [xobjects[name] for name in sorted(names) if name in xobjects]


def _drawn_images(
    owner: Any, resources: Any, *, visited: set[tuple[int, int] | int], depth: int = 0
) -> Iterator[pikepdf.Stream]:
    """Every image a page or form draws, each once, with those in its forms."""
    if depth > 64:
        raise PdfUploadPreflightError("PDF form nesting exceeds the supported depth.")
    for xobject in _drawn_xobjects(owner, resources):
        if not isinstance(xobject, pikepdf.Stream) or _object_key(xobject) in visited:
            continue
        visited.add(_object_key(xobject))
        subtype = xobject.get("/Subtype")
        if subtype == pikepdf.Name("/Image"):
            yield xobject
        elif subtype == pikepdf.Name("/Form"):
            # A form without resources of its own uses its page's.
            yield from _drawn_images(
                xobject, xobject.get("/Resources", resources), visited=visited, depth=depth + 1
            )


def _page_render_pixels(page: pikepdf.Page, *, dpi: int) -> int:
    try:
        mediabox = page.mediabox
        # /UserUnit makes each unit that many points (PDF 1.6), as previews render it.
        unit = max(1.0, float(page.obj.get("/UserUnit", 1)))
        width_points = max(0.0, float(mediabox[2]) - float(mediabox[0])) * unit
        height_points = max(0.0, float(mediabox[3]) - float(mediabox[1])) * unit
    except Exception:
        return 0

    width_pixels = width_points / 72.0 * dpi
    height_pixels = height_points / 72.0 * dpi
    return int(width_pixels * height_pixels)


def page_image_pixels_of(page: pikepdf.Page) -> int:
    """The pixels of every image a page draws, forms included."""
    return _page_image_pixels(page)[0]


def _annotation_appearances(page: Any):
    annotations = page.get("/Annots") if hasattr(page, "get") else None
    if not isinstance(annotations, pikepdf.Array):
        return
    for annotation in annotations:
        appearance = annotation.get("/AP") if hasattr(annotation, "get") else None
        if not hasattr(appearance, "get"):
            continue
        for kind in ("/N", "/R", "/D"):
            entry = appearance.get(kind)
            if isinstance(entry, pikepdf.Stream):
                yield entry
            elif isinstance(entry, pikepdf.Dictionary):
                # Appearance states (checkbox on/off): each is a form.
                yield from (state for state in entry.values() if isinstance(state, pikepdf.Stream))


def _page_image_pixels(page: pikepdf.Page) -> tuple[int, int]:
    """The pixels of the images a page draws, and of all that rendering it
    decodes: those, their soft masks, and the images in its annotations."""
    visited: set[tuple[int, int] | int] = set()
    drawn = list(_drawn_images(page, page.obj.get("/Resources"), visited=visited))
    annotated = [
        image
        for form in _annotation_appearances(page)
        for image in _drawn_images(form, form.get("/Resources"), visited=visited)
    ]
    masks = {
        _object_key(mask): mask
        for image in (*drawn, *annotated)
        if isinstance(mask := image.get("/SMask"), pikepdf.Stream)
        and _object_key(mask) not in visited
    }
    shown = sum(map(_image_pixels, drawn))
    return shown, shown + sum(map(_image_pixels, (*annotated, *masks.values())))


def _flate_layers(stream: pikepdf.Stream) -> int:
    """How many times a stream is Flate-compressed, one inside the other."""
    filters = stream.get("/Filter")
    named = list(filters) if isinstance(filters, pikepdf.Array) else [filters]
    return len(list(takewhile(lambda name: name in (pikepdf.Name("/FlateDecode"), pikepdf.Name("/Fl")), named)))


def _inflated(chunks: Iterable[bytes]) -> Iterator[bytes]:
    """What Flate data decodes to, a megabyte at a time: counting a stream must
    not itself hold all of it in memory."""
    decoder = zlib.decompressobj()
    for pending in chunks:
        # Bytes can be left after the end of the data, which are not part of it.
        while pending and not decoder.eof:
            try:
                decoded = decoder.decompress(pending, DECODE_CHUNK_BYTES)
            except zlib.error:
                # A damaged stream is not a bomb; the tools that read it repair or skip it.
                return
            pending = decoder.unconsumed_tail
            yield decoded


def _decoded_size(stream: pikepdf.Stream, layers: int, cap: int) -> int:
    """How many bytes a Flate stream decodes to, counting no further than just
    past the cap."""
    decoded: Iterable[bytes] = [stream.read_raw_bytes()]
    for _ in range(layers):
        decoded = _inflated(decoded)
    size = 0
    for chunk in decoded:
        size += len(chunk)
        if size > cap:
            break
    return size


@dataclass(frozen=True)
class StreamWorkload:
    objects: int
    largest_decoded_bytes: int
    total_decoded_bytes: int


NOT_READABLE = (
    "The app can't read this file as a PDF. It may be damaged, or only part of it may have been "
    "downloaded. Download it again, or save a new copy, then upload that."
)


@contextmanager
def _opened(path: Path) -> Iterator[pikepdf.Pdf]:
    try:
        with pikepdf.open(str(path)) as pdf:
            yield pdf
    except pikepdf.PasswordError as exc:
        raise PdfUploadPreflightError(
            "This PDF needs a password to open. Save a copy that has no password, "
            "then upload the copy.",
            status_code=400,
        ) from exc
    except pikepdf.PdfError as exc:
        raise PdfUploadPreflightError(NOT_READABLE, status_code=400) from exc


def _check_its_pages_are_the_document(path: Path) -> None:
    """Refuse a file whose pages can't be shown, or only stand in for what it holds."""
    try:
        with PDFIUM_LOCK, closing(pdfium.PdfDocument(path)) as shown:
            page_count = len(shown)
    except pdfium.PdfiumError as exc:
        # pikepdf repairs files that PDFium does not open, but every step needs both.
        raise PdfUploadPreflightError(NOT_READABLE, status_code=400) from exc
    with _opened(path) as pdf:
        if len(pdf.pages) != page_count:
            # The start of a PDF made for the web says how many pages it has.
            # Repairing one that is cut off finds only those that arrived.
            raise PdfUploadPreflightError(NOT_READABLE, status_code=400)
        if "/Collection" in pdf.Root and len(pdf.attachments):
            raise PdfUploadPreflightError(
                "This PDF is a portfolio: a folder with other files in it. Save the PDFs from "
                "inside it, and upload each one.",
                status_code=400,
            )
        if pdf.Root.get("/NeedsRendering") is True:
            raise PdfUploadPreflightError(
                "This is a form that only Adobe's software can show (an XFA form), so the app can't "
                "read it. Open it in Acrobat, print it to a new PDF, and upload that.",
                status_code=400,
            )


# Four colors of 16 bits, the most PDF images commonly hold.
MAX_BYTES_PER_PIXEL = 8


def inspect_stream_workload(
    path: Path, *, stream_cap: int, total_cap: int, image_pixel_cap: int
) -> StreamWorkload:
    """Object count and decoded size of the Flate streams.

    A few kilobytes of Flate can expand to gigabytes, so each is decoded
    incrementally and counting stops at the caps. The pixel limits bound what
    an image needs; only what one holds beyond that counts here, since the
    name of image can be given to any stream.
    """
    with _opened(path) as pdf:
        objects = len(pdf.objects)
        largest = 0
        total = 0
        for obj in pdf.objects:
            if total > total_cap:
                break
            if not isinstance(obj, pikepdf.Stream) or not (layers := _flate_layers(obj)):
                continue
            needed = 0
            if obj.get("/Subtype") == pikepdf.Name("/Image"):
                needed = min(_image_pixels(obj), image_pixel_cap) * MAX_BYTES_PER_PIXEL
            size = max(0, _decoded_size(obj, layers, stream_cap + needed) - needed)
            largest = max(largest, size)
            total += size
    return StreamWorkload(objects, largest, total)


def inspect_pdf_upload(path: Path, *, settings: Any) -> PdfUploadPreflightReport:
    dpi = _setting_int(settings, "upload_preflight_render_dpi", 300)

    with _opened(path) as pdf:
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
        max_workload_image_pixels = 0
        total_workload_image_pixels = 0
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
            page_image_pixels, workload_pixels = _page_image_pixels(page)
            total_image_pixels += page_image_pixels
            max_image_pixels = max(max_image_pixels, page_image_pixels)
            if page_image_pixels >= image_heavy_page_min_pixels:
                image_heavy_pages += 1
            total_workload_image_pixels += workload_pixels
            max_workload_image_pixels = max(max_workload_image_pixels, workload_pixels)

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
        max_workload_image_pixels=max_workload_image_pixels,
        total_workload_image_pixels=total_workload_image_pixels,
    )


def _too_large(
    reasons: list[str], report: PdfUploadPreflightReport | None = None
) -> PdfUploadPreflightError:
    return PdfUploadPreflightError(
        "This PDF is too large, or its images are, for the app to work on: "
        + "; ".join(reasons)
        + ". Split it into parts, or save it with smaller images, then upload it again. "
        "The CUNY AI Lab can also help.",
        report=report,
    )


def preflight_pdf_upload(path: Path, *, settings: Any) -> PdfUploadPreflightReport:
    max_objects = _setting_int(settings, "max_upload_objects", 1_000_000)
    stream_cap = _setting_int(settings, "max_upload_decoded_stream_bytes", 256 * 1024 * 1024)
    total_cap = _setting_int(settings, "max_upload_decoded_total_bytes", 2 * 1024 * 1024 * 1024)
    max_image_pixels = _setting_int(settings, "max_upload_image_pixels", 75_000_000)
    streams = inspect_stream_workload(
        path, stream_cap=stream_cap, total_cap=total_cap, image_pixel_cap=max_image_pixels
    )
    reasons: list[str] = []
    if streams.objects > max_objects:
        reasons.append(f"{streams.objects:,} objects exceeds the {max_objects:,}-object limit")
    if streams.largest_decoded_bytes > stream_cap:
        reasons.append(
            f"a compressed stream expands past the {stream_cap // (1024 * 1024)} MB limit"
        )
    elif streams.total_decoded_bytes > total_cap:
        reasons.append(
            f"its compressed streams expand past the {total_cap // (1024 * 1024)} MB limit"
        )
    # Before its pages are read, which expands their content.
    if reasons:
        raise _too_large(reasons)
    _check_its_pages_are_the_document(path)
    report = inspect_pdf_upload(path, settings=settings)

    max_pages = _setting_int(settings, "max_upload_pages", 300)
    max_page_render_pixels = _setting_int(settings, "max_upload_page_render_pixels", 75_000_000)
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

    max_workload = max(report.max_image_pixels, report.max_workload_image_pixels)
    total_workload = max(report.total_image_pixels, report.total_workload_image_pixels)

    if report.page_count > max_pages:
        raise PdfUploadPreflightError(
            f"This PDF has {report.page_count} pages. The limit is {max_pages}. "
            "Split it into parts and upload each one.",
            report=report,
        )
    if report.max_page_render_pixels > max_page_render_pixels:
        reasons.append(
            f"the largest page would render at {_megapixels(report.max_page_render_pixels)}, "
            f"above the {_megapixels(max_page_render_pixels)} limit"
        )
    if max_workload > max_image_pixels:
        reasons.append(
            f"the largest page embeds {_megapixels(max_workload)} of image data, "
            f"above the {_megapixels(max_image_pixels)} limit"
        )
    if total_workload > max_total_image_pixels:
        reasons.append(
            f"embedded image data totals {_megapixels(total_workload)}, "
            f"above the {_megapixels(max_total_image_pixels)} limit"
        )
    if report.image_heavy_pages > max_image_heavy_pages:
        reasons.append(
            f"{report.image_heavy_pages} pages are large images, above the "
            f"{max_image_heavy_pages}-page limit"
        )
    if (
        report.is_ocr_scan_like
        and report.total_image_pixels > max_ocr_scan_total_image_pixels
    ):
        reasons.append(
            f"its scanned pages hold {_megapixels(report.total_image_pixels)} of images, "
            f"above the {_megapixels(max_ocr_scan_total_image_pixels)} limit"
        )
    if (
        report.is_ocr_scan_like
        and report.image_heavy_pages > max_ocr_scan_image_heavy_pages
    ):
        reasons.append(
            f"{report.image_heavy_pages} of its pages are large scans, above the "
            f"{max_ocr_scan_image_heavy_pages}-page limit"
        )

    if reasons:
        raise _too_large(reasons, report=report)

    return report
