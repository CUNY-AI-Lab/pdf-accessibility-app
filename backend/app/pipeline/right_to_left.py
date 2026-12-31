"""Pieces of a right-to-left line, listed as the line is read.

A line of Hebrew or Arabic may be drawn a word at a time from its left end, as
Chrome does. Each word can be a marked-content sequence of its own, and a
screen reader speaks those in the order their element lists them, so listed as
drawn the line would be read from its last word to its first. PDFium puts the
characters of a line in the order they are read, by Unicode's bidirectional
algorithm, whatever order they were drawn in.
"""

from __future__ import annotations

import itertools
import tempfile
import unicodedata
from collections.abc import Collection
from pathlib import Path

import pikepdf

from app.pipeline.pdfium_text import PageText, StreamKey, read_page_text
from app.services.structure_text import _form_paths

# Tags for part of a line, whose order among its words is the line's own. A
# table's cells and a list item's label keep theirs.
_IN_A_LINE = {"/Span", "/Link", "/Quote", "/Em", "/Strong", "/Reference", "/Annot", "/Form", "/Code", "/Formula"}


def reads_right_to_left(text: str) -> bool:
    return any(unicodedata.bidirectional(character) in {"R", "AL"} for character in text)


class _Lines:
    """Where PDFium reads each marked-content sequence of the pages given."""

    def __init__(self, pdf: pikepdf.Pdf, pages: Collection[int]):
        with tempfile.TemporaryDirectory(prefix="right-to-left-") as directory:
            drawn = Path(directory) / "tagged.pdf"
            pdf.save(drawn)
            texts = read_page_text(drawn, pages)
        self.first: dict[tuple[int, StreamKey, int], tuple[int, int]] = {}
        self.right_to_left: set[tuple[int, int]] = set()
        for page in pages:
            self._read(page, texts[page])
        self.pages = {page.objgen: index for index, page in enumerate(pdf.pages) if index in pages}
        self.paths = {index: _form_paths(pdf.pages[index].obj) for index in pages}

    def _read(self, page: int, text: PageText) -> None:
        line, lines = 0, []
        for character in text.chars:
            lines.append(line)
            line += character == "\n"
            if reads_right_to_left(character):
                self.right_to_left.add((page, lines[-1]))
        for (path, mcid), indices in text.marked.items():
            self.first[page, path, mcid] = (lines[min(indices)], min(indices))

    def place(self, node: pikepdf.Object) -> tuple[int, int, int] | None:
        """The page, line and character at which a tag or a sequence begins."""
        if not isinstance(node, pikepdf.Dictionary):
            return None
        if node.get("/Type") == "/MCR":
            page = self.pages.get(node.Pg.objgen)
            if page is None:
                return None
            path = self.paths[page].get(node.Stm.objgen) if "/Stm" in node else ()
            at = self.first.get((page, path, int(node.MCID))) if path is not None else None
            return (page, *at) if at else None
        if str(node.get("/S")) not in _IN_A_LINE:
            return None
        kids = node.get("/K")
        places = map(self.place, kids if isinstance(kids, pikepdf.Array) else [kids])
        return min((place for place in places if place), default=None)


def list_lines_as_read(pdf: pikepdf.Pdf, pages: Collection[int]) -> None:
    """In each tag, put next to each other the pieces of a right-to-left line
    on one of these pages (0-based) in the order the line is read."""
    lines = _Lines(pdf, pages)

    def visit(node: pikepdf.Object) -> None:
        kids = node.get("/K")
        if not isinstance(kids, pikepdf.Array):
            kids = [kids]
        # What has no place on a line, such as a link's own annotation, stays
        # after what it follows.
        ordered: list[tuple[tuple[int, int, int] | None, list[pikepdf.Object]]] = []
        for kid in kids:
            if isinstance(kid, pikepdf.Dictionary) and kid.get("/Type") != "/MCR":
                visit(kid)
            place = lines.place(kid)
            block = isinstance(kid, pikepdf.Dictionary) and "/S" in kid and str(kid.S) not in _IN_A_LINE
            if place is None and not block and ordered and ordered[-1][0]:
                ordered[-1][1].append(kid)
            else:
                ordered.append((place, [kid]))
        listed: list[pikepdf.Object] = []
        for line, group in itertools.groupby(ordered, key=lambda piece: piece[0] and piece[0][:2]):
            pieces = list(group)
            if line in lines.right_to_left:
                pieces.sort(key=lambda piece: piece[0] or (*line, 0))
            listed += [kid for _, held in pieces for kid in held]
        if len(kids) > 1:
            node["/K"] = pikepdf.Array(listed)

    if (root := pdf.Root.get("/StructTreeRoot")) is not None:
        visit(root)
