"""A second reading of a scanned page, to tell lost text from OCR noise.

The words of a scan's text layer are one OCR engine's guess. Over a drawing,
handwriting, fax noise or a table printed sideways the guess is often not
words at all, and a page that is read aloud correctly then seems to have
lost most of its text. The page's picture settles it: Tesseract reads it
again, turned each way until the text runs upright, and only words it is
sure of count.
"""

from __future__ import annotations

import csv
import logging
import subprocess
import tempfile
from collections import Counter
from collections.abc import Callable, Iterator
from io import BytesIO
from pathlib import Path

import pypdfium2 as pdfium
from PIL import Image

from app.pipeline.page_orientation import text_turns
from app.pipeline.subprocess_utils import run_bounded
from app.services.pdf_preview import render_page_png_bytes
from app.services.runtime_paths import enriched_subprocess_env, resolve_binary

logger = logging.getLogger(__name__)

SURE = 80  # Tesseract's confidence in a word, out of 100
DPI = 200
MAX_WIDTH = 3400  # a page 17 inches wide
READ_SECONDS = 60


def draws_no_text(pdf_path: Path, page_index: int) -> bool:
    """Whether all the page's text is an invisible layer, as on a scan."""
    document = pdfium.PdfDocument(str(pdf_path))
    try:
        page = document[page_index]
        try:
            return not text_turns(page)
        finally:
            page.close()
    finally:
        document.close()


def sure_words(
    pdf_path: Path, page_index: int, language: str, split: Callable[[str], list[str]]
) -> Iterator[Counter[str]]:
    """The words Tesseract is sure of on the page as shown, then on the page
    turned each other way. Nothing when Tesseract can't read it."""
    binary = resolve_binary("tesseract")
    if binary is None:
        return
    png = render_page_png_bytes(pdf_path, page_index + 1, dpi=DPI, max_width=MAX_WIDTH)
    with tempfile.TemporaryDirectory(prefix="scan-reread-") as directory, Image.open(BytesIO(png)) as shown:
        for turn in (0, 90, 270, 180):
            picture = Path(directory) / f"{turn}.png"
            shown.rotate(turn, expand=True).save(picture)
            try:
                table = run_bounded(
                    [binary, str(picture), "stdout", "-l", language, "--dpi", str(DPI), "--psm", "3", "tsv"],
                    timeout=READ_SECONDS,
                    check=True,
                    capture_output=True,
                    env=enriched_subprocess_env(),
                ).stdout.decode("utf-8", "replace")
            except (subprocess.SubprocessError, OSError):
                logger.warning("Could not read page %d again", page_index + 1, exc_info=True)
                return
            rows = csv.DictReader(table.splitlines(), delimiter="\t", quoting=csv.QUOTE_NONE)
            yield Counter(
                word for row in rows if float(row["conf"]) >= SURE for word in split(row["text"] or "")
            )
