"""A table as a model writes it out, with each of its words found on the page.

A model that sees a page can say what its tables are, as HTML. That says which
words share a cell. What a cell holds, and so what is spoken, is the file's own
text: every word written is matched to one drawn on the page, by the words
beside it and by the row and column the rest of the table puts it in.
"""

from __future__ import annotations

import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from html.parser import HTMLParser
from itertools import zip_longest
from statistics import median
from typing import Any

from scipy.optimize import linear_sum_assignment

Box = dict[str, float]
# The last two are how pdfium gives a hyphen at the end of a line.
_PLAIN = str.maketrans("\u2018\u2019\u201c\u201d\u2010\u2011\u2013\u2014\x02\ufffe", "''\"\"------")
MAX_SPAN = 200
# How many lines of text one agreeing neighbor, or one edge of a word that
# falls inside a word of the page, is worth when choosing between places.
NEIGHBOR = 3.0
ROUNDS = 8
# Where an item of a list begins in a cell's text as written, where the list
# ends, and where a paragraph begins and ends. Unicode keeps these for a
# program's own use.
_ITEM, _LIST_END, _PARAGRAPH, _PARAGRAPH_END = "\ufdd0", "\ufdd1", "\ufdd2", "\ufdd3"
# A piece of a cell that holds several: which of the cell's lists it is an item
# of, or None for a paragraph, and its number among the cell's pieces.
Item = tuple[int | None, int]


def squeezed(text: str) -> str:
    """Text to look for among the characters of a page."""
    plain = unicodedata.normalize("NFKC", text.translate(_PLAIN))
    return "".join(plain.lower().translate(_PLAIN).split())


@dataclass
class Glyph:
    """A character drawn on the page, and whether a space comes before it."""

    text: str
    box: Box
    spaced: bool = False

    @property
    def x(self) -> float:
        return (self.box["l"] + self.box["r"]) / 2

    @property
    def y(self) -> float:
        return (self.box["b"] + self.box["t"]) / 2


@dataclass
class Cell:
    row: int
    col: int
    row_span: int
    col_span: int
    text: str
    header: str | None = None
    # The list item or paragraph each word of the text is in, if any.
    items: list[Item | None] = field(default_factory=list)
    # What the page has for it: the characters, line by line, and as text.
    lines: list[list[Glyph]] = field(default_factory=list)
    spoken: str = ""
    # The same characters, line by line, for each of those pieces.
    listed: dict[Item, list[list[Glyph]]] = field(default_factory=dict)

    @property
    def glyphs(self) -> list[Glyph]:
        return [glyph for line in self.lines for glyph in line]


@dataclass
class Table:
    cells: list[Cell]
    num_rows: int
    num_cols: int
    # The rows at which each table begins, when several were written at once.
    starts: list[int] = field(default_factory=lambda: [0])


@dataclass
class Found:
    """Where the words went: those of the page that nobody wrote, inside the
    table and outside it, and those written that the page does not have."""

    unwritten: list[str] = field(default_factory=list)
    outside: list[list[Glyph]] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    share: float = 0.0


class _Reader(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[list[dict[str, Any]]] = []
        self.cell: dict[str, Any] | None = None
        self.starts: list[int] = []
        self.lists = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "table":
            if self.cell is not None:
                raise ValueError("A cell can't hold a table: write its words in the cell.")
            self.starts.append(len(self.rows))
        elif tag == "tr":
            self.cell = None
            self.rows.append([])
        elif tag in {"td", "th"}:
            if not self.rows:
                self.rows.append([])
            given = dict(attrs)

            def span(name: str) -> int:
                value = (given.get(name) or "").strip()
                return max(1, min(MAX_SPAN, int(value))) if value.isdigit() else 1

            self.cell = {
                "th": tag == "th",
                "scope": (given.get("scope") or "").lower(),
                "rows": span("rowspan"),
                "cols": span("colspan"),
                "text": "",
            }
            self.rows[-1].append(self.cell)
            self.lists = 0
        elif self.cell is not None and tag in {"ul", "ol"}:
            self.lists += 1
        elif self.cell is not None and tag == "li" and self.lists:
            self.cell["text"] += f" {_ITEM} "
        elif self.cell is not None and tag in {"p", "div"} and not self.lists:
            self.cell["text"] += f" {_PARAGRAPH} "
        elif self.cell is not None and tag in {"br", "p", "li", "div"}:
            self.cell["text"] += " "

    def handle_endtag(self, tag: str) -> None:
        if tag in {"td", "th", "tr", "table"}:
            self.cell = None
        elif self.cell is not None and tag in {"ul", "ol"} and self.lists:
            self.lists -= 1
            if not self.lists:
                self.cell["text"] += f" {_LIST_END} "
        elif self.cell is not None and tag in {"p", "div"} and not self.lists:
            self.cell["text"] += f" {_PARAGRAPH_END} "

    def handle_data(self, data: str) -> None:
        if self.cell is not None:
            self.cell["text"] += data


def _words_and_items(text: str) -> tuple[list[str], list[Item | None]]:
    """A cell's words as written, and the list item or paragraph each is in."""
    words: list[str] = []
    items: list[Item | None] = []
    item: Item | None = None
    lists = pieces = 0
    for word in text.split():
        if word in {_ITEM, _PARAGRAPH}:
            item = (lists if word == _ITEM else None, pieces)
            pieces += 1
        elif word in {_LIST_END, _PARAGRAPH_END}:
            lists += word == _LIST_END
            item = None
        else:
            words.append(word)
            items.append(item)
    if len(set(items)) == 1 and items[0] and items[0][0] is None:
        # One paragraph is the cell itself.
        return words, [None] * len(words)
    return words, items


def parse_table(html: str) -> Table:
    """The cells of an HTML table, each at its row and column, or of several
    tables, one below the other."""
    reader = _Reader()
    reader.feed(html)
    reader.close()
    rows, starts = [], [0]
    for r, row in enumerate(reader.rows):
        if r in reader.starts and len(rows) > starts[-1]:
            starts.append(len(rows))
        rows += [row] if row else []
    if not rows:
        raise ValueError("There are no rows in that: write <table>, with <tr>, <th> and <td>.")
    cells: list[Cell] = []
    taken: set[tuple[int, int]] = set()
    for r, row in enumerate(rows):
        all_headers = all(c["th"] or not c["text"].strip() for c in row) and any(c["th"] for c in row)
        col = 0
        for made in row:
            while (r, col) in taken:
                col += 1
            end = next((start for start in starts if start > r), len(rows))
            row_span = min(made["rows"], end - r)
            taken |= {(r + i, col + j) for i in range(row_span) for j in range(made["cols"])}
            header = None
            if made["th"]:
                by_row = made["scope"].startswith("row") or (
                    not made["scope"].startswith("col") and not all_headers
                )
                header = "row" if by_row else "column"
            words, items = _words_and_items(made["text"])
            cells.append(Cell(r, col, row_span, made["cols"], " ".join(words), header, items))
            col += made["cols"]
    return Table(cells, len(rows), 1 + max(col for _, col in taken), starts)


def _breaks_before(glyphs: list[Glyph], i: int) -> bool:
    """Whether a new word begins at a character."""
    if i == 0 or i >= len(glyphs) or glyphs[i].spaced:
        return True
    return _new_line(glyphs[i - 1], glyphs[i]) or (
        glyphs[i].box["l"] - glyphs[i - 1].box["r"]
        > 0.25 * (glyphs[i].box["t"] - glyphs[i].box["b"])
    )


def _new_line(before: Glyph, after: Glyph) -> bool:
    return not after.box["b"] <= before.y <= after.box["t"]


@dataclass
class _Place:
    """Characters of the page that read as one of the words written."""

    word: str
    start: int
    end: int
    x: float
    y: float
    cut: int


def _places(glyphs: list[Glyph], words: set[str]) -> list[_Place]:
    """The page's characters read as the words written: as many characters as
    possible, broken where the page breaks them, into as few words as possible."""
    text, owner = "", []
    for i, glyph in enumerate(glyphs):
        plain = squeezed(glyph.text)
        text += plain
        owner += [i] * len(plain)
    size = len(text)
    breaks = [
        i == 0 or (owner[i] != owner[i - 1] and _breaks_before(glyphs, owner[i])) for i in range(size)
    ] + [True]
    inside = [0] * (size + 1)
    for i in range(size):
        inside[i + 1] = inside[i] + breaks[i]
    lengths = sorted({len(word) for word in words})
    best: list[tuple[int, int, int]] = [(0, 0, 0)] * (size + 1)
    taken = [0] * size
    for i in range(size - 1, -1, -1):
        best[i] = best[i + 1]
        for length in lengths:
            end = i + length
            if end > size:
                break
            if text[i:end] not in words:
                continue
            cut = (not breaks[i]) + (not breaks[end]) + inside[end] - inside[i + 1]
            after = best[end]
            score = (after[0] + length, after[1] - cut, after[2] - 1)
            if score > best[i]:
                best[i], taken[i] = score, length
    found, i = [], 0
    while i < size:
        if not taken[i]:
            i += 1
            continue
        end = i + taken[i]
        first, last = owner[i], owner[end - 1]
        part = glyphs[first : last + 1]
        found.append(
            _Place(
                text[i:end],
                first,
                last + 1,
                sum(g.x for g in part) / len(part),
                part[0].y,
                (not breaks[i]) + (not breaks[end]),
            )
        )
        i = end
    return found


def _bands(count: int, marks: list[tuple[int, int, float]], low: float, high: float) -> list[float]:
    """The lines between ``count`` rows or columns, numbered along a scale.
    ``marks`` are words: the first and last one each is in, and where it is.
    Each line goes where it has the fewest words on the wrong side, halfway
    along if there is room; lines with the same room share it out."""
    marks = sorted(marks, key=lambda mark: mark[2])
    rooms: list[tuple[float, float]] = []
    for line in range(1, count):
        wrong = sum(1 for _, last, _ in marks if last < line)
        best, room = wrong, (low, marks[0][2] if marks else high)
        for i, (first, last, at) in enumerate(marks):
            wrong += (first >= line) - (last < line)
            if wrong < best:
                best, room = wrong, (at, marks[i + 1][2] if i + 1 < len(marks) else high)
            elif wrong == best and room[1] == at and not (first >= line or last < line):
                room = (room[0], marks[i + 1][2] if i + 1 < len(marks) else high)
        rooms.append(room)
    lines: list[float] = []
    i = 0
    while i < len(rooms):
        j = i
        while j < len(rooms) and rooms[j] == rooms[i]:
            j += 1
        start, end = rooms[i]
        lines += [start + (end - start) * (k + 1) / (j - i + 1) for k in range(j - i)]
        i = j
    return lines


def _outside(value: float, lines: list[float], first: int, last: int) -> float:
    """How far a place is from the rows or columns ``first`` to ``last``."""
    low = lines[first - 1] if first > 0 else float("-inf")
    high = lines[last] if last < len(lines) else float("inf")
    return max(low - value, value - high, 0.0)


class _Grid:
    """Where the rows and columns are, judging by the words placed so far."""

    def __init__(self, table: Table, glyphs: list[Glyph], placed: list[tuple[Cell, float, float]]):
        xs, ys = [g.x for g in glyphs], [-g.y for g in glyphs]
        self.unit = max(1.0, median(g.box["t"] - g.box["b"] for g in glyphs))
        self.rows = _bands(
            table.num_rows,
            [(c.row, c.row + c.row_span - 1, -y) for c, _, y in placed],
            min(ys), max(ys),
        )
        # A table in a script that runs leftward has its first column at the right.
        across = []
        for way in (1, -1):
            marks = [(c.col, c.col + c.col_span - 1, way * x) for c, x, _ in placed]
            ends = sorted((way * min(xs), way * max(xs)))
            lines = _bands(table.num_cols, marks, ends[0], ends[1])
            wrong = sum(_outside(at, lines, first, last) > 0 for first, last, at in marks)
            across.append((wrong, way == -1, lines))
        _, mirrored, self.cols = min(across, key=lambda option: option[:2])
        self.way = -1 if mirrored else 1

    def distance(self, cell: Cell, x: float, y: float) -> float:
        """How far a place is from a cell, in lines of text."""
        return (
            _outside(-y, self.rows, cell.row, cell.row + cell.row_span - 1)
            + _outside(self.way * x, self.cols, cell.col, cell.col + cell.col_span - 1)
        ) / self.unit


def _turned(glyphs: list[Glyph]) -> list[Glyph]:
    """The same characters with their text running across, for one drawn up or
    down the page."""
    steps = [
        (b.x - a.x, b.y - a.y) for a, b in zip(glyphs, glyphs[1:]) if not b.spaced
    ]
    upright = sum(abs(dx) >= abs(dy) for dx, dy in steps)
    if upright * 2 >= len(steps):
        return glyphs
    up = sum(dy > 0 for dx, dy in steps if abs(dy) > abs(dx)) * 2 >= len(steps) - upright
    turned = []
    for glyph in glyphs:
        box = glyph.box
        turned.append(
            Glyph(
                glyph.text,
                {"l": box["b"], "b": -box["r"], "r": box["t"], "t": -box["l"]}
                if up
                else {"l": -box["t"], "b": box["l"], "r": -box["b"], "t": box["r"]},
                glyph.spaced,
            )
        )
    return turned


def place_words(table: Table, drawn: list[Glyph]) -> Found:
    """Give each cell the characters of the page that are its words."""
    found = Found()
    glyphs = _turned(drawn)
    as_drawn = {id(glyph): own for glyph, own in zip(glyphs, drawn, strict=True)}
    # Each word written: its cell, its place there, and the cell's words.
    slots: list[tuple[Cell, int, list[str]]] = []
    as_written: list[str] = []
    slot_items: list[Item | None] = []
    for cell in table.cells:
        own = []
        for word, item in zip_longest(cell.text.split(), cell.items):
            if squeezed(word):
                own.append(word)
                slot_items.append(item)
        as_written += own
        words = [squeezed(word) for word in own]
        slots += [(cell, at, words) for at in range(len(words))]
    written = sum(len(words[at]) for _, at, words in slots)
    if not glyphs or not slots:
        return found
    places = _places(glyphs, {words[at] for _, at, words in slots})
    by_word: dict[str, tuple[list[int], list[int]]] = defaultdict(lambda: ([], []))
    for i, place in enumerate(places):
        by_word[place.word][0].append(i)
    for s, (_, at, words) in enumerate(slots):
        by_word[words[at]][1].append(s)

    def agreeing(i: int, s: int) -> int:
        """How many of the two words on either side are the same."""
        _, at, words = slots[s]
        same = 0
        for way in (-1, 1):
            for step in (way, 2 * way):
                if not (0 <= at + step < len(words) and 0 <= i + step < len(places)):
                    break
                if places[i + step].word != words[at + step]:
                    break
                same += 1
        return same

    beside = {
        (i, s): agreeing(i, s) for here, wanted in by_word.values() for i in here for s in wanted
    }
    chosen = {
        here[0]: wanted[0]
        for here, wanted in by_word.values()
        if len(here) == len(wanted) == 1
    }

    def grid() -> _Grid:
        return _Grid(table, glyphs, [(slots[s][0], places[i].x, places[i].y) for i, s in chosen.items()])

    for _ in range(ROUNDS):
        known, before = grid(), chosen
        chosen = {}
        for here, wanted in by_word.values():
            costs = [
                [
                    known.distance(slots[s][0], places[i].x, places[i].y)
                    - NEIGHBOR * beside[i, s]
                    + NEIGHBOR * places[i].cut
                    for s in wanted
                ]
                for i in here
            ]
            for i, s in zip(*linear_sum_assignment(costs)) if here else ():
                chosen[here[i]] = wanted[s]
        if chosen == before:
            break

    owner: list[Cell | None] = [None] * len(glyphs)
    within: dict[int, Item | None] = {}
    for i, s in chosen.items():
        for g in range(places[i].start, places[i].end):
            owner[g] = slots[s][0]
            within[g] = slot_items[s]
    matched = sum(len(places[i].word) for i in chosen)
    found.share = matched / written if written else 0.0
    used = set(chosen.values())
    missing = [(slots[s][0], word) for s, word in enumerate(as_written) if s not in used]
    _place_the_rest(table, glyphs, owner, grid(), found)
    found.outside = [[as_drawn[id(glyph)] for glyph in word] for word in found.outside]
    _list_the_rest(glyphs, owner, within)
    for i, cell in enumerate(owner):
        if cell is None:
            continue
        apart = i == 0 or owner[i - 1] is not cell
        if apart or _new_line(glyphs[i - 1], glyphs[i]):
            cell.lines.append([])
        if cell.spoken and (apart or _breaks_before(glyphs, i)):
            cell.spoken += " "
        cell.lines[-1].append(drawn[i])
        cell.spoken += drawn[i].text
        if (item := within.get(i)) is not None:
            listed = cell.listed.setdefault(item, [])
            if apart or within.get(i - 1) != item or _new_line(glyphs[i - 1], glyphs[i]):
                listed.append([])
            listed[-1].append(drawn[i])
    for cell, word in missing:
        # A word broken over two lines may be there with another hyphen.
        if _bare(word) not in _bare(cell.spoken):
            found.missing.append(word)
    return found


def _bare(text: str) -> str:
    return squeezed(text).replace("-", "")


def _place_the_rest(
    table: Table, glyphs: list[Glyph], owner: list[Cell | None], grid: _Grid, found: Found
) -> None:
    """Words of the page that nobody wrote. One between two words of a cell is
    that cell's, however it was spelled."""
    held = [g for g, cell in zip(glyphs, owner) if cell is not None]
    if not held:
        return
    edge = {
        "l": min(g.box["l"] for g in held) - grid.unit,
        "b": min(g.box["b"] for g in held) - 0.5 * grid.unit,
        "r": max(g.box["r"] for g in held) + grid.unit,
        "t": max(g.box["t"] for g in held) + 0.5 * grid.unit,
    }
    original = list(owner)
    start = 0
    while start < len(glyphs):
        if original[start] is not None:
            start += 1
            continue
        end = start + 1
        while end < len(glyphs) and original[end] is None and not _breaks_before(glyphs, end):
            end += 1
        part = glyphs[start:end]
        x, y = sum(g.x for g in part) / len(part), part[0].y
        before = next((c for c in reversed(original[:start]) if c is not None), None)
        after = next((c for c in original[end:] if c is not None), None)
        # The rest of a word that was only partly written.
        joined = (original[start - 1] if start and not _breaks_before(glyphs, start) else None) or (
            original[end] if end < len(glyphs) and not _breaks_before(glyphs, end) else None
        )
        cell = joined or (before if before is after else None)
        word = "".join(g.text for g in part)
        if cell is None:
            if not (edge["l"] <= x <= edge["r"] and edge["b"] <= y <= edge["t"]):
                found.outside.append(part)
                start = end
                continue
            cell = min(table.cells, key=lambda c: grid.distance(c, x, y))
            if any(char.isalnum() for char in word):
                found.unwritten.append(word)
        owner[start:end] = [cell] * (end - start)
        start = end


def _list_the_rest(
    glyphs: list[Glyph], owner: list[Cell | None], within: dict[int, Item | None]
) -> None:
    """Put what a cell has but nobody wrote in its pieces. An item's bullet is
    before its first word on the line; anything else goes with what it follows."""
    for i in range(len(glyphs) - 2, -1, -1):
        if i not in within and i + 1 in within and owner[i] is owner[i + 1] is not None:
            if not _new_line(glyphs[i], glyphs[i + 1]):
                within[i] = within[i + 1]
    for i in range(1, len(glyphs)):
        if i not in within and owner[i] is owner[i - 1] is not None:
            within[i] = within.get(i - 1)


def _around(glyphs: list[Glyph]) -> Box:
    return {
        "l": round(min(g.box["l"] for g in glyphs), 2),
        "b": round(min(g.box["b"] for g in glyphs), 2),
        "r": round(max(g.box["r"] for g in glyphs), 2),
        "t": round(max(g.box["t"] for g in glyphs), 2),
    }


def item_boxes(cell: Cell) -> list[dict[str, Any]]:
    """The items of a cell's lists and its paragraphs, whose list is None, each
    with a box for each of its lines."""
    return [
        {"list": number, "boxes": [_around(line) for line in lines]}
        for (number, _), lines in sorted(cell.listed.items(), key=lambda piece: piece[0][1])
    ]


def cell_boxes(cells: list[Cell]) -> list[list[Box]]:
    """One box for each cell's words, or one for each of its lines when a
    single box would take in another cell's."""
    boxes = []
    for cell in cells:
        whole = _around(cell.glyphs)
        crowded = any(
            whole["l"] < g.x < whole["r"] and whole["b"] < g.y < whole["t"]
            for other in cells
            if other is not cell
            for g in other.glyphs
        )
        if not crowded:
            boxes.append([whole])
            continue
        boxes.append([_around(line) for line in cell.lines])
    return boxes
