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
from collections.abc import Collection
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path

from app.pipeline.page_glyphs import _upright
from app.pipeline.pdfium_text import Box, PdfiumText
from app.services.coverage_geometry import figure_boxes_for_coverage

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
    # "page_number", "running" and "repeated_header" lines are expected;
    # "unexplained" ones are not.
    kind: str
    # How many quarter turns counterclockwise it runs (as MeasuredGlyph.turn).
    turn: int = 0


def line_key(text: str) -> str:
    """The same line on another page, whatever number it carries there."""
    folded = unicodedata.normalize("NFKC", text).casefold().replace("\u00ad", "")
    return re.sub(r"\d+", "#", " ".join(folded.split()))


def goes_on_from(line: UnspokenLine, before: UnspokenLine) -> bool:
    """Whether a line is printed further along the same row as the one before
    it, as the next cell of a table is."""
    if (line.page, line.turn) != (before.page, before.turn):
        return False
    one, other = (_upright(each.bbox, each.turn) for each in (before, line))
    height = min(one["t"] - one["b"], other["t"] - other["b"])
    overlap = min(one["t"], other["t"]) - max(one["b"], other["b"])
    return overlap > 0.5 * height and other["l"] >= (one["l"] + one["r"]) / 2


def _same_line(previous: Box, box: Box) -> bool:
    height = min(previous[3] - previous[1], box[3] - box[1])
    overlap = min(previous[3], box[3]) - max(previous[1], box[1])
    gap = box[0] - previous[2]
    tallest = max(previous[3] - previous[1], box[3] - box[1])
    return overlap > 0.4 * height and -tallest <= gap <= 4 * tallest


def _running(box: Box, turn: int) -> Box:
    """A word's box, turned so that it runs left to right."""
    upright = _upright(dict(zip("lbrt", box, strict=True)), turn)
    return upright["l"], upright["b"], upright["r"], upright["t"]


def _lines(words: list[tuple[str, Box, int]]) -> list[tuple[str, Box, int]]:
    lines: list[tuple[list[str], Box, int]] = []
    previous: tuple[Box, int] | None = None
    for text, box, turn in words:
        if not any(char.isalnum() for char in text):
            continue
        if (
            previous is not None and previous[1] == turn
            and _same_line(_running(*previous), _running(box, turn))
        ):
            parts, joined, _ = lines[-1]
            parts.append(text)
            lines[-1] = (
                parts,
                (min(joined[0], box[0]), min(joined[1], box[1]), max(joined[2], box[2]), max(joined[3], box[3])),
                turn,
            )
        else:
            lines.append(([text], box, turn))
        previous = box, turn
    return [(" ".join(parts), box, turn) for parts, box, turn in lines]


def words_by_page(pdf_path: Path) -> list[str]:
    """Every word the file has on each page, spoken or not."""
    found = []
    with PdfiumText(pdf_path) as raw:
        for number in range(len(raw.document)):
            found.append(" ".join(text for text, _ in raw.words(number)))
            raw.pages.pop(number, None)
    return found


def broken_words(pdf_path: Path) -> list[str]:
    """Every word the file breaks at the end of a line with a hyphen, once each
    (see PdfiumText.broken_words)."""
    found: dict[str, None] = {}
    with PdfiumText(pdf_path) as raw:
        for number in range(len(raw.document)):
            found |= dict.fromkeys(raw.broken_words(number))
            raw.pages.pop(number, None)
    return list(found)


def unspoken_lines(
    pdf_path: Path,
    in_figures: list[set[int]],
    marked: list[set[int]],
    only_pages: Collection[int] | None = None,
) -> list[list[UnspokenLine]]:
    """Each page's unspoken lines, in the order the page draws them, given the
    characters screen_reader_page_markdown found in figures and in tags. Those
    that repeat are for ``with_running_lines`` to mark, once every page is read."""
    found: list[list[UnspokenLine]] = []
    with PdfiumText(pdf_path) as raw:
        figure_boxes = figure_boxes_for_coverage(pdf_path, raw)
        for number in range(len(raw.document)):
            if only_pages is not None and number not in only_pages:
                found.append([])
                continue
            with closing(raw.document[number]) as page:
                height = page.get_size()[1]
            excluded = raw.duplicate_indices(number, preferred_indices=marked[number])
            off_page, in_pictures = raw.spatial_exclusions(number, figure_boxes[number])
            excluded |= off_page | in_pictures | in_figures[number] | marked[number]
            lines = []
            for text, box, turn in _lines(raw.turned_words(number, excluded_indices=excluded)):
                middle = (box[1] + box[3]) / 2
                margin = middle <= 0.12 * height or middle >= 0.88 * height
                is_number = margin and _PAGE_NUMBER.fullmatch(text.strip()) is not None
                lines.append(
                    UnspokenLine(
                        page=number,
                        text=text,
                        bbox={"l": box[0], "b": box[1], "r": box[2], "t": box[3]},
                        kind="page_number" if is_number else "unexplained",
                        turn=turn,
                    )
                )
            found.append(lines)
            # Do not keep every page's characters for a long document.
            raw.pages.pop(number, None)
    return found


def with_running_lines(found: list[list[UnspokenLine]]) -> list[list[UnspokenLine]]:
    """The same lines, those unspoken on several pages marked as running."""
    pages_with: dict[str, set[int]] = defaultdict(set)
    for lines in found:
        for line in lines:
            pages_with[line_key(line.text)].add(line.page)
    return [
        [
            replace(line, kind="running")
            if line.kind == "unexplained" and len(pages_with[line_key(line.text)]) >= RUNNING_PAGES
            else line
            for line in lines
        ]
        for lines in found
    ]
