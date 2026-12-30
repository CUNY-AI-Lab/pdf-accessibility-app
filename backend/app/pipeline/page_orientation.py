"""Pages whose text runs sideways, and Docling's reading of them upright.

Docling's layout and table models read each page image as it is displayed.
A table printed sideways on a portrait page (LaTeX's ``sidewaystable``, a
landscape table placed on a portrait report page) reaches TableFormer
sideways, and its grid comes back as nonsense: columns read as rows, a word
to a cell (docling-project/docling#1376, #2343). Docling's maintainers
suggest turning such pages upright before conversion; docling.rs does so
with an orientation probe and maps what it finds back to the displayed page
(docling.rs#937), and OCRmyPDF's ``--rotate-pages`` does the same for scans
whose text it recognizes sideways.

Here the evidence is the glyphs the page draws: a page where a strict
majority of its visible glyphs run in one direction other than the displayed
one is sideways. A glyph's direction is its drawn geometry, so it counts even
when its font maps it to no Unicode. Invisible text does not count: it is an
OCR layer, whose direction is the OCR engine's own guess wherever it could
not tell the page's orientation (Tesseract reads text it finds running
sideways on a page it was not told to turn, sometimes upside down). Docling
converts a copy whose /Rotate shows that text upright, and the boxes it
returns move back into the displayed page's frame (see page_frame). The copy
is only Docling's input; the document keeps its /Rotate. The OCR step turns
the pages it reads on the same evidence (see ocr.run_ocr).
"""

from __future__ import annotations

import ctypes
import dataclasses
import logging
import math
import re
import subprocess
import tempfile
from collections import Counter
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path

import pikepdf
import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c

from app.pipeline.page_frame import Box, PageFrame
from app.pipeline.subprocess_utils import run_bounded
from app.services.runtime_paths import resolve_binary

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SidewaysPage:
    shown: PageFrame  # the page as the document displays it
    upright: PageFrame  # the page as Docling reads it, its text upright

    def to_shown(self, box: Box) -> Box:
        """A box in Docling's frame of the upright copy, in its frame of the
        page as shown; other keys are kept."""
        return self.shown.to_docling(self.upright.to_user_space(box))


# Text render modes that paint nothing (ISO 32000-1, 9.3.6).
INVISIBLE_MODES = {
    pdfium_c.FPDF_TEXTRENDERMODE_INVISIBLE,
    pdfium_c.FPDF_TEXTRENDERMODE_CLIP,
}


def text_turns(page: pdfium.PdfPage, *, invisible: bool = False) -> Counter[int]:
    """How many of the page's visible glyphs (or, with ``invisible``, of its
    invisible ones) run each number of quarter turns counterclockwise, from
    each glyph's matrix in user space (as MeasuredGlyph.turn). Spaces and
    characters pdfium inferred do not count."""
    text_page = page.get_textpage()
    try:
        turns: Counter[int] = Counter()
        matrix = pdfium_c.FS_MATRIX()
        for index in range(text_page.count_chars()):
            code = pdfium_c.FPDFText_GetUnicode(text_page, index)
            text_object = pdfium_c.FPDFText_GetTextObject(text_page, index)
            if (
                chr(code).isspace()
                or pdfium_c.FPDFText_IsGenerated(text_page, index) == 1
                or not text_object
                or (pdfium_c.FPDFTextObj_GetTextRenderMode(text_object) in INVISIBLE_MODES)
                != invisible
                or not pdfium_c.FPDFText_GetMatrix(text_page, index, ctypes.byref(matrix))
            ):
                continue
            turns[round(math.atan2(matrix.b, matrix.a) / (math.pi / 2)) % 4] += 1
        return turns
    finally:
        text_page.close()


@dataclass(frozen=True)
class Print:
    rotation: int  # the /Rotate that shows the page's print upright
    script: str  # by Tesseract's name for it


def detect_print(page: pdfium.PdfPage) -> Print | None:
    """Tesseract's best guess at which way the page's print runs and in what
    script, or None if the page has too little print to tell. OCRmyPDF turns a
    page only where that guess is very sure, but it is enough to say whether an
    OCR layer follows the print. Old Latin type is often taken for Cyrillic."""
    tesseract = resolve_binary("tesseract")
    if tesseract is None:
        return None
    with tempfile.TemporaryDirectory(prefix="orientation-") as directory:
        image = Path(directory) / "page.png"
        # Tesseract tells orientation from letters about as large as in a
        # letter page scanned at 200 dpi.
        page.render(scale=2200 / max(page.get_size()), grayscale=True).to_pil().save(image)
        try:
            found = run_bounded(
                [tesseract, str(image), "-", "--psm", "0"],
                timeout=60, capture_output=True, text=True,
            )
        except (OSError, subprocess.TimeoutExpired):
            logger.warning("Could not detect a page's orientation", exc_info=True)
            return None
    told = dict(re.findall(r"^(Rotate|Script): (\w+)$", found.stdout, re.MULTILINE))
    if len(told) < 2:
        return None
    return Print((PageFrame.of(page).rotation + int(told["Rotate"])) % 360, told["Script"])


def rotation_to_read_again(page: pdfium.PdfPage) -> int | None:
    """The /Rotate to read the page again at, if its only text is an invisible
    OCR layer that runs sideways to the page as shown (a strict majority of
    it) and not the way the page is printed. An engine that read the page
    sideways recognized symbols, not words. A table or chart printed sideways,
    whose layer follows it, was read right."""
    turns = text_turns(page, invisible=True)
    if not turns:
        return None
    turn, count = turns.most_common(1)[0]
    if count * 2 <= turns.total() or turn * 90 == PageFrame.of(page).rotation or text_turns(page):
        return None
    printed = detect_print(page)
    return None if printed is None or printed.rotation == turn * 90 else printed.rotation


def sideways_pages(pdf_path: Path, only: Collection[int] | None = None) -> dict[int, SidewaysPage]:
    """Each page, by index (of ``only``, when given), where a strict majority
    of the visible glyphs run one way other than upright as shown, with the
    frame that shows them upright. A file pdfium cannot read has none."""
    pages: dict[int, SidewaysPage] = {}
    try:
        document = pdfium.PdfDocument(str(pdf_path))
    except (pdfium.PdfiumError, OSError):
        logger.warning("Could not read %s to find sideways pages", pdf_path.name, exc_info=True)
        return pages
    try:
        for index, page in enumerate(document):
            if only is not None and index not in only:
                page.close()
                continue
            try:
                turns = text_turns(page)
                if not turns:
                    continue
                turn, count = turns.most_common(1)[0]
                shown = PageFrame.of(page)
                if count * 2 > turns.total() and turn * 90 != shown.rotation:
                    pages[index] = SidewaysPage(
                        shown, dataclasses.replace(shown, rotation=turn * 90)
                    )
            finally:
                page.close()
    finally:
        document.close()
    return pages


def turned_copy(pdf_path: Path, directory: Path, rotations: Mapping[int, int]) -> Path:
    """A copy of ``pdf_path`` in ``directory``, under the same name, whose pages
    (0-based) in ``rotations`` have that /Rotate, or the file itself if the
    copy cannot be written."""
    copy = directory / pdf_path.name
    try:
        directory.mkdir(parents=True, exist_ok=True)
        with pikepdf.open(pdf_path) as pdf:
            for index, rotation in rotations.items():
                pdf.pages[index].Rotate = rotation
            pdf.save(copy)
    except (pikepdf.PdfError, OSError):
        logger.warning("Could not turn %s's sideways pages upright", pdf_path.name, exc_info=True)
        return pdf_path
    return copy


def upright_copy(
    pdf_path: Path, directory: Path, only: Collection[int] | None = None
) -> tuple[Path, dict[int, SidewaysPage]]:
    """The file to read ``pdf_path`` from, and its sideways pages (of
    ``only``, when given): the file itself when none is, else a copy in
    ``directory``, under the same name, whose sideways pages are shown
    upright. A copy that cannot be written leaves the file itself."""
    pages = sideways_pages(pdf_path, only)
    if not pages:
        return pdf_path, {}
    copy = turned_copy(
        pdf_path, directory, {index: page.upright.rotation for index, page in pages.items()}
    )
    if copy == pdf_path:
        return pdf_path, {}
    logger.info(
        "Turned %d sideways page(s) of %s upright: %s",
        len(pages),
        pdf_path.name,
        sorted(index + 1 for index in pages),
    )
    return copy, pages


def elements_to_shown(elements: list[dict], pages: dict[int, SidewaysPage]) -> None:
    """Move the boxes of elements Docling found on sideways pages (their
    boxes, extra boxes, and table cells' boxes) into the frame of the page
    as shown, in place."""
    for element in elements:
        index = element.get("page")
        if not isinstance(index, int) or (page := pages.get(index)) is None:
            continue
        for owner in [element, *(element.get("cells") or [])]:
            if isinstance(owner, dict) and isinstance(owner.get("bbox"), dict):
                owner["bbox"] = page.to_shown(owner["bbox"])
        if element.get("extra_bboxes"):
            element["extra_bboxes"] = [page.to_shown(box) for box in element["extra_bboxes"]]
