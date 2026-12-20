"""Part of a page as a model writes it out, block by block, in HTML.

A model that sees a page can say what its parts are: which words are a
heading, which a paragraph, which the items of a list and how deep each list
is. What each part says is still the file's own text. Its words are matched to
those drawn on the page as a table's are (see table_writing), each block being
one row of a table of one column.
"""

from __future__ import annotations

from dataclasses import dataclass
from html.parser import HTMLParser

from app.services.table_writing import Cell, Table

HEADINGS = {f"h{n}": n for n in range(1, 7)}
BLOCKS = {
    "p": "paragraph",
    "div": "paragraph",
    "blockquote": "paragraph",
    "dt": "paragraph",
    "dd": "paragraph",
    "pre": "code",
    "aside": "note",
    "figcaption": "caption",
    "caption": "caption",
}
LISTS = {"ul", "ol"}
NOT_HERE = {"table", "img", "figure", "svg", "math"}


@dataclass
class Block:
    """One part of the page: what it is, how deep, and its words as written.

    ``level`` is a heading's level, a list item's depth, or for any other
    block inside a list item the depth of the item it belongs inside."""

    kind: str
    level: int | None
    text: str


class _Reader(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[Block] = []
        self.lists = 0
        # For each list item open, whether its own words have been written.
        self.items: list[bool] = []
        self.kind: str | None = None
        self.level: int | None = None
        self.words: list[str] = []

    def _begin(self, kind: str, level: int | None) -> None:
        self._end()
        self.kind, self.level = kind, level

    def _end(self) -> None:
        if self.kind is not None and (text := " ".join(" ".join(self.words).split())):
            self.blocks.append(Block(self.kind, self.level, text))
            if self.kind == "list_item" and self.items:
                self.items[-1] = True
        self.kind, self.level, self.words = None, None, []

    def _in_item(self) -> int | None:
        return self.lists if self.items else None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in NOT_HERE:
            raise ValueError(
                f"<{tag}> can't be written here. Leave tables, pictures and formulas out of `ids` "
                "and of the HTML: they keep their places, and have tools of their own."
            )
        if tag in LISTS:
            self._end()
            self.lists += 1
        elif tag == "li":
            self.items.append(False)
            self._begin("list_item", max(self.lists, 1))
        elif tag in HEADINGS:
            self._begin("heading", HEADINGS[tag])
        elif tag in BLOCKS:
            # An item's first paragraph is the item's own words.
            if self.kind == "list_item" and not self.words:
                return
            self._begin(BLOCKS[tag], self._in_item())
        elif tag == "br":
            self.words.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in LISTS:
            self._end()
            self.lists = max(0, self.lists - 1)
        elif tag == "li":
            self._end()
            if self.items:
                self.items.pop()
        elif tag in HEADINGS or tag in BLOCKS:
            self._end()

    def handle_data(self, data: str) -> None:
        if not data.strip():
            self.words.append(data)
            return
        if self.kind is None:
            # Words after a list inside an item, or outside any block.
            self._begin("paragraph", self._in_item())
        self.words.append(data)


def parse_blocks(html: str) -> list[Block]:
    """The parts of a page as written, in reading order."""
    reader = _Reader()
    reader.feed(html)
    reader.close()
    reader._end()
    if not reader.blocks:
        raise ValueError(
            "There are no words in that: write each part as <h1>…<h6>, <p>, or <ul>/<ol> with <li>."
        )
    return reader.blocks


def as_table(blocks: list[Block]) -> Table:
    """The blocks as rows of one column, to find their words on the page."""
    cells = [Cell(row, 0, 1, 1, block.text) for row, block in enumerate(blocks)]
    return Table(cells, len(cells), 1)
