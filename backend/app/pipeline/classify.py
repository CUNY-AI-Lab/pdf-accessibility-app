"""Step 1: Classify PDF as scanned, digital, or mixed."""

import asyncio
import logging
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

import pikepdf
import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c
from pdfminer.high_level import extract_pages
from pdfminer.layout import LTChar, LTContainer, LTImage

from app.pipeline.fonts.ocr import unmapped_type3_pages
from app.pipeline.language import detect_language
from app.pipeline.page_orientation import Print, detect_print, rotation_to_read_again
from app.pipeline.pdf_repair import pdfminer_readable
from app.pipeline.subprocess_utils import communicate_with_timeout, subprocess_process_group_kwargs
from app.services.pdf_preflight import (
    PdfUploadPreflightError,
    PdfUploadPreflightReport,
    inspect_pdf_upload,
    page_image_pixels_of,
)
from app.services.thread_work import to_thread

logger = logging.getLogger(__name__)

# The installed Tesseract language packs, by the script they read. Tesseract
# reads each word with every pack it is given and keeps the best, so a dense
# page takes minutes with all of them. Chinese characters, kana and Hangul
# share pages, and are taken for each other.
_LATIN_PACKS = ("eng", "spa", "fra", "deu", "pol", "hat", "ita", "por")
_EAST_ASIAN_PACKS = ("chi_sim", "chi_tra", "jpn", "kor")
_PACKS_BY_SCRIPT = {
    "Latin": _LATIN_PACKS,
    "Fraktur": _LATIN_PACKS,
    "Han": _EAST_ASIAN_PACKS,
    "Japanese": _EAST_ASIAN_PACKS,
    "Korean": _EAST_ASIAN_PACKS,
    "Cyrillic": ("rus",),
    "Arabic": ("ara",),
    "Hebrew": ("heb", "yid"),
    "Bengali": ("ben",),
    "Devanagari": ("hin",),
}
_ALL_PACKS = tuple(dict.fromkeys(pack for packs in _PACKS_BY_SCRIPT.values() for pack in packs))

# Text-based language detection sampling. We try progressively more pages
# before giving up and falling back to expensive multi-language probe-OCR.
# Tuples of (max_pages, max_chars) — stop as soon as lingua returns a hit.
_TEXT_DETECT_SAMPLE_TIERS = (
    (3, 3000),  # Fast path: first 3 pages (covers ~80% of docs).
    (10, 8000),  # Broader sample for mixed PDFs where text starts mid-doc.
)

# Hard timeouts protect the orchestrator from hanging on pathological PDFs.
# pdfminer has no internal timeout and can stall on malformed streams.
_TEXT_DETECT_TIMEOUT_SECONDS = 20.0
_PROBE_OCR_TIMEOUT_SECONDS = 90.0
# A page whose images cover this share of it while it carries fewer native
# characters than this has its text in the images (a pictured table, a scanned
# insert), so a born-digital document with such a page is OCR'd there, unless
# the page already carries an invisible OCR layer.
_IMAGE_TEXT_PAGE_COVERAGE = 0.25
_IMAGE_TEXT_PAGE_MAX_CHARS = 1500
# Pages with less image data than this are not inspected for image text.
_IMAGE_TEXT_PAGE_MIN_PIXELS = 250_000
# Outlined letters contain many painted paths/segments. A border, blank page,
# or a handful of diagram strokes is insufficient evidence for OCR.
_OUTLINE_PAGE_MIN_PATHS = 100
_OUTLINE_PAGE_MIN_SEGMENTS = 1000
_OCR_SCAN_IMAGE_HEAVY_RATIO = 0.75
_OCR_SCAN_TEXT_RATIO = 0.9
_OCR_SCAN_PREFLIGHT_SETTINGS = SimpleNamespace(
    upload_preflight_render_dpi=300,
    upload_image_heavy_page_min_pixels=4_000_000,
)


# Classifications whose text came, in whole or in part, from OCR: this app's
# OCR step for scanned and mixed documents, an earlier OCR for an ocr_scan.
OCR_TEXT_CLASSIFICATIONS = frozenset({"scanned", "mixed", "ocr_scan"})


@dataclass
class ClassificationResult:
    type: str  # "scanned", "digital", "mixed", "ocr_scan"
    confidence: float
    pages_with_text: int
    total_pages: int
    detected_language: str | None = field(default=None)
    image_heavy_pages: int = 0
    total_image_pixels: int = 0
    ocr_scan_like: bool = False
    # When some pages have their text in images, the 0-based pages to OCR
    # with --redo-ocr: those and the pages without text. Empty: OCR every page
    # without text.
    ocr_pages: list[int] = field(default_factory=list)
    # Vector-only pages need rasterization; skip/redo OCR ignores their ink.
    force_ocr_pages: list[int] = field(default_factory=list)
    # 0-based scanned pages whose earlier OCR layer was read sideways, with the
    # /Rotate that shows each one's print upright. They are read again on their
    # own (see ocr.read_again): the document can go on with those layers if
    # that fails.
    misread_pages: dict[int, int] = field(default_factory=dict)


def _vector_outline_pages(pdf_path: Path) -> list[int]:
    found = []
    with pdfium.PdfDocument(pdf_path) as document:
        for index, page in enumerate(document):
            text = page.get_textpage()
            try:
                if text.get_text_range().strip():
                    continue
            finally:
                text.close()
            paths = segments = 0
            large_image = False
            width, height = page.get_size()
            for obj in page.get_objects(max_depth=15):
                kind = pdfium_c.FPDFPageObj_GetType(obj.raw)
                if kind == pdfium_c.FPDF_PAGEOBJ_PATH:
                    paths += 1
                    segments += max(0, pdfium_c.FPDFPath_CountSegments(obj.raw))
                elif kind == pdfium_c.FPDF_PAGEOBJ_IMAGE:
                    left, bottom, right, top = obj.get_bounds()
                    if (right - left) * (top - bottom) >= width * height * _IMAGE_TEXT_PAGE_COVERAGE:
                        large_image = True
            if (not large_image and paths >= _OUTLINE_PAGE_MIN_PATHS
                    and segments >= _OUTLINE_PAGE_MIN_SEGMENTS):
                found.append(index)
    return found


def _page_has_text(page: pikepdf.Page) -> bool:
    """Look through invoked Forms too; a page's text need not be in its own stream."""
    from app.pipeline.fonts.encoding import _raw_text_bytes

    def has_text(content, resources, seen):
        if content.objgen in seen:
            return False
        seen = seen | {content.objgen}
        for instruction in pikepdf.parse_content_stream(content):
            op, args = str(instruction.operator), instruction.operands
            if op in {"Tj", "TJ", "'", '"'} and _raw_text_bytes(op, args).strip():
                return True
            if op == "Do" and args:
                child = resources.get("/XObject", {}).get(str(args[0]))
                if child is not None and child.get("/Subtype") == pikepdf.Name.Form:
                    if has_text(child, child.get("/Resources", resources), seen):
                        return True
        return False

    try:
        return has_text(page, page.get("/Resources", {}), set())
    except Exception as exc:
        logger.debug("Could not inspect page contents: %s", exc)
        return False


def _detect_language_from_text(pdf_path: Path, *misread: int) -> str | None:
    """Extract existing text and detect language with lingua.

    Samples progressively more pages to handle mixed PDFs where the first few
    pages are covers/blanks with no extractable text. Returns as soon as lingua
    is confident enough to classify a sample; falls through to probe-OCR only
    when every sample tier fails to produce a lingua-confident result. The text
    of ``misread`` pages (0-based) is no evidence of a language.
    """
    try:
        from pdfminer.high_level import extract_text as pdfminer_extract
    except ImportError as exc:
        logger.warning("pdfminer is not available for language detection: %s", exc)
        return None

    for max_pages, max_chars in _TEXT_DETECT_SAMPLE_TIERS:
        sample = [
            index for index in range(max_pages + len(misread)) if index not in misread
        ][:max_pages]
        try:
            text = pdfminer_extract(
                str(pdf_path),
                page_numbers=sample,
                maxpages=sample[-1] + 1,
            )
        except Exception as exc:
            logger.debug(
                "pdfminer text extraction failed for %s (tier=%s pages): %s",
                pdf_path.name,
                max_pages,
                exc,
            )
            return None

        if not text or not text.strip():
            continue

        detected = detect_language(text[:max_chars])
        if detected:
            return detected

    return None


async def _sample_pdf_language(path: Path, *misread: int) -> str | None:
    # A process gives cancellation and the classification deadline ownership of pdfminer.
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "app.pipeline.classify", str(path), *map(str, misread),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        **subprocess_process_group_kwargs(),
    )
    output, _ = await communicate_with_timeout(process, None)
    if process.returncode != 0:
        return None
    return output.decode("ascii", errors="ignore").strip() or None


def _image_text_pages(pdf_path: Path, candidates: list[int]) -> list[int]:
    """Of ``candidates`` (0-based), the pages whose images cover at least a
    quarter of the page while the page carries little native text and no
    invisible text. Invisible text is an earlier OCR layer, which OCRmyPDF's
    --redo-ocr would replace."""
    if not candidates:
        return []
    found = []
    document = pdfium.PdfDocument(pdf_path)
    with document, pdfminer_readable(pdf_path) as readable:
        for page_index, layout in zip(
            candidates, extract_pages(readable, page_numbers=candidates), strict=False
        ):
            page_area = max(layout.width * layout.height, 1.0)
            image_area = 0.0
            chars = 0
            stack = list(layout)
            while stack:
                item = stack.pop()
                if isinstance(item, LTChar):
                    chars += 1
                elif isinstance(item, LTImage):
                    width = min(item.x1, layout.x1) - max(item.x0, layout.x0)
                    height = min(item.y1, layout.y1) - max(item.y0, layout.y0)
                    image_area += max(width, 0.0) * max(height, 0.0)
                elif isinstance(item, LTContainer):
                    stack.extend(item)
            if (
                image_area / page_area >= _IMAGE_TEXT_PAGE_COVERAGE
                and chars < _IMAGE_TEXT_PAGE_MAX_CHARS
                and not _has_invisible_text(document[page_index])
            ):
                found.append(page_index)
    return found


def _misread_ocr_layer_pages(pdf_path: Path, candidates: list[int]) -> dict[int, int]:
    """Of ``candidates`` (0-based), the scanned pages whose earlier OCR layer
    was read sideways, with the /Rotate that shows each one's print upright."""
    if not candidates:
        return {}
    with pdfium.PdfDocument(pdf_path) as document:
        rotations = {index: rotation_to_read_again(document[index]) for index in candidates}
    return {index: rotation for index, rotation in rotations.items() if rotation is not None}


def _has_invisible_text(page: pdfium.PdfPage) -> bool:
    return any(
        pdfium_c.FPDFPageObj_GetType(page_object.raw) == pdfium_c.FPDF_PAGEOBJ_TEXT
        and pdfium_c.FPDFTextObj_GetTextRenderMode(page_object.raw)
        == pdfium_c.FPDF_TEXTRENDERMODE_INVISIBLE
        for page_object in page.get_objects(max_depth=15)
    )


def _inspect_workload(pdf_path: Path) -> PdfUploadPreflightReport | None:
    try:
        return inspect_pdf_upload(pdf_path, settings=_OCR_SCAN_PREFLIGHT_SETTINGS)
    except PdfUploadPreflightError:
        return None


def _is_ocr_scan_with_text(
    report: PdfUploadPreflightReport | None,
    *,
    pages_with_text: int,
    total_pages: int,
) -> bool:
    if report is None or total_pages <= 0:
        return False
    text_ratio = pages_with_text / total_pages
    image_heavy_ratio = report.image_heavy_pages / max(report.page_count, 1)
    return (
        report.is_ocr_scan_like
        and text_ratio >= _OCR_SCAN_TEXT_RATIO
        and image_heavy_ratio >= _OCR_SCAN_IMAGE_HEAVY_RATIO
    )


def _probe_packs(script: str | None) -> tuple[str, ...]:
    """The packs to find a page's language with. English is always among them:
    old Latin type is often taken for another script."""
    return tuple(dict.fromkeys(("eng", *_PACKS_BY_SCRIPT.get(script or "", _ALL_PACKS))))


async def _probe_ocr_detect(
    pdf_path: Path, page: int = 0, rotation: int | None = None
) -> str | None:
    """Probe-OCR a page, then detect the language from the OCR'd text.

    Extracts the first page from ``page`` (0-based) on with enough print to
    tell its script into a temp single-page PDF, runs OCRmyPDF with that
    script's language packs, then uses lingua to identify the dominant
    language. A page whose own text was misread comes with the ``rotation`` to
    read it at; it is read itself, and that text is not used.
    """
    try:
        from pdfminer.high_level import extract_text as pdfminer_extract

        from app.pipeline.ocr import run_ocr

        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir_path = Path(tmpdir)
            probe_input = tmpdir_path / "page1.pdf"
            probe_output = tmpdir_path / "page1_ocr.pdf"

            def _printed_in(index: int) -> tuple[Print | None, int]:
                with pdfium.PdfDocument(pdf_path) as document:
                    return detect_print(document[index]), len(document)

            # A blank page or a cover says nothing about the pages after it.
            printed, count = await to_thread(_printed_in, page)
            for later in range(page + 1, count if rotation is None else 0):
                if printed is not None:
                    break
                printed, _ = await to_thread(_printed_in, later)
                page = later if printed else page

            def _extract_page():
                with pikepdf.open(str(pdf_path)) as pdf:
                    probe_pdf = pikepdf.Pdf.new()
                    probe_pdf.pages.append(pdf.pages[page])
                    if rotation is not None:
                        probe_pdf.pages[0].Rotate = rotation
                    probe_pdf.save(str(probe_input))

            await to_thread(_extract_page)
            ocr_result = await run_ocr(
                probe_input,
                probe_output,
                language="+".join(_probe_packs(printed.script if printed else None)),
                mode="skip" if rotation is None else "force",
            )
            if not ocr_result.success:
                logger.debug("Probe OCR failed: %s", ocr_result.message)
                return None

            def _extract_and_detect():
                text = pdfminer_extract(str(ocr_result.output_path), maxpages=1)
                return detect_language(text[:3000]) if text else None

            return await to_thread(_extract_and_detect)
    except Exception as exc:
        logger.debug("Probe OCR language detection failed: %s", exc)
        return None


async def classify_pdf(pdf_path: Path) -> ClassificationResult:
    """Classify whether a PDF is scanned, digital, mixed, or an OCR'd scan."""

    def _classify_structure() -> ClassificationResult:
        with pikepdf.open(str(pdf_path)) as pdf:
            total = len(pdf.pages)
            if total == 0:
                return ClassificationResult(
                    type="digital", confidence=1.0, pages_with_text=0, total_pages=0
                )

            text_pages = [index for index, page in enumerate(pdf.pages) if _page_has_text(page)]
            pages_with_text = len(text_pages)
            ratio = pages_with_text / total
            workload = _inspect_workload(pdf_path)
            no_text_pages = sorted(set(range(total)) - set(text_pages))
            force_pages = sorted(set(_vector_outline_pages(pdf_path)) | set(unmapped_type3_pages(pdf_path)))
            # Pages that are pictures with no text at all (a scanned insert in
            # a born-digital document); the OCR step is the only one that
            # recognizes text, so the document is OCR'd there.
            image_only_pages = [
                index
                for index in no_text_pages
                if page_image_pixels_of(pdf.pages[index]) >= _IMAGE_TEXT_PAGE_MIN_PIXELS
            ]
            text_pages_with_images = [
                index
                for index in text_pages
                if page_image_pixels_of(pdf.pages[index]) >= _IMAGE_TEXT_PAGE_MIN_PIXELS
            ]
            image_text_pages = _image_text_pages(pdf_path, text_pages_with_images)
            misread_pages = _misread_ocr_layer_pages(pdf_path, text_pages_with_images)

            if ratio < 0.1:
                classification = "scanned"
                confidence = 1 - ratio
            elif not force_pages and _is_ocr_scan_with_text(
                workload,
                pages_with_text=pages_with_text,
                total_pages=total,
            ):
                classification = "ocr_scan"
                image_heavy_ratio = (
                    workload.image_heavy_pages / max(workload.page_count, 1) if workload else 0.0
                )
                confidence = min(1.0, max(0.75, (ratio + image_heavy_ratio) / 2))
            elif ratio > 0.9 and not image_text_pages and not image_only_pages and not force_pages:
                classification = "digital"
                confidence = ratio
            else:
                classification = "mixed"
                confidence = 0.5

            return ClassificationResult(
                type=classification,
                confidence=confidence,
                pages_with_text=pages_with_text,
                total_pages=total,
                image_heavy_pages=workload.image_heavy_pages if workload else 0,
                total_image_pixels=workload.total_image_pixels if workload else 0,
                ocr_scan_like=bool(workload and workload.is_ocr_scan_like),
                ocr_pages=(
                    sorted(set(no_text_pages) | set(image_text_pages) | set(force_pages))
                    if (classification == "mixed" and image_text_pages) or force_pages
                    else []
                ),
                force_ocr_pages=force_pages,
                misread_pages=misread_pages,
            )

    result = await to_thread(_classify_structure)

    # Try detecting language from existing text (digital/mixed) with a timeout.
    # pdfminer has no internal timeout and can stall on malformed streams.
    if result.pages_with_text > 0:
        try:
            detected = await asyncio.wait_for(
                _sample_pdf_language(pdf_path, *result.misread_pages),
                timeout=_TEXT_DETECT_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            logger.warning(
                "Text-based language detection timed out after %.0fs for %s",
                _TEXT_DETECT_TIMEOUT_SECONDS,
                pdf_path.name,
            )
            detected = None
        if detected:
            result.detected_language = detected

    logger.info(
        "Classified %s: %s (%d/%d pages with text, lang=%s)",
        pdf_path.name,
        result.type,
        result.pages_with_text,
        result.total_pages,
        result.detected_language,
    )

    # For scanned/mixed docs without detected language, probe-OCR page 1, or the
    # first page to be read again.
    if not result.detected_language and result.total_pages > 0:
        try:
            detected = await asyncio.wait_for(
                _probe_ocr_detect(pdf_path, *next(iter(result.misread_pages.items()), ())),
                timeout=_PROBE_OCR_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            logger.warning(
                "Probe-OCR language detection timed out after %.0fs for %s",
                _PROBE_OCR_TIMEOUT_SECONDS,
                pdf_path.name,
            )
            detected = None
        if detected:
            result.detected_language = detected
            logger.info("Probe OCR detected language for %s: %s", pdf_path.name, detected)

    return result


if __name__ == "__main__":
    print(_detect_language_from_text(Path(sys.argv[1]), *map(int, sys.argv[2:])) or "")
