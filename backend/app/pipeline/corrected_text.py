"""Put corrected words where every PDF reader finds them.

The tagger keeps the words that correct an element's text as the element's
/ActualText. Of the programs people read PDFs with, only some use it there
(tests with NVDA on 2026-12-23): Acrobat does, but Chrome and Apple's PDFKit
say the text the page draws, and Firefox says both.

A scan's text is drawn invisibly over its picture (rendering mode 3), so there
the corrected words can be the text: they take the place of the ones they
correct, in a font that draws nothing, and the element needs no /ActualText.
Words that are printed have to stay as they are drawn. Theirs are written on
the marked content as well, where Chrome looks for them.

Each page is read back afterwards. A correction that would no longer be heard
as it was, or that changes what is heard near it, is left as the tagger made it.
"""

from __future__ import annotations

import logging
import re
from collections import defaultdict
from dataclasses import dataclass, field, replace
from functools import cached_property
from itertools import pairwise
from pathlib import Path

import pikepdf
from rapidfuzz.distance import Levenshtein

from app.pipeline.fidelity import _pdf_text_sample
from app.pipeline.fonts.invisible import INVISIBLE, TEXT_SHOWING, blank_font, blank_width
from app.pipeline.page_glyphs import (
    MeasuredGlyph,
    MeasuredTextOp,
    PageGlyphs,
    PdfGlyphReader,
    StreamKey,
    union_bbox,
)
from app.pipeline.pdfium_text import read_page_text
from app.pipeline.tagger import TaggingResult
from app.pipeline.tagger_content_geometry import _extract_painted_regions
from app.pipeline.tagger_geometry import _mat_multiply
from app.pipeline.tagger_normalization import _save_pdf_for_viewer_compatibility
from app.services.pdf_inspection import inspection_pdf
from app.services.structure_text import BLOCK_ROLES, MarkedContentReader, _form_paths
from app.services.thread_work import to_thread

logger = logging.getLogger(__name__)

# A page's index and the content stream of that page's.
StreamAt = tuple[int, StreamKey]


@dataclass
class _Element:
    """A structure element, by its number in the tree's order, and the block
    of text it is in, or itself. Those inside one with /ActualText are not
    counted: it stands for all of them."""

    number: int
    node: pikepdf.Dictionary
    block: int
    # Its marked content and that of all inside it, in reading order.
    places: list[tuple[StreamAt, int]] = field(default_factory=list)
    # The elements inside it.
    inside: list[pikepdf.Dictionary] = field(default_factory=list)


@dataclass(frozen=True)
class _State:
    """What the operators before a string set that it is shown with."""

    font: tuple | None = None
    scaling: float = 100.0
    letters_apart: float = 0.0
    words_apart: float = 0.0
    # A Form XObject begins with its caller's, which is not known here.
    render: int | None = None


@dataclass
class _Shown:
    """A string shown in marked content."""

    at: StreamAt
    index: int
    state: _State
    measured: MeasuredTextOp
    follows: MeasuredTextOp | None = None

    def along(self, glyph: MeasuredGlyph) -> tuple[float, float]:
        """How far along the string's line a letter begins, from where the
        string does, and how far above the line."""
        a, b, c, d, e, f = self.measured.matrix
        x, y = glyph.at[0] - e, glyph.at[1] - f
        whole = a * d - b * c
        return (d * x - c * y) / whole - self.measured.start, (a * y - b * x) / whole

    def room(self) -> float:
        """How long the string is, or how far it is to the next one, if that
        begins before this one ends, as in some scans."""
        if self.follows is not None and self.follows.glyphs:
            along, above = self.along(self.follows.glyphs[0])
            if 0 < along < self.measured.advance and abs(above) < abs(float(self.state.font[1])) / 2:
                return along
        return self.measured.advance


@dataclass
class _Stream:
    owner: pikepdf.Object | pikepdf.Page
    instructions: list
    resources: pikepdf.Dictionary | None
    # The strings under each marked-content ID, and where it begins and ends.
    shown: dict[int, list[_Shown]] = field(default_factory=lambda: defaultdict(list))
    begins: dict[int, int] = field(default_factory=dict)
    ends: dict[int, int] = field(default_factory=dict)
    # What is written instead of an instruction.
    instead: dict[int, list] = field(default_factory=dict)

    @cached_property
    def blank(self) -> pikepdf.Name:
        """The name the blank font has here, once it is used."""
        fonts, number = self.resources.get("/Font") or {}, 0
        while f"/Blank{number}" in fonts:
            number += 1
        return pikepdf.Name(f"/Blank{number}")


def put_corrected_words_in_text(pdf_path: Path) -> int:
    """Rewrite a tagged file so (see above). Returns how many corrections are
    now in its text or on its marked content."""
    with inspection_pdf(pdf_path) as pdf:
        wanted = {element.number for element in _corrections(pdf)}
    rewritten = pdf_path.with_name(f"{pdf_path.name}.corrected")
    try:
        while written := _write(pdf_path, rewritten, wanted):
            if not (changed := _changed(pdf_path, rewritten, written)):
                rewritten.replace(pdf_path)
                return len(written)
            wanted = written - changed
        return 0
    finally:
        rewritten.unlink(missing_ok=True)


def _kids(node: pikepdf.Object) -> list:
    kids = node.get("/K")
    return list(kids) if isinstance(kids, pikepdf.Array) else [] if kids is None else [kids]


def _is_corrected(node: pikepdf.Dictionary) -> bool:
    """Whether an element has words that correct its text. A picture's say what
    it shows, not what is written in it."""
    return "/ActualText" in node and node.get("/S") != "/Figure"


def _corrections(pdf: pikepdf.Pdf, pages_of: dict[int, set[int]] | None = None) -> list[_Element]:
    """The elements whose words are corrected, but for one inside another: the
    outer one's words stand for both. ``pages_of`` is given the pages each block
    of text is on, corrected or not."""
    page_index = {page.obj.objgen: index for index, page in enumerate(pdf.pages)}
    paths: dict[int, dict[tuple[int, int], StreamKey]] = {}
    found: list[_Element] = []
    number = 0
    # Without recursion: a tag tree can be deeper than Python's stack.
    stack: list[tuple] = [(kid, None, None, None) for kid in _kids(pdf.Root.get("/StructTreeRoot") or pikepdf.Dictionary())]
    stack.reverse()
    while stack:
        node, page, block, inside = stack.pop()
        if isinstance(node, pikepdf.Dictionary) and "/Pg" in node:
            page = page_index.get(node.Pg.objgen)
        if isinstance(node, int) or node.get("/Type") == "/MCR":
            if pages_of is not None and page is not None and block is not None:
                pages_of.setdefault(block, set()).add(page)
            path: StreamKey | None = ()
            if not isinstance(node, int) and (stream := node.get("/Stm")) is not None and page is not None:
                if page not in paths:
                    paths[page] = _form_paths(pdf.pages[page].obj)
                path = paths[page].get(stream.objgen)
            if inside is not None and page is not None and path is not None:
                inside.places.append(((page, path), int(node if isinstance(node, int) else node.MCID)))
            continue
        if not isinstance(node, pikepdf.Dictionary) or node.get("/Type") == "/OBJR":
            continue
        if inside is not None:
            inside.inside.append(node)
        else:
            corrected = _is_corrected(node)
            if str(node.get("/S")).lstrip("/") in BLOCK_ROLES or (corrected and block is None):
                block = number
            if corrected:
                inside = _Element(number, node, block)
                found.append(inside)
            number += 1
        stack.extend((kid, page, block, inside) for kid in reversed(_kids(node)))
    return [element for element in found if element.places and _words(element.node)]


def _words(node: pikepdf.Dictionary) -> list[str]:
    # A font cannot say that a code is one of these (ISO 14289-1, 7.21.7).
    return "".join(
        " " if letter < " " or letter in "\ufeff\ufffe" else letter for letter in str(node.ActualText)
    ).split()


def _read_stream(owner, at: StreamAt, ops: list[MeasuredTextOp]) -> _Stream | None:
    """A content stream's strings by their marked content, or None if they
    cannot be paired with where they are drawn."""
    try:
        instructions = list(pikepdf.parse_content_stream(owner))
    except pikepdf.PdfError:
        return None
    if sum(str(instruction.operator) in TEXT_SHOWING for instruction in instructions) != len(ops):
        return None
    resources = (owner if at[1] else owner.obj).get("/Resources")
    stream = _Stream(owner, instructions, resources if isinstance(resources, pikepdf.Dictionary) else None)
    measured = pairwise([*ops, None])
    state = _State(render=None if at[1] else 0)
    saved: list[_State] = []
    marked: list[int | None] = []
    for index, instruction in enumerate(instructions):
        operator, operands = str(instruction.operator), list(instruction.operands)
        if operator == "q":
            saved.append(state)
        elif operator == "Q" and saved:
            state = saved.pop()
        elif operator == "Tf":
            state = replace(state, font=tuple(operands))
        elif operator == "gs":
            # It can set a font, which Tf cannot set again by its name.
            state = replace(state, font=None)
        elif operator == "Tz":
            state = replace(state, scaling=float(operands[0]))
        elif operator == "Tc":
            state = replace(state, letters_apart=float(operands[0]))
        elif operator == "Tw":
            state = replace(state, words_apart=float(operands[0]))
        elif operator == "Tr":
            state = replace(state, render=int(operands[0]))
        elif operator in {"BDC", "BMC"}:
            properties = operands[1] if len(operands) > 1 else None
            mcid = properties.get("/MCID") if isinstance(properties, pikepdf.Dictionary) else None
            marked.append(None if mcid is None else int(mcid))
            if mcid is not None:
                stream.begins[int(mcid)] = index
        elif operator == "EMC" and marked:
            if (mcid := marked.pop()) is not None:
                stream.ends[mcid] = index
        elif operator in TEXT_SHOWING:
            if operator == '"':
                state = replace(state, words_apart=float(operands[0]), letters_apart=float(operands[1]))
            shown = _Shown(at, index, state, *next(measured))
            mcid = next((number for number in reversed(marked) if number is not None), None)
            if mcid is not None and shown.measured.glyphs:
                stream.shown[mcid].append(shown)
    return stream


def _write(source: Path, target: Path, wanted: set[int]) -> set[int]:
    """Write the ``wanted`` corrections into the file's text. Returns those that
    could be."""
    written: set[int] = set()
    read: dict[int, PageGlyphs] = {}
    streams: dict[StreamAt, _Stream | None] = {}
    # The code each letter has in the blank font.
    letters: dict[str, int] = {}
    with pikepdf.open(source) as pdf, PdfGlyphReader(source, read) as glyphs:
        corrections = [element for element in _corrections(pdf) if element.number in wanted]
        last = {at: element.number for element in corrections for at, _ in element.places}
        font = pdf.make_indirect(pikepdf.Dictionary())
        for element in corrections:
            for at in {at for at, _ in element.places} - streams.keys():
                page = pdf.pages[at[0]]
                forms = {path: objgen for objgen, path in _form_paths(page.obj).items()}
                owner = pdf.get_object(forms[at[1]]) if at[1] else page
                streams[at] = _read_stream(owner, at, glyphs.page(at[0]).ops.get(at[1], []))
            if _write_one(element, streams, letters):
                written.add(element.number)
                if element.inside and "/ActualText" not in element.node:
                    _take_in(pdf, element.node)
            # Pages can be many, and what is read of each is large.
            for at in [at for at in streams if last[at] == element.number]:
                if (stream := streams.pop(at)) is not None and stream.instead:
                    _rewrite(pdf, stream, font)
                if not any(page == at[0] for page, _ in streams):
                    read.pop(at[0], None)
        if letters:
            for key, value in blank_font(pdf, "".join(letters)).items():
                font[key] = value
        if written:
            _save_pdf_for_viewer_compatibility(pdf, target)
    return written


def _write_one(element: _Element, streams: dict[StreamAt, _Stream | None], letters: dict[str, int]) -> bool:
    places = [(stream, mcid) for at, mcid in element.places if (stream := streams[at]) is not None]
    if len(places) < len(element.places):
        return False
    words = _words(element.node)
    pieces = [(stream, mcid, stream.shown[mcid]) for stream, mcid in places if stream.shown.get(mcid)]
    shown = [(stream, each) for stream, _, strings in pieces for each in strings]
    if not all(_can_be_replaced(stream, each) for stream, each in shown):
        return not any("/ActualText" in node for node in element.inside) and _mark_text(words, pieces)
    # A link or a form field has to stay in the element made for it.
    if any(isinstance(kid, pikepdf.Dictionary) and kid.get("/Type") == "/OBJR"
           for node in element.inside for kid in _kids(node)):
        return False
    if shown:
        _replace_text(words, shown, letters)
    elif not any(_write_over(words, stream, mcid, letters) for stream, mcid in places):
        return False
    del element.node["/ActualText"]
    return True


def _take_in(pdf: pikepdf.Pdf, node: pikepdf.Dictionary) -> None:
    """Put the marked content of the elements inside one directly in it, without
    them. Its /ActualText stood for them all, so none of them was heard, and
    with the words moved some would be heard as empty."""
    parents = pikepdf.NumberTree(pdf.Root.StructTreeRoot.ParentTree)
    kids: list = []
    stack = [(kid, node.get("/Pg"), False) for kid in reversed(_kids(node))]
    while stack:
        kid, page, inside = stack.pop()
        if isinstance(kid, pikepdf.Dictionary) and kid.get("/Type") not in {"/MCR", "/OBJR"}:
            page = kid.get("/Pg", page)
            stack.extend((each, page, True) for each in reversed(_kids(kid)))
            continue
        if inside:
            if isinstance(kid, int):
                kid = pikepdf.Dictionary(Type=pikepdf.Name.MCR, MCID=kid)
            if "/Pg" not in kid:
                kid.Pg = page
            parents[int(kid.get("/Stm", kid.Pg).StructParents)][int(kid.MCID)] = node
        kids.append(kid)
    node.K = pikepdf.Array(kids)


def _rewrite(pdf: pikepdf.Pdf, stream: _Stream, font: pikepdf.Object) -> None:
    data = pikepdf.unparse_content_stream([
        part for index, instruction in enumerate(stream.instructions)
        for part in stream.instead.get(index, (instruction,))
    ])
    if "blank" in vars(stream):
        if "/Font" not in stream.resources:
            stream.resources["/Font"] = pikepdf.Dictionary()
        stream.resources.Font[stream.blank] = font
    if isinstance(stream.owner, pikepdf.Page):
        stream.owner.obj["/Contents"] = pdf.make_stream(data)
    else:
        stream.owner.write(data)


def _can_be_replaced(stream: _Stream, shown: _Shown) -> bool:
    """Whether a string draws nothing, and what follows it can go on as if it
    had not been changed."""
    state = shown.state
    return (
        state.render == INVISIBLE and stream.resources is not None and shown.measured.matrix is not None
        and state.font is not None and bool(float(state.font[1])) and bool(state.scaling)
    )


def _where(parts: list[str], texts: list[str]) -> list[tuple[int, int] | None]:
    """Where each part of a correction, a word or a letter, begins in the
    ``texts`` it corrects: in which of them, and at which of its letters. It
    is found by the fewest changes of letters that make the one of the other.
    None for a part that is new."""
    old = [(number, at) for number, text in enumerate(texts) for at in range(len(text) + 1)]
    new = "".join(parts)
    came_from: list[int | None] = [None] * len(new)
    for change in Levenshtein.opcodes(" ".join(texts), new):
        if change.tag in {"equal", "replace"}:
            came_from[change.dest_start : change.dest_end] = range(change.src_start, change.src_end)
    where: list[tuple[int, int] | None] = []
    at = 0
    for part in parts:
        inside: dict[int, list[int]] = defaultdict(list)
        for source in came_from[at : at + len(part.rstrip())]:
            if source is not None and old[source][1] < len(texts[old[source][0]]):
                inside[old[source][0]].append(old[source][1])
        # A word broken over two lines goes where most of it was.
        most = max(inside, key=lambda number: len(inside[number]), default=None)
        where.append(None if most is None else (most, inside[most][0]))
        at += len(part)
    return where


def _parted(words: list[str], ends_apart: bool = False) -> list[str]:
    """The words, each with the space after it."""
    return [*(f"{word} " for word in words[:-1]), words[-1] + " " * ends_apart]


def _replace_text(words: list[str], shown: list[tuple[_Stream, _Shown]], letters: dict[str, int]) -> None:
    """Show the words, unseen, in place of the strings, each where the one it
    corrects was."""
    texts, glyph_of = [], []
    for _, each in shown:
        texts.append("".join(glyph.text for glyph in each.measured.glyphs))
        glyph_of.append([number for number, glyph in enumerate(each.measured.glyphs) for _ in glyph.text])
    # What each string becomes: words, and where along it each begins if known.
    become: list[list[tuple[str, float | None]]] = [[] for _ in shown]
    parts = _parted(words, texts[-1][-1:].isspace())
    where = _where(parts, [text.rstrip() for text in texts])
    into = next((stands[0] for stands in where if stands is not None), 0)
    for part, stands in zip(parts, where, strict=True):
        begins = None
        if stands is not None:
            into, first = stands
            string = shown[into][1]
            begins, _ = string.along(string.measured.glyphs[glyph_of[into][first]])
        become[into].append((part, begins))
    for (stream, each), own in zip(shown, become, strict=True):
        stream.instead[each.index] = _instead_of(each, stream, own, letters)


def _instead_of(
    shown: _Shown, stream: _Stream, words: list[tuple[str, float | None]], letters: dict[str, int]
) -> list:
    """The instructions that show words in place of a string, and leave what
    follows it where it was. As OCR programs write a line, each word is as
    wide as the room up to the next one, so that no reader finds a gap in it."""
    instruction = stream.instructions[shown.index]
    operator, operands = str(instruction.operator), list(instruction.operands)
    state, room = shown.state, shown.room()
    size = float(state.font[1])
    out: list = []

    def add(name: str, *values) -> None:
        out.append(pikepdf.ContentStreamInstruction(list(values), pikepdf.Operator(name)))

    if operator == '"':
        add("Tw", operands[0])
        add("Tc", operands[1])
    if operator in {"'", '"'}:
        add("T*")
    left = sum(len(text) for text, _ in words)
    usual = room / left if left else 0
    parts: list[tuple[str, float]] = []
    for text, begins in words:
        if not parts:
            parts.append((text, 0.0))
        # A new word is shown with the one before it. So is one that would leave
        # much less room than usual for that one or for itself and those after:
        # PDFium drops a letter that lies almost on another like it.
        elif (
            begins is not None and begins - parts[-1][1] > len(parts[-1][0]) * usual / 2
            and room - begins > left * usual / 2
        ):
            parts.append((text, begins))
        else:
            parts[-1] = (parts[-1][0] + text, parts[-1][1])
        left -= len(text)
    # The old font is set again last: Firefox takes a change of font for the end
    # of a run of text.
    add("Tf", stream.blank, state.font[1])
    if state.letters_apart:
        add("Tc", 0)
    at, scaling = 0.0, float(state.scaling)
    for (text, begins), (_, ends) in pairwise([*parts, ("", room)]):
        wide = blank_width(text) * size
        # Never without any width, though the string has none.
        scaling = max(round((ends - begins) / wide * 100, 3), 1)
        add("Tz", scaling)
        add("Tj", _coded(text, letters))
        at += wide * scaling / 100
    if moves := round((at - shown.measured.advance) * 1000 / (size * scaling / 100), 3):
        add("TJ", pikepdf.Array([moves]))
    add("Tf", *state.font)
    add("Tz", state.scaling)
    if state.letters_apart:
        add("Tc", state.letters_apart)
    return out


def _coded(text: str, letters: dict[str, int]) -> pikepdf.String:
    return pikepdf.String(b"".join(letters.setdefault(each, len(letters) + 1).to_bytes(2, "big") for each in text))


def _write_over(words: list[str], stream: _Stream, mcid: int, letters: dict[str, int]) -> bool:
    """Show the words, unseen, over what marked content draws without any
    text, such as a piece of the scan whose words were not recognized: in one
    line, as high and wide as it is."""
    drawn = [
        region for region in _extract_painted_regions(stream.instructions, stream.owner)
        if region.bbox and stream.begins[mcid] < region.start_idx and region.end_idx <= stream.ends.get(mcid, 0)
    ]
    if not drawn or stream.resources is None:
        return False
    box = union_bbox(region.bbox for region in drawn)
    a, b, c, d, e, f = drawn[-1].ctm
    if not (whole := a * d - b * c):
        return False
    text = "".join(_parted(words))
    # The font is 1.25 times as high as its size, a quarter of it below the line.
    size = (box["t"] - box["b"]) / 1.25
    back = (d / whole, -b / whole, -c / whole, a / whole, (c * f - d * e) / whole, (b * e - a * f) / whole)
    line = _mat_multiply((1, 0, 0, 1, box["l"], box["b"] + size / 4), back)
    wide = (box["r"] - box["l"]) / (blank_width(text) * size) * 100
    last = drawn[-1].end_idx - 1
    stream.instead[last] = [stream.instructions[last], *(
        pikepdf.ContentStreamInstruction(operands, pikepdf.Operator(operator)) for operands, operator in (
            ([], "q"), ([], "BT"), ([INVISIBLE], "Tr"), ([0], "Tc"), ([0], "Ts"), ([round(wide, 3)], "Tz"),
            ([stream.blank, round(size, 3)], "Tf"), ([round(value, 6) for value in line], "Tm"),
            ([_coded(text, letters)], "Tj"), ([], "ET"), ([], "Q"),
        )
    )]
    return True


def _mark_text(words: list[str], pieces: list[tuple[_Stream, int, list[_Shown]]]) -> bool:
    """Write the words on the marked content of the printed ones they correct,
    in parts where it is in pieces. Each must have some, as readers say the
    letters of one that has none, so that few words are parted by letter."""
    texts = ["".join(glyph.text for each in strings for glyph in each.measured.glyphs) for _, _, strings in pieces]
    # A piece that is only a space says nothing.
    pieces = [piece for piece, text in zip(pieces, texts, strict=True) if text.strip()]
    texts = [text for text in texts if text.strip()]
    parts = _parted(words)
    if len(parts) < len(pieces):
        parts = re.findall(r"\S\s*", "".join(parts))
    if not pieces or len(parts) < len(pieces):
        return False
    number, numbers = 0, []
    for stands in _where(parts, texts):
        number = number if stands is None else stands[0]
        numbers.append(number)
    begin = 0
    for number, (stream, mcid, _) in enumerate(pieces):
        after = len(pieces) - number - 1
        end = min(max(sum(own <= number for own in numbers), begin + 1), len(parts) - after) if after else len(parts)
        index = stream.begins[mcid]
        tag, properties = stream.instructions[index].operands
        properties = pikepdf.Dictionary(properties)
        properties["/ActualText"] = pikepdf.String("".join(parts[begin:end]))
        stream.instead[index] = [pikepdf.ContentStreamInstruction([tag, properties], pikepdf.Operator("BDC"))]
        begin = end
    return True


def _changed(before: Path, after: Path, written: set[int]) -> set[int]:
    """Those of the ``written`` corrections in a block of text that is no longer
    heard as it was. If there are none, those on a page where another block is
    not."""
    pages_of: dict[int, set[int]] = {}
    with inspection_pdf(before) as pdf:
        blocks = {element.number: element.block for element in _corrections(pdf, pages_of) if element.number in written}
    pages = set().union(*(pages_of[block] for block in blocks.values()))
    near = {block for block, own in pages_of.items() if own & pages}
    said, says = _readings(before, near, set()), _readings(after, near, written)
    changed = {block for block in near if said[block] != says[block]}
    if own := {number for number, block in blocks.items() if block in changed}:
        return own
    pages = set().union(*(pages_of[block] for block in changed))
    return {number for number, block in blocks.items() if pages_of[block] & pages}


def _readings(path: Path, blocks: set[int], corrected: set[int]) -> dict[int, tuple[list[str], list[str]]]:
    """The words of each of the ``blocks``, and the types of the elements in it
    that are heard. The text of the ``corrected`` elements is read, not the
    /ActualText on their tags."""
    with PdfGlyphReader(path) as glyphs, inspection_pdf(path) as pdf:
        page_index = {page.obj.objgen: index for index, page in enumerate(pdf.pages)}
        found: dict[int, tuple[pikepdf.Dictionary, int | None]] = {}
        numbers: dict[tuple[int, int], int] = {}
        count = 0
        stack = [(kid, None) for kid in reversed(_kids(pdf.Root.StructTreeRoot))]
        while stack:
            node, page = stack.pop()
            if not isinstance(node, pikepdf.Dictionary) or node.get("/Type") in {"/MCR", "/OBJR"}:
                continue
            page = page_index.get(node.Pg.objgen) if "/Pg" in node else page
            if count in blocks:
                found[count] = (node, page)
            numbers[node.objgen] = count
            count += 1
            if not _is_corrected(node):
                stack.extend((kid, page) for kid in reversed(_kids(node)))

        def content(node, page) -> list[tuple[int | None, pikepdf.Object | None, int]]:
            if isinstance(node, int):
                return [(page, None, node)]
            page = page_index.get(node.Pg.objgen) if "/Pg" in node else page
            if node.get("/Type") == "/MCR":
                return [(page, node.get("/Stm"), int(node.MCID))]
            return [] if node.get("/Type") == "/OBJR" else [ref for kid in _kids(node) for ref in content(kid, page)]

        pages = {page for node, page in found.values() for page, _, _ in content(node, page) if page is not None}
        reader = MarkedContentReader(pdf, glyphs, read_page_text(path, pages))
        for page_text in reader.pages_text:
            page_text.line_end_hyphens = True

        def said(node, page, types: list[str]) -> str:
            if "/ActualText" in node:
                types = []
            parts = []
            for kid in _kids(node):
                if isinstance(kid, int) or kid.get("/Type") == "/MCR":
                    [(at, stream, mcid)] = content(kid, page)
                    parts.append((reader.read(at, stream, mcid) if at is not None else None) or "")
                elif kid.get("/Type") != "/OBJR":
                    at = page_index.get(kid.Pg.objgen) if "/Pg" in kid else page
                    types.append(str(kid.get("/S")))
                    if "/ActualText" in kid and numbers[kid.objgen] not in corrected:
                        parts.append(reader.replaced(content(kid, at), " ".join(_words(kid))))
                    elif str(kid.get("/S")).lstrip("/") in BLOCK_ROLES:
                        reader.last_read = None
                        parts.append(f"\n{said(kid, at, types)}\n")
                        reader.last_read = None
                    else:
                        parts.append(said(kid, at, types))
            return "".join(parts)

        readings = {}
        for number, (node, page) in found.items():
            reader.last_read = None
            types: list[str] = []
            itself = "/ActualText" in node and number not in corrected
            readings[number] = (_words(node) if itself else said(node, page, types).split(), types)
        return readings


async def finish_corrections(tagging: TaggingResult, structure_json: dict) -> None:
    """Do this to a tagged file that a model-led plan was made into, before it
    is checked and given out."""
    if not structure_json.get("plan_decided"):
        return
    path = Path(tagging.output_path)
    tagging.text_as_tagged = (await to_thread(_pdf_text_sample, path))[0]
    try:
        written = await to_thread(put_corrected_words_in_text, path)
        logger.info("Wrote %s corrections into the text of %s", written, path.name)
    except Exception:  # noqa: BLE001 - as tagged, the file still has them
        logger.warning("Could not write corrections into the text of %s", path.name, exc_info=True)
