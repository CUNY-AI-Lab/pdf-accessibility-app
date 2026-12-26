"""A table as a model writes it out, with each of its words found on the page.

A model that sees a page can say what its tables are, as HTML. That says which
words share a cell. What a cell holds, and so what is spoken, is the file's own
text: every word written is matched to one drawn on the page, by the words
beside it and by the row and column the rest of the table puts it in.
"""

from __future__ import annotations

import re
import unicodedata
from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass, field, replace
from html.parser import HTMLParser
from itertools import zip_longest
from statistics import median
from typing import Any

from scipy.optimize import linear_sum_assignment

from app.pipeline.element_text import beside_leaders
from app.pipeline.tagger_layout_tables import MARKER

Box = dict[str, float]
# The last two are how pdfium gives a hyphen at the end of a line.
_PLAIN = str.maketrans("\u2018\u2019\u201c\u201d\u2010\u2011\u2013\u2014\x02\ufffe", "''\"\"------")
MAX_SPAN = 200
# How many lines of text one agreeing neighbor, or one edge of a word that
# falls inside a word of the page, is worth when choosing between places.
NEIGHBOR = 3.0
ROUNDS = 8
# In a cell's text as written, this and a number is where the words after it
# are. Unicode keeps the character for a program's own use.
_HERE = "\ufdd0"
# Where in a cell words are: the lists (L), items (LI), headings (H1 to H6),
# paragraphs (P), and tables printed inside it (Table) with their cells (TD)
# around them, outermost first, each with its number in the cell.
Place = tuple[tuple[str, int], ...]
# A run of a cell's words that are in one place, and its number in the cell.
Piece = tuple[int, Place]
# A form field in a cell, written as it is where a page is read.
_FIELD = re.compile(r"\[Field (\d+)[^\]]*\]")
_HEADINGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})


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
    # Which of the words drawn as shapes, or part of an image, it is a letter of.
    drawn: int | None = None
    # Whether it is silent, or other words are spoken for it, so nobody has to write it.
    replaced: bool = False
    silent: bool = False
    # The point it is drawn at (see page_glyphs.is_in_passage).
    at: tuple[float, float] | None = None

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
    # The piece of the cell each word of the text is in, when it has several.
    items: list[Piece | None] = field(default_factory=list)
    # The tables printed inside the cell, each as a table's own rows, columns
    # and cells, with the numbers those have in the places above.
    tables: list[dict[str, Any]] = field(default_factory=list)
    # Which of its lists are ordered, by the numbers they have in those places.
    ordered: frozenset[int] = frozenset()
    # Whether its first piece, or the table it begins with, is the rest of one
    # that began on the page before.
    goes_on: bool = False
    # The numbers of the form fields written in it.
    fields: tuple[int, ...] = ()
    # What the page has for it: the characters, line by line, and as text.
    lines: list[list[Glyph]] = field(default_factory=list)
    spoken: str = ""
    # The same characters for each of those pieces, line by line and as text.
    listed: dict[Piece, list[list[Glyph]]] = field(default_factory=dict)
    said: dict[Piece, str] = field(default_factory=dict)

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
    # Whether the first was written as the rest of one that began on the page
    # before, and its first row as the rest of a row.
    goes_on: bool = False
    row_goes_on: bool = False


@dataclass
class Found:
    """Where the words went: those of the page that nobody wrote, between the
    words of one cell, elsewhere inside the table and outside it, those written
    that the page does not have, and those written that are silent."""

    kept: list[str] = field(default_factory=list)
    silent: list[str] = field(default_factory=list)
    unwritten: list[str] = field(default_factory=list)
    outside: list[list[Glyph]] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    share: float = 0.0
    # Which of the words drawn as shapes, or part of an image, somebody wrote.
    drawn: set[int] = field(default_factory=set)
    # The elements made of those that nobody wrote.
    apart: list[dict[str, Any]] = field(default_factory=list)


class _Reader(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[list[dict[str, Any]]] = []
        self.cell: dict[str, Any] | None = None
        self.starts: list[int] = []
        # What the text being read is inside, in its cell.
        self.inside: list[tuple[str, int]] = []
        self.last_item: dict[int, int] = {}
        self.made = 0
        # Whether the first table was said to go on from the page before, and its first row.
        self.goes_on = self.row_goes_on = False

    def _open(self, role: str) -> None:
        # Only a list or an item of one, or a table's cell, can hold others.
        if self.inside and self.inside[-1][0] not in {"L", "LI", "Table", "TD"}:
            self.inside.pop()
        if role != "TD" and self.inside and self.inside[-1][0] == "Table":
            return
        if role != "LI" and self.inside and self.inside[-1][0] == "L":
            # What is straight inside a list goes in the item before it.
            self.inside.append(("LI", self.last_item.setdefault(self.inside[-1][1], self.made)))
            self.made += 1
        if role == "LI":
            self.last_item[self.inside[-1][1]] = self.made
        self.inside.append((role, self.made))
        self.made += 1

    def _close(self, roles: Collection[str]) -> bool:
        """End the innermost of these, and whatever is still open in it."""
        for at in reversed(range(len(self.inside))):
            if self.inside[at][0] in roles:
                del self.inside[at:]
                return True
            # What is outside a table is not ended from inside it.
            if self.inside[at][0] in {"Table", "TD"} and "Table" not in roles:
                break
        return False

    def _went_on(self, role: str) -> bool:
        """A closing tag without its opening one, after text that the cell
        begins with: a page break cut the cell, and the text is the rest of an
        item or paragraph of the page before."""
        # The first place is the cell itself, where its text begins.
        first = self.cell["text"].split()[1:2]
        if self.inside or not first or first[0].startswith(_HERE) or (role == "P" and len(self.cell["places"]) > 1):
            return False
        around = (("L", self.made), ("LI", self.made + 1)) if role == "LI" else ((role, self.made),)
        self.cell["goes_on"] = True
        self.cell["places"] = [(*around, *place) for place in self.cell["places"]]
        if role == "LI":
            self.inside, self.last_item[self.made] = [around[0]], self.made + 1
        self.made += len(around)
        return True

    def _inner_rows(self) -> list[list[dict[str, Any]]] | None:
        """The rows of the table inside the cell that is being read, if one is."""
        number = next((n for role, n in reversed(self.inside) if role == "Table"), None)
        return None if self.cell is None or number is None else self.cell["tables"][number]

    def _here(self) -> None:
        if self.cell is not None:
            self.cell["text"] += f" {_HERE}{len(self.cell['places'])} "
            self.cell["places"].append(tuple(self.inside))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        inner = self._inner_rows()
        # The rest of what the page before began is written as it is where a page is read.
        if "continued" in dict(attrs) and len(self.rows) < 2:
            if self.cell is None:
                self.goes_on |= tag in {"table", "tr"} and not self.rows
                self.row_goes_on |= tag == "tr" and not self.rows
            elif all(word.startswith(_HERE) for word in self.cell["text"].split()):
                self.cell["goes_on"] |= tag in {"li", "p", "table"}
                self.goes_on = self.row_goes_on = True
        if tag == "table" and self.cell is None:
            self.starts.append(len(self.rows))
        elif tag == "table":
            self._open("Table")
            if self.inside[-1][0] == "Table":
                self.cell["tables"].setdefault(self.inside[-1][1], [])
        elif tag == "tr" and inner is not None:
            self._close({"TD"})
            if "continued" in dict(attrs) and not inner:
                self.cell["cut_rows"].add(next(n for role, n in reversed(self.inside) if role == "Table"))
            inner.append([])
        elif tag == "tr":
            self.cell = None
            self.rows.append([])
        elif tag in {"td", "th"}:
            rows = self.rows if inner is None else inner
            if not rows:
                rows.append([])
            given = dict(attrs)

            def span(name: str) -> int:
                value = (given.get(name) or "").strip()
                return max(1, min(MAX_SPAN, int(value))) if value.isdigit() else 1

            made: dict[str, Any] = {
                "th": tag == "th",
                "scope": (given.get("scope") or "").lower(),
                "rows": span("rowspan"),
                "cols": span("colspan"),
            }
            rows[-1].append(made)
            if inner is None:
                self.cell = made | {
                    "text": "", "goes_on": False, "places": [], "tables": {}, "cut_rows": set(), "ordered": set(),
                }
                rows[-1][-1] = self.cell
                self.inside, self.last_item, self.made = [], {}, 0
            else:
                self._close({"TD"})
                made["number"] = self.made
                self._open("TD")
        elif self.cell is None:
            return
        elif tag in {"ul", "ol"}:
            self._open("L")
            if tag == "ol" and self.inside[-1][0] == "L":
                self.cell["ordered"].add(self.inside[-1][1])
        elif tag == "li":
            around = [at for at, (role, _) in enumerate(self.inside) if role in {"L", "TD"}]
            if around and self.inside[around[-1]][0] == "L":
                del self.inside[around[-1] + 1 :]
            else:
                self._open("L")
            self._open("LI")
        elif tag in {"p", "div"}:
            self._open("P")
        elif tag in _HEADINGS:
            self._open(tag.upper())
        elif tag == "br":
            self.cell["text"] += " "
            return
        else:
            return
        self._here()

    def handle_endtag(self, tag: str) -> None:
        roles: Collection[str] = ()
        if self._inner_rows() is not None and tag in {"td", "th", "tr", "table"}:
            roles = {"Table"} if tag == "table" else {"TD"}
        elif tag in {"td", "th", "tr", "table"}:
            self.cell = None
        elif tag in {"ul", "ol"}:
            roles = {"L"}
        elif tag == "li":
            roles = {"LI"}
        elif tag in {"p", "div"}:
            roles = {"P"}
        elif tag in _HEADINGS:
            roles = {tag.upper()}
        if self.cell is not None and (
            self._close(roles) or (tag in {"li", "p"} and self._went_on("LI" if tag == "li" else "P"))
        ):
            self._here()

    def handle_data(self, data: str) -> None:
        if self.cell is not None:
            self.cell["text"] += data


def _words_and_pieces(text: str, places: list[Place], goes_on: bool) -> tuple[list[str], list[Piece | None]]:
    """A cell's words as written, and the piece of it each is in. ``goes_on``
    is whether the first is the rest of one that began on the page before."""
    words: list[str] = []
    where: list[Place] = []
    here: Place = ()
    for word in text.split():
        if word.startswith(_HERE):
            here = places[int(word[1:])]
            here = here[:-1] if here and here[-1][0] == "L" else here
        else:
            words.append(word)
            where.append(here)
    # What each cell, list or item holds. One paragraph is the whole of it,
    # unless it began on the page before.
    held: dict[Place, set[tuple[str, int] | None]] = defaultdict(set)
    for place in where:
        for at in range(len(place) + 1):
            held[place[:at]].add(place[at] if at < len(place) else None)
    where = [
        place[:-1]
        if place and place[-1][0] == "P" and len(held[place[:-1]]) == 1 and not (goes_on and len(place) == 1)
        else place
        for place in where
    ]
    if not any(where):
        return words, [None] * len(words)
    pieces: list[Piece | None] = []
    number = 0
    for at, place in enumerate(where):
        number += at > 0 and place != where[at - 1]
        pieces.append((number, place))
    return words, pieces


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
    for made in (made for row in rows for made in row):
        made["fields"] = tuple(map(int, _FIELD.findall(made["text"])))
        made["text"] = _FIELD.sub(" ", made["text"])
        made["words"], made["pieces"] = _words_and_pieces(made["text"], made["places"], made["goes_on"])
    laid_out, num_cols = _laid_out(rows, starts)
    cells = [
        Cell(
            r, col, row_span, made["cols"], " ".join(made["words"]), header, made["pieces"],
            _inner_tables(made), frozenset(made["ordered"]), made["goes_on"], made["fields"],
        )
        for r, col, row_span, made, header in laid_out
    ]
    return Table(cells, len(rows), num_cols, starts, reader.goes_on, reader.row_goes_on)


def _inner_tables(cell: dict[str, Any]) -> list[dict[str, Any]]:
    """The tables written inside a cell, as a table of the page is kept."""
    spoken = {place for piece in cell["pieces"] if piece is not None for place in piece[1]}
    tables = []
    for number, rows in cell["tables"].items():
        if ("Table", number) not in spoken:
            continue
        for made in (made for row in rows for made in row):
            made["words"] = ("TD", made["number"]) in spoken
        rows = [row for row in rows if row]
        laid_out, num_cols = _laid_out(rows, [0])
        tables.append({
            "number": number, "num_rows": len(rows), "num_cols": num_cols, "row_continues": number in cell["cut_rows"],
            "cells": [
                {
                    "number": made["number"], "row": r, "col": col, "row_span": row_span, "col_span": made["cols"],
                    "is_header": header is not None, "row_header": header == "row", "column_header": header == "column",
                }
                for r, col, row_span, made, header in laid_out
            ],
        })
    return tables


def _laid_out(
    rows: list[list[dict[str, Any]]], starts: list[int]
) -> tuple[list[tuple[int, int, int, dict[str, Any], str | None]], int]:
    """Each cell with its row, column, rows spanned and what it is a header
    of, and how many columns there are."""
    laid_out = []
    taken: set[tuple[int, int]] = set()
    for r, row in enumerate(rows):
        all_headers = all(c["th"] or not c["words"] for c in row) and any(c["th"] for c in row)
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
            laid_out.append((r, col, row_span, made, header))
            col += made["cols"]
    return laid_out, 1 + max(col for _, col in taken)


def _breaks_before(glyphs: list[Glyph], i: int) -> bool:
    """Whether a new word begins at a character."""
    if i == 0 or i >= len(glyphs) or glyphs[i].spaced:
        return True
    return _new_line(glyphs[i - 1], glyphs[i]) or (
        glyphs[i].box["l"] - glyphs[i - 1].box["r"]
        > 0.25 * (glyphs[i].box["t"] - glyphs[i].box["b"])
    )


def words_held(glyphs: list[Glyph], held: Callable[[Glyph], bool]) -> list[Glyph]:
    """The characters of each word that is at least half held. A box can stop
    short of a word's last letter, or of the comma after it, or between the
    dots that lead to a page number and the number."""
    words: list[list[Glyph]] = []
    for i, glyph in enumerate(glyphs):
        if not i or _breaks_before(glyphs, i):
            words.append([])
        words[-1].append(glyph)
    kept: list[Glyph] = []
    for word in words:
        inside = [held(glyph) for glyph in word]
        for start, end in beside_leaders([glyph.text for glyph in word]):
            if 2 * sum(inside[start:end]) >= end - start:
                kept += word[start:end]
    return kept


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
        across = (
            {"l": box["b"], "b": -box["r"], "r": box["t"], "t": -box["l"]}
            if up
            else {"l": -box["t"], "b": box["l"], "r": -box["b"], "t": box["r"]}
        )
        turned.append(replace(glyph, box=across))
    return turned


def place_words(table: Table, drawn: list[Glyph], *, all_its_own: bool = False) -> Found:
    """Give each cell the characters of the page that are its words. When all
    of them are the table's own, none can be outside it."""
    found = Found()
    glyphs = _turned(drawn)
    as_drawn = {id(glyph): own for glyph, own in zip(glyphs, drawn, strict=True)}
    # Each word written: its cell, its place there, and the cell's words.
    slots: list[tuple[Cell, int, list[str]]] = []
    as_written: list[str] = []
    slot_items: list[Piece | None] = []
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
        """How many of the words on either side are the same, as far as they are."""
        _, at, words = slots[s]
        same = 0
        for way in (-1, 1):
            step = way
            while (
                0 <= at + step < len(words) and 0 <= i + step < len(places) and places[i + step].word == words[at + step]
            ):
                same += 1
                step += way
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
    within: dict[int, Piece | None] = {}
    for i, s in chosen.items():
        for g in range(places[i].start, places[i].end):
            owner[g] = slots[s][0]
            within[g] = slot_items[s]
            if (number := glyphs[g].drawn) is not None:
                found.drawn.add(number)
    matched = sum(len(places[i].word) for i in chosen)
    found.share = matched / written if written else 0.0
    used = set(chosen.values())
    missing = [(slots[s][0], word) for s, word in enumerate(as_written) if s not in used]
    for i in sorted(chosen):
        word = glyphs[places[i].start : places[i].end]
        if all(g.silent for g in word):
            found.silent.append("".join(g.text for g in word))
    first = _first_of_items(slots, slot_items)
    numbered = {places[i].start for i, s in chosen.items() if s in first}
    _place_the_rest(table, glyphs, owner, grid(), found, all_its_own, numbered)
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
            begins = apart or within.get(i - 1) != item
            if begins or _new_line(glyphs[i - 1], glyphs[i]):
                listed.append([])
            listed[-1].append(drawn[i])
            said = cell.said.get(item, "")
            space = " " if said and (begins or _breaks_before(glyphs, i)) else ""
            cell.said[item] = f"{said}{space}{drawn[i].text}"
    for cell, word in missing:
        # A word broken over two lines may be there with another hyphen.
        if _bare(word) not in _bare(cell.spoken):
            found.missing.append(word)
    return found


def in_another_order(written: str, heard: str) -> bool:
    """Whether the words of a cell that are both written and heard are heard in
    another order than they were written in."""
    wanted, had = (list(filter(None, map(squeezed, text.split()))) for text in (written, heard))
    times, now = Counter(wanted), Counter(had)
    return [word for word in wanted if times[word] == now[word]] != [word for word in had if times[word] == now[word]]


def _bare(text: str) -> str:
    return squeezed(text).replace("-", "")


def _first_of_items(slots: list[tuple[Cell, int, list[str]]], pieces: list[Piece | None]) -> set[int]:
    """Which written words begin an item of an ordered list. `<ol>` stands for
    the numbers printed before them."""
    first, begun = set(), set()
    for s, ((cell, _, _), piece) in enumerate(zip(slots, pieces, strict=True)):
        path = piece[1] if piece else ()
        for (_, holding), (role, number) in zip(path, path[1:], strict=False):
            if role == "LI" and holding in cell.ordered and (id(cell), number) not in begun:
                begun.add((id(cell), number))
                first.add(s)
    return first


def _place_the_rest(
    table: Table, glyphs: list[Glyph], owner: list[Cell | None], grid: _Grid, found: Found, all_its_own: bool,
    numbered: set[int],
) -> None:
    """Words of the page that nobody wrote. One between two words of a cell is
    that cell's, however it was spelled, and so is one just before an item of
    an ordered list (``numbered``)."""
    held: dict[int, list[Glyph]] = defaultdict(list)
    for glyph, cell in zip(glyphs, owner):
        if cell is not None:
            held[bisect_right(table.starts, cell.row)].append(glyph)
    if not held:
        return
    # What is printed between two tables is in neither.
    edges = [
        {
            "l": min(g.box["l"] for g in own) - grid.unit,
            "b": min(g.box["b"] for g in own) - 0.5 * grid.unit,
            "r": max(g.box["r"] for g in own) + grid.unit,
            "t": max(g.box["t"] for g in own) + 0.5 * grid.unit,
        }
        for own in held.values()
    ]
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
        cell = joined or (after if before is after or end in numbered else None)
        word = "".join(g.text for g in part)
        told = any(char.isalnum() for char in word) and not all(g.replaced for g in part)
        if cell is not None and not joined and told and end not in numbered:
            found.kept.append(word)
        if cell is None:
            if not all_its_own and not any(
                edge["l"] <= x <= edge["r"] and edge["b"] <= y <= edge["t"] for edge in edges
            ):
                found.outside.append(part)
                start = end
                continue
            cell = min(table.cells, key=lambda c: grid.distance(c, x, y))
            if told:
                found.unwritten.append(word)
        owner[start:end] = [cell] * (end - start)
        start = end


def _list_the_rest(
    glyphs: list[Glyph], owner: list[Cell | None], within: dict[int, Piece | None]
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


def divided_by_lines(glyphs: list[Glyph], lines: Iterable[Box]) -> list[list[str]]:
    """The words of a cell that upright lines are drawn between, in the parts
    they make, for each group of words that has the same lines beside it and is
    not within another. A line inside a word divides nothing."""
    between: dict[tuple[int, ...], set[float]] = {}
    for line in lines:
        x = (line["l"] + line["r"]) / 2
        beside = tuple(at for at, glyph in enumerate(glyphs) if line["b"] <= glyph.y <= line["t"])
        if {glyphs[at].x < x for at in beside} == {True, False} and not any(
            glyphs[at].box["l"] + 1 < x < glyphs[at].box["r"] - 1
            or (at and not glyphs[at].spaced and glyphs[at - 1].x < x < glyphs[at].x)
            for at in beside
        ):
            between.setdefault(beside, set()).add(x)
    divided = []
    for beside, places in between.items():
        if any(set(beside) < set(others) for others in between):
            continue
        parts: dict[int, str] = {}
        for at in beside:
            part = sum(x < glyphs[at].x for x in places)
            parts[part] = parts.get(part, "") + (" " if glyphs[at].spaced else "") + glyphs[at].text
        divided.append([parts[part].strip() for part in sorted(parts)])
    return divided


def _around(glyphs: list[Glyph]) -> Box:
    return {
        "l": round(min(g.box["l"] for g in glyphs), 2),
        "b": round(min(g.box["b"] for g in glyphs), 2),
        "r": round(max(g.box["r"] for g in glyphs), 2),
        "t": round(max(g.box["t"] for g in glyphs), 2),
    }


def letters_of(words: str, box: Box, number: int) -> list[Glyph]:
    """Characters for words the file has no text for, set out evenly over the
    box they are drawn in."""
    text = " ".join(words.split())
    width = (box["r"] - box["l"]) / max(1, len(text))
    return [
        Glyph(
            char,
            {**box, "l": box["l"] + width * at, "r": box["l"] + width * (at + 1)},
            spaced=at == 0 or text[at - 1] == " ",
            drawn=number,
        )
        for at, char in enumerate(text)
        if char != " "
    ]


def _marks_of_lists(cell: Cell) -> dict[int, str]:
    """The first bullet, or number, printed at an item of each list, by the
    list's number in the cell. Whether a list is numbered is what `<ol>` says."""
    marks: dict[int, str] = dict.fromkeys(cell.ordered, "1.")
    found = set()
    for (number, place), _ in sorted(cell.listed.items()):
        lists = [n for role, n in place if role == "L"]
        mark = MARKER.match(cell.said[number, place]) if lists else None
        if mark and lists[-1] not in found and mark[1][0].isalnum() == (lists[-1] in cell.ordered):
            found.add(lists[-1])
            marks[lists[-1]] = mark[1]
    return marks


def pieces_of(cell: Cell) -> list[dict[str, Any]]:
    """The pieces of a cell that holds several, each with where it is in the
    cell, its words and a box for each of its lines. One that is a heading is
    made like a heading of the page, with its level. The first is marked when it
    is the rest of one that began on the page before. The first of each list has
    the mark printed at its items."""
    pieces = []
    marks = _marks_of_lists(cell)
    for (number, place), lines in sorted(cell.listed.items()):
        piece: dict[str, Any] = {
            "path": [[role, n] for role, n in place], "boxes": [_around(line) for line in lines],
            "text": cell.said[number, place],
        }
        if place and (role := place[-1][0]).lower() in _HEADINGS:
            piece |= {"type": "heading", "level": int(role[1:])}
        if cell.goes_on and number == 0:
            piece["goes_on"] = True
        if found := {n: marks.pop(n) for role, n in place if role == "L" and n in marks}:
            piece["list_marks"] = [[n, mark] for n, mark in found.items()]
        pieces.append(piece)
    return pieces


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
