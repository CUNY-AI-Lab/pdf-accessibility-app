"""The text a screen reader hears from a tagged PDF.

Walks the structure tree in logical order. An element with ``/ActualText``
contributes that text and hides its descendants; otherwise each marked-content
reference contributes what that marked content reads as: its text as pdfium,
Chrome's PDF engine, extracts it (``app/pipeline/pdfium_text.py``), or the ``/ActualText`` of
marked content that carries one (``app/pipeline/page_glyphs.py``). Artifacts and untagged content are not in the structure tree, so
they are not read. Figure ``/Alt`` text is left out: it describes an image, not
page text. Text drawn inside a Figure is not read either, unless
``figure_text`` asks for the reading some screen readers give a Figure that
has no ``/Alt``: its text, as if it were not a Figure. Custom structure types
are read as the standard types they are role-mapped to.

With ``markdown`` the structure a screen reader announces is kept as
Markdown: headings as ``#`` to ``######`` by level, list items as ``- ``, and
tables as HTML tables with header and data cells and spans. That is the form
structure benchmarks score.
"""

from __future__ import annotations

import html
import re
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from itertools import groupby
from pathlib import Path
from typing import Any

import pikepdf

from app.pipeline.page_glyphs import MeasuredGlyph, PdfGlyphReader, StreamKey, word_ends_between
from app.pipeline.pdfium_text import PageText, read_page_text
from app.services.form_fields import field_state, field_value, spoken_field
from app.services.pdf_inspection import inspection_pdf
from app.services.pdf_objects import pdf_integer, pdf_name, pdf_page_key

BLOCK_ROLES = {
    "P",
    "H",
    "H1",
    "H2",
    "H3",
    "H4",
    "H5",
    "H6",
    "LI",
    "LBody",
    "Lbl",
    "TD",
    "TH",
    "Caption",
    "BlockQuote",
    "Note",
    "TOCI",
    "Title",
    "Formula",
    "Code",
}


TABLE_HTML = {
    "Table": "table",
    "THead": "thead",
    "TBody": "tbody",
    "TFoot": "tfoot",
    "TR": "tr",
    "TH": "th",
    "TD": "td",
}


def _attributes_of(node: pikepdf.Dictionary, kind: str) -> list[pikepdf.Dictionary]:
    attributes = node.get("/A")
    owners = attributes if isinstance(attributes, pikepdf.Array) else [attributes]
    return [owner for owner in owners if isinstance(owner, pikepdf.Dictionary) and owner.get("/O") == kind]


def _is_numbered(node: pikepdf.Dictionary) -> bool:
    """Whether a list has numbers or letters, not bullets (ISO 32000-1, 14.8.5.5)."""
    return any(
        str(owner.get("/ListNumbering")) in {"/Decimal", "/UpperRoman", "/LowerRoman", "/UpperAlpha", "/LowerAlpha"}
        for owner in _attributes_of(node, "/List")
    )


def _cell_spans(node: pikepdf.Dictionary) -> str:
    spans = ""
    for owner in _attributes_of(node, "/Table"):
        for key, name in (("/RowSpan", "rowspan"), ("/ColSpan", "colspan")):
            if pdf_integer(owner.get(key)) > 1:
                spans += f' {name}="{int(owner[key])}"'
    return spans


def _form_paths(page: pikepdf.Object) -> dict[tuple[int, int], StreamKey]:
    """The name path by which the page draws each Form XObject (see
    page_glyphs.StreamKey), keyed by the form's object."""
    paths: dict[tuple[int, int], StreamKey] = {}

    def visit(owner: pikepdf.Object, prefix: StreamKey) -> None:
        resources = owner.get("/Resources")
        xobjects = resources.get("/XObject") if isinstance(resources, pikepdf.Dictionary) else None
        if not isinstance(xobjects, pikepdf.Dictionary):
            return
        for name, xobject in xobjects.items():
            if xobject.get("/Subtype") != "/Form" or xobject.objgen in paths:
                continue
            paths[xobject.objgen] = (*prefix, name.lstrip("/"))
            visit(xobject, paths[xobject.objgen])

    visit(page, ())
    return paths


HEADING_LEVELS = {"Title": 1, "H": 1, **{f"H{level}": level for level in range(1, 7)}}


def _kids(node: pikepdf.Dictionary) -> list:
    kids = node.get("/K")
    if kids is None:
        return []
    return list(kids) if isinstance(kids, pikepdf.Array) else [kids]


def _holds_content(node: pikepdf.Dictionary) -> bool:
    """Whether anything on a page, or a field or link, is in a structure element."""
    return any(
        isinstance(kid, int)
        or (isinstance(kid, pikepdf.Dictionary) and (kid.get("/Type") in {"/MCR", "/OBJR"} or _holds_content(kid)))
        for kid in _kids(node)
    )


def _is_one_of_several(node: pikepdf.Dictionary) -> bool:
    """Whether a structure element's parent holds more than it."""
    parent = node.get("/P")
    return isinstance(parent, pikepdf.Dictionary) and len(_kids(parent)) > 1


def _standard_role(node: pikepdf.Dictionary, role_map) -> str:
    """The structure type after following the role map (and, in PDF 2.0,
    the element's namespace role map)."""
    role = pdf_name(node.get("/S"))
    namespace = node.get("/NS")
    for _ in range(10):
        if role is None:
            break
        mapped = None
        if isinstance(namespace, pikepdf.Dictionary):
            namespace_map = namespace.get("/RoleMapNS")
            if isinstance(namespace_map, pikepdf.Dictionary) and role in namespace_map:
                mapped = namespace_map[role]
                if isinstance(mapped, pikepdf.Array):
                    mapped, namespace = mapped[0], mapped[1] if len(mapped) > 1 else None
        if mapped is None and isinstance(role_map, pikepdf.Dictionary) and role in role_map:
            mapped = role_map[role]
        if mapped is None or mapped == role:
            break
        role = pdf_name(mapped)
    return str(role or "").lstrip("/")


class MarkedContentReader:
    """Shared PDFium reading and word-boundary state for tag-tree consumers.

    Callers reset ``last_read`` after block boundaries or element ActualText,
    exactly as the screen-reader traversal does. Form paths and marked-content
    ActualText use the same glyph reader in both HTML and plain-text exports.
    """

    def __init__(self, pdf: pikepdf.Pdf, glyphs: PdfGlyphReader, pages_text: list[PageText]):
        self.pdf = pdf
        self.glyphs = glyphs
        self.pages_text = pages_text
        self.marked: dict[int, dict[tuple[StreamKey, int], list[MeasuredGlyph | str]]] = {}
        self.form_paths: dict[int, dict[tuple[int, int], StreamKey]] = {}
        # The page, PDFium's index for the letter (None if it leaves it out),
        # and the letter as the file places it.
        self.last_read: tuple[int, int | None, MeasuredGlyph | None] | None = None

    def _parted(self, page: int, first: int | None, letter: MeasuredGlyph | None) -> bool:
        """Whether a word ends between what was read last and this letter.
        PDFium leaves out a letter its font can't draw, and then the places
        the file gives the two letters say."""
        if self.last_read is None:
            return False
        last_page, last, before = self.last_read
        if last_page != page:
            return True
        if last is not None and first is not None:
            return self.pages_text[page].breaks_between(last, first)
        return before is not None and letter is not None and word_ends_between(before, letter)

    def read(self, page: int, stream: pikepdf.Object | None, mcid: int) -> str | None:
        parts: list[str] = []
        if page not in self.marked:
            self.marked[page] = self.glyphs.page(page).marked
            self.form_paths[page] = _form_paths(self.pdf.pages[page].obj)
        path = () if stream is None else self.form_paths[page].get(stream.objgen)
        if path is None:
            return None
        page_text = self.pages_text[page]
        indices = page_text.marked.get((path, mcid))
        if not indices:
            # Marked content that draws no text may still carry /ActualText.
            actual_texts = [
                item for item in self.marked[page].get((path, mcid), []) if isinstance(item, str)
            ]
            if actual_texts:
                if self.last_read is not None:
                    parts.append(" ")
                parts.append(" ".join(actual_texts))
                self.last_read = None
            return "".join(parts) if actual_texts else None
        letters = self._letters(page, (path, mcid))
        if self._parted(page, indices[0], letters[0] if letters else None):
            parts.append(" ")
        actual_texts = [
            item for item in self.marked[page].get((path, mcid), []) if isinstance(item, str)
        ]
        parts.append(page_text.text(indices, actual_texts))
        if actual_texts and page_text.actual[indices[-1]] is not None and actual_texts[-1][-1:].isspace():
            parts.append(" ")
        self.last_read = (page, indices[-1], letters[-1] if letters else None)

        return "".join(parts)

    def replaced(self, refs: list[tuple[int | None, pikepdf.Object | None, int]], text: str) -> str:
        """Words spoken in place of the marked content ``refs`` draw within a
        line, with a space before them where the page breaks a word there, as
        for any marked content. The text after them is judged the same way."""
        drawn: list[tuple[int, list[int], list[MeasuredGlyph]]] = []
        for page, stream, mcid in refs:
            if page is None:
                continue
            if page not in self.marked:
                self.marked[page] = self.glyphs.page(page).marked
                self.form_paths[page] = _form_paths(self.pdf.pages[page].obj)
            path = () if stream is None else self.form_paths[page].get(stream.objgen)
            if path is None:
                continue
            indices, letters = self.pages_text[page].marked.get((path, mcid), []), self._letters(page, (path, mcid))
            if indices or letters:
                drawn.append((page, indices, letters))
        if not drawn:
            self.last_read = None
            return text
        page, indices, letters = drawn[0]
        apart = self._parted(page, indices[0] if indices else None, letters[0] if letters else None)
        page, indices, letters = drawn[-1]
        self.last_read = (page, indices[-1] if indices else None, letters[-1] if letters else None)
        return f" {text}" if apart else text

    def _letters(self, page: int, content: tuple[StreamKey, int]) -> list[MeasuredGlyph]:
        return [item for item in self.marked[page].get(content, []) if isinstance(item, MeasuredGlyph)]


def screen_reader_text(pdf_path: Path, *, figure_text: bool = False, markdown: bool = False) -> str:
    text = _screen_reader_text(pdf_path, figure_text=figure_text, markdown=markdown)[0]
    return text.replace(_MARKED, "")


def screen_reader_text_with_pages(pdf_path: Path) -> tuple[str, list[str]]:
    """The full tag-order reading and its text on each page (zero-based).

    An /ActualText spanning pages belongs to its element's /Pg, or its first
    descendant page when /Pg is absent. It is read once, as in the full reading.
    """
    text, pages, _, _ = _screen_reader_text(pdf_path)
    return text, pages


# What a structure element made for an element of a plan is marked with, in a
# file made only to be read back.
PLAN_ID = "/PlanId"
# The same for a table's cell: the number of its table, its row and its column.
PLAN_CELL = "/PlanCell"
# A bullet, or a dash used as one. An empty box is not: it may be there to tick.
_BULLET_MARK = r"(?:[\u2022\u2023\u25aa-\u25ab\u25cb\u25cf\u25a0\u25e6\u2043\u2219\u00b7\uf0a7\uf0b7] ?|[\u2013\u2014-] )"
_BULLET = re.compile(rf"^((?: {{2}})*- (?:<lang [^>]+>)?){_BULLET_MARK}", re.MULTILINE)


# The reader's own marks are characters that Unicode keeps for a program's
# use, so that no file's text holds them (Unicode Standard, 23.7).
# Set in before a list item's later paragraph by the reader, apart from any
# blanks in the file's own text, which are made one.
_ITEM_SET_IN = "\ufdd0"
# Before a line's mark as a heading or list item, until the page is whole. A
# line that begins with a dash or # and lacks it has those printed.
_MARKED = "\ufdd1"
# Before words on another page than those before them in the same paragraph,
# heading or list item: the number of that page.
_TURN = re.compile("\ufdd2(\\d+)\ufdd2")
# Before each < that is printed, outside a cell, so that a page about HTML is
# not read as the reader's own tags.
_PRINTED = "\ufdd3"
_PRINTED_TAG = re.compile(
    rf"{_PRINTED}(?=</?(?:link|lang|ul|ol|li|p|h[1-6]|table|thead|tbody|tfoot|tr|th|td|continues|continued|new|list|contents)\b)"
)
_OPEN_OR_CLOSED = re.compile(rf"(?<!{_PRINTED})<(/?)(link|lang)\b[^>]*>")
# In a table's cell: a page turned to, or a tag, and whether it ends one.
_IN_CELL = re.compile(
    rf"{_TURN.pattern}|<(/?)(link|lang|ul|ol|li|p|h[1-6]|table|thead|tbody|tfoot|tr|th|td)\b[^>]*>"
)
# Where words in a language end and others in it go on, on the same line.
_GOES_ON = re.compile(r"(<lang [^>]+>)((?:(?!</?lang\b).)*)</lang>( *)\1")
CONTINUES = "<continues on a later page>"
CONTINUED = "<continued from an earlier page>"
NEW_LIST = "<new list>"
LIST_CONTINUED = "<list continued>"
CONTENTS_ENTRY = "<contents entry>"
_PRINTED_MARK = re.compile(rf"^([ \t]*{_ITEM_SET_IN}?)(?=(?:#{{1,6}}|-) )", re.MULTILINE)


def _by_page(text: str, page: int) -> list[tuple[int, str]]:
    """What is said on each page of text that begins on ``page``. A link or a
    language that runs over is closed on one page and opened on the next."""
    pieces = _TURN.split(text)
    parts, inside = [], []
    opened = ""
    for number, piece in zip([page, *map(int, pieces[1::2])], pieces[::2], strict=True):
        for tag in _OPEN_OR_CLOSED.finditer(piece):
            if not tag[1]:
                inside.append(tag[0])
            elif inside:
                inside.pop()
        # One opened just before the page turns begins on the next.
        open_here = list(inside)
        while open_here and piece.rstrip().endswith(open_here[-1]):
            piece = piece.rstrip().removesuffix(open_here.pop())
        closed = "".join(f"</{re.split('[<> ]', tag)[1]}>" for tag in reversed(open_here))
        words = _OPEN_OR_CLOSED.sub("", piece).strip()
        parts.append((number, f"{opened}{piece}{closed}" if words or len(pieces) == 1 else ""))
        opened = "".join(inside)
    return parts


@dataclass
class _InCell:
    """A tag in a table's cell with all it holds, and the pages its words are on."""

    name: str
    tag: str
    pages: set[int]
    kids: list[_InCell | tuple[int, str]] = field(default_factory=list)

    def on(self, page: int) -> str:
        """What is said of it on one page."""
        inside = "".join(kid.on(page) if isinstance(kid, _InCell) else kid[1] * (kid[0] == page) for kid in self.kids)
        before, after = min(self.pages) < page, max(self.pages) > page
        tag = self.tag
        if self.name in {"td", "th"}:
            # It keeps its place in its row, though it can be silent here.
            inside = _marked_as_cut(inside, before, after) if page in self.pages else ""
        elif page not in self.pages:
            return ""
        elif before:
            tag = re.sub(r"^<(table|tr|ul|ol|li|p|h[1-6])>$", r"<\1 continued>", tag)
        return f"{tag}{inside}{f' {CONTINUES}' if after and self.name == 'table' else ''}</{self.name}>"


def _marked_as_cut(words: str, before: bool, after: bool) -> str:
    """The words of a cell on one page, when it says others on pages before or after."""
    if not (words := words.strip()):
        return ""
    return f"{f'{CONTINUED} ' if before else ''}{words}{f' {CONTINUES}' if after else ''}"


def _cell_by_page(text: str, page: int) -> dict[int, str]:
    """What a table's cell that begins on ``page`` says on each page, in the
    lists, tables and so on that its words are in."""
    cell = _InCell("", "", set())
    inside, at = [cell], 0
    for found in (*_IN_CELL.finditer(text), None):
        if words := text[at : found.start() if found else None]:
            inside[-1].kids.append((page, words))
            if words.strip():
                for part in inside:
                    part.pages.add(page)
        if found is None:
            break
        at = found.end()
        if found[1]:
            page = int(found[1])
        elif found[2]:
            ended = inside.pop() if len(inside) > 1 else cell
            # What says nothing is where it stands, such as a blank row.
            ended.pages = ended.pages or {page}
        else:
            inside.append(_InCell(found[3], found[0], set()))
            inside[-2].kids.append(inside[-1])
    return {number: "".join(k.on(number) if isinstance(k, _InCell) else k[1] * (k[0] == number) for k in cell.kids)
            for number in cell.pages}


def _as_shown(text: str) -> str:
    """A page, or an element's part of it, as readers are given it."""
    text = _PRINTED_TAG.sub(r"\\", _TURN.sub("", text)).replace(_PRINTED, "")
    text = _PRINTED_MARK.sub(r"\1\\", text).replace(_MARKED, "")
    return _BULLET.sub(r"\1", _tidied(text))


def _tidied(text: str) -> str:
    """Without extra blanks, except those that set in a list inside another,
    or a list item's later paragraph."""
    text = re.sub(r"\n\s*\n+", "\n\n", text)
    text = re.sub(
        rf"^((?: {{2}})+)(?=- |{CONTENTS_ENTRY}|{_ITEM_SET_IN})|[ \t]+", lambda blanks: blanks[1] or " ", text, flags=re.MULTILINE
    )
    text = re.sub(rf"^((?: {{2}})*){_ITEM_SET_IN} ?", r"\1  ", text, flags=re.MULTILINE)
    # Words in one language are in several tags where a link or replaced words
    # stand among them, and heard in one voice.
    while (joined := _GOES_ON.sub(r"\1\2\3", text)) != text:
        text = joined
    # A page can begin inside a list.
    begins = re.match(r"(?:\s*\n)?((?: {2})+(?:- |\S))", text)
    return text[begins.start(1):].rstrip() if begins else text.strip()


def screen_reader_page_markdown(
    pdf_path: Path, only_pages: Collection[int] | None = None, held: dict[int, str] | None = None,
    links: dict[tuple[int, int], str] | None = None,
    link_owners: dict[tuple[int, int], int] | None = None,
    bulleted: set[int] | None = None,
    cells: dict[tuple[int, int, int], str] | None = None,
) -> tuple[list[str], list[set[int]], list[set[int]]]:
    """What a listener hears on each page, in order: headings as ``#`` lines,
    list items as ``-`` lines, tables as HTML and pictures as their description.
    A dash or ``#`` printed at the start of a line has a backslash before it,
    and so has a printed tag that is like one of these.
    A word broken at a line end keeps its hyphen, which may be its own.
    Where a table or text runs over, CONTINUES ends its part on one page; on the
    next a table opens with ``<table continued>``, a row that was cut with
    ``<tr continued>``, and text begins with CONTINUED. A bullet is the ``-``
    alone, NEW_LIST parts a list from one straight before it, and
    LIST_CONTINUED begins the rest of a list on a later page. ``<link>``
    holds a link's words, or its label when it has none, and ``<lang es>`` what
    is marked as another language than the document's.

    Then, for each page, its characters inside Figures and Formulas and its
    marked characters (see screen_reader_coverage_text). With ``only_pages``,
    the other pages are left empty. ``held`` is given what each element of the
    plan speaks, for those that carry its number (see TaggingResult), ``links``
    the words of the page's own each link annotation speaks, by its object number,
    ``link_owners`` the number of the plan's element each is spoken in,
    ``bulleted`` the numbers of those whose bullet the page prints, and
    ``cells`` what each cell of the plan's tables speaks, by its table's number,
    its row and its column."""
    _, pages, in_figures, marked = _screen_reader_text(
        pdf_path,
        markdown=True,
        figure_descriptions=True,
        exclude_figure_interiors=True,
        only_pages=only_pages,
        held=held,
        links=links,
        link_owners=link_owners,
        cells=cells,
    )
    for number, text in (held or {}).items():
        if bulleted is not None and _BULLET.match(_tidied(text.replace(_MARKED, ""))):
            bulleted.add(number)
        held[number] = _as_shown(text)
    return [_as_shown(page) for page in pages], in_figures, marked


def screen_reader_coverage_text(
    pdf_path: Path,
) -> tuple[str, list[str], list[set[int]], list[set[int]]]:
    """Reading plus raw character indices inside Figures/Formulas.

    Descendant MCIDs inherit /Pg, and MCRs can override it and name a Form
    XObject with /Stm. Match their (stream path, MCID) to PDFium's character
    map, rather than exempting a figure's rectangle or matching its words.
    The last result identifies marked characters, to prefer a marked copy
    when PDFium retains coincident duplicate drawings of the same glyphs.
    """
    return _screen_reader_text(pdf_path, exclude_figure_interiors=True)


def _screen_reader_text(
    pdf_path: Path, *, figure_text: bool = False, markdown: bool = False,
    exclude_figure_interiors: bool = False, figure_descriptions: bool = False,
    only_pages: Collection[int] | None = None, held: dict[int, str] | None = None,
    links: dict[tuple[int, int], str] | None = None,
    link_owners: dict[tuple[int, int], int] | None = None,
    cells: dict[tuple[int, int, int], str] | None = None,
) -> tuple[str, list[str], list[set[int]], list[set[int]]]:
    with PdfGlyphReader(pdf_path) as glyphs, inspection_pdf(pdf_path) as pdf:
        page_index = {page.obj.objgen: index for index, page in enumerate(pdf.pages)}
        fields_of: dict[int, dict[tuple[int, int], int]] = {}
        page_blocks: list[list[str]] = [[] for _ in pdf.pages]
        replaced: list[set[int]] = [set() for _ in pdf.pages]
        root = pdf.Root.get("/StructTreeRoot")
        if root is None:
            return "", ["" for _ in pdf.pages], replaced, [set() for _ in pdf.pages]
        pages_text = read_page_text(pdf_path, only_pages)
        for page_text in pages_text:
            page_text.line_end_hyphens = markdown
        role_map = root.get("/RoleMap")
        blocks: list[str] = []
        reader = MarkedContentReader(pdf, glyphs, pages_text)
        form_paths = reader.form_paths
        last_page: list[int | None] = [None]
        # The page of the table row being read, for its empty cells, and the
        # page the table was last on.
        row_page: list[int | None] = [None]
        table_page: list[int | None] = [None]
        table_language = [""]
        # The pages of the table row being read when a page break cuts it, and
        # its cells: how each opens and closes, and what it says on each page.
        cut_row: list[list[int]] = [[]]
        cut_cells: list[tuple[str, str, dict[int, str]]] = []
        # The pages each block being read has spoken on so far, innermost last.
        spoken_on: list[set[int]] = [set()]

        # The page each paragraph, heading or list item being read last spoke
        # on, innermost last.
        block_page: list[int | None] = []

        # Whether the last thing read was a list, to its end.
        after_list = [False]
        # The page the outermost list being read last spoke on.
        list_page: list[int | None] = [None]

        def emit(text: str, page: int | None, out: list[str]) -> None:
            if text.strip():
                after_list[0] = False
            if out is not blocks or page is None:
                out.append(text)
                return
            out.append(_TURN.sub("", text))
            for place, (number, part) in enumerate(_by_page(text, page)):
                if place and (before := last_page[0]) is not None:
                    page_blocks[before].append(f" {CONTINUES}\n\n")
                    part = f"{CONTINUED} {part}"
                if figure_descriptions and lists_around[0] and part.strip():
                    if list_page[0] not in (None, number):
                        page_blocks[number].append(f"\n\n{LIST_CONTINUED}\n\n")
                    list_page[0] = number
                if part:
                    page_blocks[number].append(part)
                    last_page[0] = number
                    spoken_on[-1].add(number)

        def first_page(node) -> int | None:
            if isinstance(node, pikepdf.Array):
                for kid in node:
                    found = first_page(kid)
                    if found is not None:
                        return found
            elif isinstance(node, pikepdf.Dictionary):
                if (page_key := pdf_page_key(node.get("/Pg"))) is not None:
                    return page_index.get(page_key)
                return first_page(node.get("/K"))
            return None

        def read_mcid(page: int, stream: pikepdf.Object | None, mcid: int, out: list[str]) -> None:
            text = reader.read(page, stream, mcid)
            if text is None:
                return
            emit(turned(said(text), page), page, out)

        def turned(text: str, page: int | None) -> str:
            """The text, with a mark before it where its block goes on on this page."""
            if page is not None and figure_descriptions and block_page and (cut_row[0] or not in_cell[0]):
                if block_page[-1] not in (None, page):
                    text = f"\ufdd2{page}\ufdd2{text}"
                block_page[-1] = page
            return text

        # How many lists the text being read is inside.
        lists_around = [0]
        contents_around = [0]
        block_end = "\n\n" if markdown else "\n"
        # Whether it is inside a table cell, where a list is written as HTML.
        in_cell = [False]

        def said(text: str) -> str:
            """Text the file speaks, which inside a cell is escaped: only the
            reader's own marks are HTML there, never characters or ActualText."""
            if in_cell[0]:
                return html.escape(text)
            return text.replace("<", f"{_PRINTED}<") if figure_descriptions else text
        # The languages being read, so that what is inside is marked once.
        marked: list[str] = [str(pdf.Root.get("/Lang") or "")]

        def other_language(node) -> str | None:
            language = str(node.get("/Lang") or "").strip()
            if not language or language.lower() == marked[-1].lower():
                return None
            return language

        def with_language(language: str, inside: str) -> str:
            """Words with the language they are in, a heading's or item's mark before it."""
            lead = inside[: len(inside) - len(inside.lstrip())]
            tail = inside[len(inside.rstrip()) :]
            if prefix := re.match(rf"{_MARKED}(#{{1,6}}|-) ", inside.strip()):
                lead += prefix[0]
            words = inside.strip().removeprefix(prefix[0] if prefix else "")
            return f"{lead}<lang {language}>{words}</lang>{tail}" if words else ""

        def link_annotations(node) -> list[pikepdf.Dictionary]:
            return [
                annotation
                for kid in (node if isinstance(node, pikepdf.Array) else [node])
                if isinstance(kid, pikepdf.Dictionary) and kid.get("/Type") == "/OBJR"
                and isinstance(annotation := kid.get("/Obj"), pikepdf.Dictionary)
            ]

        def link_label(node) -> str:
            annotations = link_annotations(node)
            return said(str(annotations[0].get("/Contents") or "").strip()) if annotations else ""

        def inline(node, page) -> str:
            parts: list[str] = []
            if "/ActualText" in node:
                parts.append(said(str(node.ActualText)))
            elif node.get("/K") is not None:
                walk(node.K, page, parts)
            return " ".join("".join(parts).split())

        def marked_ref(kid, inherited_page):
            """(page, content stream or None for the page's own, MCID)."""
            if isinstance(kid, int):
                return inherited_page, None, kid
            if isinstance(kid, pikepdf.Dictionary) and kid.get("/Type") == "/MCR":
                page = kid.get("/Pg")
                index = page_index.get(page.objgen) if page is not None else inherited_page
                return index, kid.get("/Stm"), int(kid.MCID)
            return None

        def marked_refs(node, page) -> list:
            """The marked content under a structure element, in order."""
            kids = node.get("/K")
            found = []
            for kid in kids if isinstance(kids, pikepdf.Array) else [kids] if kids is not None else []:
                if (ref := marked_ref(kid, page)) is not None:
                    found.append(ref)
                elif isinstance(kid, pikepdf.Dictionary) and kid.get("/Type") != "/OBJR":
                    found += marked_refs(kid, page)
            return found

        # The plan's elements being read, innermost last.
        within: list[int] = []

        def walk(node, page, out: list[str]) -> None:
            begun = len(out)
            planned = isinstance(node, pikepdf.Dictionary) and PLAN_ID in node
            within.extend([int(node[PLAN_ID])] if planned else [])
            block = isinstance(node, pikepdf.Dictionary) and _standard_role(node, role_map) in BLOCK_ROLES
            # A cell cut by a page break is divided by page, whatever it holds.
            in_cut_cell = bool(cut_row[0] and in_cell[0])
            if block:
                block_page.append(block_page[-1] if in_cut_cell else None)
            # A list item's own words end before the blocks it holds.
            own_end = speak(node, page, out)
            if block:
                ended_on = block_page.pop()
                if in_cut_cell:
                    block_page[-1] = ended_on
            if planned:
                within.pop()
            if held is not None and planned:
                held[int(node[PLAN_ID])] = "".join(out[begun:own_end])
            if cells is not None and isinstance(node, pikepdf.Dictionary) and PLAN_CELL in node:
                table, row, column = map(int, node[PLAN_CELL])
                cells[table, row, column] = "".join(out[begun:])

        def item_parts(node) -> tuple[list[tuple[Any, str | None]], list[tuple[Any, str | None]]]:
            """A list item's own words (its label, and its body up to the first
            block after the body's first part), and the blocks from there on:
            its later paragraphs, pictures and lists (ISO 32000-1 14.8.4.3.3).
            Each part of the body comes with the body's language, if that is another."""
            own: list[tuple[Any, str | None]] = []
            later: list[tuple[Any, str | None]] = []
            for kid in _kids(node):
                is_body = isinstance(kid, pikepdf.Dictionary) and _standard_role(kid, role_map) == "LBody"
                # A body with /ActualText is spoken as that, whatever is in it.
                if not is_body or "/ActualText" in kid:
                    (later if later else own).append((kid, None))
                    continue
                language = other_language(kid) if figure_descriptions else None
                for place, part in enumerate(_kids(kid)):
                    is_block = isinstance(part, pikepdf.Dictionary) and (
                        _standard_role(part, role_map) in BLOCK_ROLES | {"L", "Figure", "Table", "Div"}
                    )
                    (later if later or (place and is_block) else own).append((part, language))
            return own, later

        def words_of(parts: Iterable[tuple[Any, str | None]], page) -> str:
            """What parts of a list item say, those of each language together."""
            said_there = []
            for language, group in groupby(parts, key=lambda part: part[1]):
                words: list[str] = []
                marked.append(language or marked[-1])
                for part, _ in group:
                    walk(part, page, words)
                marked.pop()
                inside = "".join(words)
                said_there.append(with_language(language, inside) if language else inside)
            return " ".join("".join(said_there).split())

        def field_number(page: int, field: pikepdf.Object) -> int:
            """Which of its page's form fields one is, counted from 0."""
            if page not in fields_of:
                fields_of[page] = {
                    annotation.objgen: number
                    for number, annotation in enumerate(
                        a for a in pdf.pages[page].get("/Annots") or []
                        if isinstance(a, pikepdf.Dictionary) and a.get("/Subtype") == "/Widget"
                    )
                }
            return fields_of[page].get(field.objgen, len(fields_of[page]))

        def turn_table(page: int, out: list[str]) -> None:
            """End the table's part on one page and begin the next, when a row is on another."""
            if page != table_page[0]:
                emit(f"{CONTINUES}</table>\n", table_page[0], out)
                emit(f"\n<table continued{table_language[0]}>", page, out)
                table_page[0] = page

        def speak(node, page, out: list[str]) -> int | None:
            if isinstance(node, pikepdf.Array):
                for kid in node:
                    walk(kid, page, out)
                return
            ref = marked_ref(node, page)
            if ref is not None:
                if ref[0] is not None:
                    read_mcid(*ref, out)
                return
            if not isinstance(node, pikepdf.Dictionary):
                return
            if (page_key := pdf_page_key(node.get("/Pg"))) is not None:
                page = page_index.get(page_key, page)
            if node.get("/Type") == "/OBJR":
                if figure_descriptions and (field := spoken_field(annotation := node.get("/Obj"))):
                    apart = " " if in_cell[0] or block_page else "\n\n"
                    holds = field_state(annotation, field[1]) or field_value(annotation)
                    named = ", ".join(filter(None, (*field, holds))).replace("[", "(").replace("]", ")")
                    emit(f"{apart}[Field {field_number(page, annotation)}: {said(named)}]{apart}", page, out)
                return
            role = _standard_role(node, role_map)
            if figure_descriptions and (language := other_language(node)) and role not in TABLE_HTML:
                parts: list[str] = []
                marked.append(language)
                walk(node, page, parts)
                marked.pop()
                if words := with_language(language, "".join(parts)):
                    emit(words, page if page is not None else first_page(node), out)
                return
            if figure_descriptions and role == "Link":
                parts = []
                walk(node.get("/K"), page, parts)
                inside = "".join(parts)
                words = inside.strip() or link_label(node.get("/K"))
                for annotation in link_annotations(node.get("/K")) if inside.strip() else []:
                    if links is not None:
                        own = html.unescape(inside) if in_cell[0] else inside
                        links[annotation.objgen] = " ".join(_TURN.sub("", own).replace(_PRINTED, "").split())
                    if link_owners is not None and within:
                        link_owners[annotation.objgen] = within[-1]
                if words:
                    # Outside any text, such as on a picture, it is read by itself.
                    apart = "" if in_cell[0] or block_page else "\n\n"
                    emit(
                        f"{apart}{' ' if inside[:1].isspace() or not inside.strip() else ''}"
                        f"<link>{words}</link>{' ' if inside[-1:].isspace() else ''}{apart}",
                        page if page is not None else first_page(node), out,
                    )
                return
            if exclude_figure_interiors and role in {"Figure", "Formula"}:
                collect_replaced(node.get("/K"), page)
            if in_cell[0] and role in HEADING_LEVELS:
                tag = f"h{HEADING_LEVELS[role]}"
                emit(f" <{tag}>{inline(node, page)}</{tag}>", page if page is not None else first_page(node), out)
                return
            if markdown and role in HEADING_LEVELS:
                text = inline(node, page)
                if text:
                    emit(f"\n\n{_MARKED}{'#' * HEADING_LEVELS[role]} {text}\n\n", page if page is not None else first_page(node), out)
                return
            if in_cell[0] and role in {"L", "LI"}:
                tag = "li" if role == "LI" else "ol" if _is_numbered(node) else "ul"
                where = page if page is not None else first_page(node)
                emit(f" <{tag}>", where, out)
                # As in a list outside a table, the item's bullet is the mark.
                text = inline(node, page)
                if tag == "li":
                    text = re.sub(rf"^((?:{_TURN.pattern})?)\s*{_BULLET_MARK}?", r"\1", text)
                emit(f"{text}</{tag}>", where, out)
                return
            if in_cell[0] and role == "P" and _is_one_of_several(node):
                emit(f" <p>{inline(node, page)}</p>", page if page is not None else first_page(node), out)
                return
            if markdown and role == "LI":
                set_in = "  " * max(0, lists_around[0] - 1)
                own, later = ([], []) if "/ActualText" in node else item_parts(node)
                if text := inline(node, page) if "/ActualText" in node else words_of(own, page):
                    emit(f"\n{set_in}{_MARKED}- {text}\n\n", page if page is not None else first_page(node), out)
                # The item's words end a block, as its body's end would.
                reader.last_read = None
                own_end = len(out)
                for block, language in later:
                    if isinstance(block, pikepdf.Dictionary) and _standard_role(block, role_map) == "L":
                        walk(block, page, out)
                        continue
                    if words := words_of([(block, language)], page):
                        where = first_page(block) if isinstance(block, pikepdf.Dictionary) else None
                        emit(f"\n{set_in}{_ITEM_SET_IN}{words}\n\n", where if where is not None else page, out)
                return own_end
            if markdown and figure_descriptions and role == "TOCI":
                where = page if page is not None else first_page(node)
                if text := inline(node, page):
                    emit(f"\n{'  ' * max(0, contents_around[0] - 1)}{CONTENTS_ENTRY} {text}\n\n", where, out)
                reader.last_read = None
                return
            if in_cell[0] and role in TABLE_HTML:
                tag, where = TABLE_HTML[role], page if page is not None else first_page(node)
                emit(f" <{tag}{_cell_spans(node) if tag in ('th', 'td') else ''}>", where, out)
                emit(f"{inline(node, page)}</{tag}>", where, out)
                return
            if markdown and role in TABLE_HTML:
                tag = TABLE_HTML[role]
                language = other_language(node) if figure_descriptions else None
                marked.append(language or marked[-1])
                spoken_in = f' lang="{language}"' if language else ""
                if tag in ("th", "td"):
                    was, in_cell[0] = in_cell[0], True
                    if cut_row[0]:
                        block_page.append(cut_row[0][0])
                    # Words given for what is not there replace nothing.
                    silent = figure_descriptions and "/ActualText" in node and not _holds_content(node)
                    text = "" if silent else inline(node, page)
                    in_cell[0] = was
                    if cut_row[0]:
                        block_page.pop()
                        on = _cell_by_page(text, cut_row[0][0])
                        opened, closed = f"<{tag}{_cell_spans(node)}{spoken_in}>", f"</{tag}>"
                        cut_cells.append((opened, closed, on))
                        # The row is put together below. This is for ``cells``:
                        # the cell begins on the first page, and the rest of it
                        # is another cell of the plan.
                        out.append(f"{opened}{on.get(cut_row[0][0], '')}{closed}")
                        marked.pop()
                        return
                    where = page if page is not None else first_page(node)
                    emit(
                        f"<{tag}{_cell_spans(node)}{spoken_in}>{text}</{tag}>",
                        where if where is not None else row_page[0], out,
                    )
                else:
                    where = page if page is not None else first_page(node)
                    if tag == "table":
                        table_page[0] = where
                        table_language[0] = spoken_in
                    elif tag == "tr" and figure_descriptions and len(
                        on_pages := sorted({ref[0] for ref in marked_refs(node, page) if ref[0] is not None})
                    ) > 1:
                        cut_row[0] = on_pages
                        cut_cells.clear()
                        walk(node.K, page, [])
                        cut_row[0] = []
                        for number in on_pages:
                            turn_table(number, out)
                            rest = "" if number == on_pages[0] else " continued"
                            emit(f"\n<{tag}{rest}{spoken_in}>", number, out)
                            for opened, closed, on in cut_cells:
                                words = _marked_as_cut(on.get(number, ""), min(on, default=0) < number, max(on, default=0) > number)
                                emit(f"{opened}{words}{closed}", number, out)
                            emit(f"</{tag}>\n", number, out)
                        marked.pop()
                        return
                    elif tag == "tr":
                        # A blank row has nothing to say where it is, and is
                        # heard after the row before it.
                        where = where if where is not None else table_page[0]
                        row_page[0] = where
                        if figure_descriptions and where is not None:
                            turn_table(where, out)
                    emit(f"\n<{tag}{spoken_in}>", where, out)
                    if node.get("/K") is not None:
                        walk(node.K, page, out)
                    emit(f"</{tag}>\n", table_page[0] if tag == "table" else where, out)
                marked.pop()
                return
            if "/ActualText" in node:
                where = page if page is not None else first_page(node)
                if role in BLOCK_ROLES:
                    emit(turned(said(str(node.ActualText)), where), where, out)
                    reader.last_read = None
                    emit(block_end, where, out)
                else:
                    text = reader.replaced(marked_refs(node, where), said(str(node.ActualText)))
                    emit(turned(text, where), where, out)
                return
            if figure_descriptions and role == "Figure" and str(node.get("/Alt") or "").strip():
                emit(
                    f"\n\n[Picture: {said(str(node.Alt).strip())}]\n\n",
                    page if page is not None else first_page(node), out,
                )
                reader.last_read = None
                return
            if role == "Artifact" or (
                role == "Figure" and not (figure_text and "/Alt" not in node)
            ):
                return
            kids = node.get("/K")
            is_list = markdown and role == "L"
            if is_list and figure_descriptions and after_list[0]:
                emit(f"\n\n{NEW_LIST}\n\n", page if page is not None else first_page(node), out)
            if is_list and not lists_around[0]:
                list_page[0] = None
            lists_around[0] += is_list
            contents_around[0] += role == "TOC"
            spoken_on.append(set())
            if kids is not None:
                walk(kids, page, out)
            pages = spoken_on.pop()
            spoken_on[-1] |= pages
            lists_around[0] -= is_list
            contents_around[0] -= role == "TOC"
            after_list[0] = after_list[0] or is_list
            if role in BLOCK_ROLES:
                where = page if page is not None else last_page[0]
                emit(block_end, where, out)
                # A block that runs over pages ends what was said on each.
                for other in pages - {where}:
                    page_blocks[other].append(block_end)
                reader.last_read = None

        def collect_replaced(node, page) -> None:
            if isinstance(node, pikepdf.Array):
                for kid in node:
                    collect_replaced(kid, page)
                return
            ref = marked_ref(node, page)
            if ref is not None:
                number, stream, mcid = ref
                if number is None:
                    return
                if number not in form_paths:
                    form_paths[number] = _form_paths(pdf.pages[number].obj)
                path = () if stream is None else form_paths[number].get(stream.objgen)
                if path is not None:
                    replaced[number].update(pages_text[number].marked.get((path, mcid), []))
                return
            if isinstance(node, pikepdf.Dictionary):
                if (page_key := pdf_page_key(node.get("/Pg"))) is not None:
                    page = page_index.get(page_key, page)
                collect_replaced(node.get("/K"), page)

        walk(root.get("/K"), None, blocks)
    text = "".join(blocks)
    return (
        _tidied(text) if markdown else re.sub(r"[ \t]+", " ", re.sub(r"\n\s*\n+", "\n\n", text)).strip(),
        ["".join(parts) if markdown else "".join(parts).strip() for parts in page_blocks],
        replaced,
        [{index for indices in page.marked.values() for index in indices} for page in pages_text],
    )
