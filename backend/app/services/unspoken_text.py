"""Visible page text that a screen reader never speaks.

A listener can't tell that a line was left out, and a model looking at the page
often doesn't notice either. This reads both sides from the file: the words
pdfium finds on each page, and the marked content the structure tree can reach.
Words in neither the tree nor a described figure are unspoken.

Page numbers, and lines unspoken on three or more pages (running headers and
footers), are expected. Everything else needs a decision.
"""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from app.pipeline.pdfium_text import Box, PdfiumText
from app.services.coverage_geometry import figure_boxes_for_coverage
from app.services.structure_text import screen_reader_coverage_text

RUNNING_PAGES = 3
_PAGE_NUMBER = re.compile(
    r"\W*(?:page|p\.?|seite|s\.|página|pág\.?|side)?\s*(?:\d{1,4}|[ivxlc]{1,7})"
    r"(?:\s*(?:/|of|von|de|af)\s*\d{1,4})?\W*",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class UnspokenLine:
    page: int
    text: str
    bbox: dict[str, float]
    # "page_number" and "running" lines are expected; "unexplained" ones are not.
    kind: str


def line_key(text: str) -> str:
    """The same line on another page, whatever number it carries there."""
    folded = unicodedata.normalize("NFKC", text).casefold().replace("\u00ad", "")
    return re.sub(r"\d+", "#", " ".join(folded.split()))


def _same_line(previous: Box, box: Box) -> bool:
    height = min(previous[3] - previous[1], box[3] - box[1])
    overlap = min(previous[3], box[3]) - max(previous[1], box[1])
    gap = box[0] - previous[2]
    tallest = max(previous[3] - previous[1], box[3] - box[1])
    return overlap > 0.4 * height and -tallest <= gap <= 4 * tallest


def _lines(words: list[tuple[str, Box]]) -> list[tuple[str, Box]]:
    lines: list[tuple[list[str], Box]] = []
    previous: Box | None = None
    for text, box in words:
        if not any(char.isalnum() for char in text):
            continue
        if previous is not None and _same_line(previous, box):
            parts, joined = lines[-1]
            parts.append(text)
            lines[-1] = (
                parts,
                (min(joined[0], box[0]), min(joined[1], box[1]), max(joined[2], box[2]), max(joined[3], box[3])),
            )
        else:
            lines.append(([text], box))
        previous = box
    return [(" ".join(parts), box) for parts, box in lines]


def find_unspoken_text(pdf_path: Path) -> list[list[UnspokenLine]]:
    """Each page's unspoken lines, in the order the page draws them."""
    _, _, in_figures, marked = screen_reader_coverage_text(pdf_path)
    found: list[list[tuple[str, Box, bool]]] = []
    with PdfiumText(pdf_path) as raw:
        figure_boxes = figure_boxes_for_coverage(pdf_path, raw)
        for number in range(len(raw.document)):
            with closing(raw.document[number]) as page:
                height = page.get_size()[1]
            excluded = raw.duplicate_indices(number, preferred_indices=marked[number])
            off_page, in_pictures = raw.spatial_exclusions(number, figure_boxes[number])
            excluded |= off_page | in_pictures | in_figures[number] | marked[number]
            lines = []
            for text, box in _lines(raw.words(number, excluded_indices=excluded)):
                middle = (box[1] + box[3]) / 2
                margin = middle <= 0.12 * height or middle >= 0.88 * height
                lines.append((text, box, margin and _PAGE_NUMBER.fullmatch(text.strip()) is not None))
            found.append(lines)
            # Do not keep every page's characters for a long document.
            raw.pages.pop(number, None)

    pages_with: dict[str, set[int]] = defaultdict(set)
    for number, lines in enumerate(found):
        for text, _, _ in lines:
            pages_with[line_key(text)].add(number)
    return [
        [
            UnspokenLine(
                page=number,
                text=text,
                bbox={"l": box[0], "b": box[1], "r": box[2], "t": box[3]},
                kind=(
                    "page_number"
                    if page_number
                    else "running"
                    if len(pages_with[line_key(text)]) >= RUNNING_PAGES
                    else "unexplained"
                ),
            )
            for text, box, page_number in lines
        ]
        for number, lines in enumerate(found)
    ]
