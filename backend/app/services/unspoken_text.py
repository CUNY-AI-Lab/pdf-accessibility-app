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
    r"\W*(?:page|p\.?|seite|s\.|página|pág\.?|side)?\s*"
    r"(?:\d{1,4}|(?=[ivxlc])c{0,3}(?:xc|xl|l?x{0,3})(?:ix|iv|v?i{0,3}))"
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
    return _beside(one, other) and other["l"] >= (one["l"] + one["r"]) / 2


def _beside(one: dict[str, float], other: dict[str, float]) -> bool:
    """Whether two upright boxes are on the same printed row."""
    height = min(one["t"] - one["b"], other["t"] - other["b"])
    return min(one["t"], other["t"]) - max(one["b"], other["b"]) > 0.5 * height


def in_rows(lines: list[UnspokenLine]) -> list[UnspokenLine]:
    """Lines in the order given, but with each that is printed between others of
    a row in its place there. A file can draw a few cells of a table late, or a
    little higher, and the row without them would read as if it had none."""
    rows: list[list[tuple[dict[str, float], UnspokenLine]]] = []
    for line in lines:
        box = _upright(line.bbox, line.turn)
        for row in reversed(rows):
            (first, begins), (last, _) = row[0], row[-1]
            if (begins.page, begins.turn) != (line.page, line.turn) or not first["r"] <= box["l"] <= box["r"] <= last["l"]:
                continue
            after = next(at for at, (other, _) in enumerate(row) if other["l"] >= box["r"])
            if row[after - 1][0]["r"] <= box["l"] and _beside(row[after - 1][0], box) and _beside(box, row[after][0]):
                row.insert(after, (box, line))
                break
        else:
            if rows and goes_on_from(line, rows[-1][-1][1]):
                rows[-1].append((box, line))
            else:
                rows.append([(box, line)])
    return [line for row in rows for _, line in row]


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
    """Each page's unspoken lines, in the order of ``in_rows``, given the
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
            found.append(in_rows(lines))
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
