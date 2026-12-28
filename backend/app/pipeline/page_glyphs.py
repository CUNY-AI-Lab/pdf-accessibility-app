"""The glyphs a PDF page draws, read by pdfminer.

One pass over a page records every glyph with where it lands, the content
stream and text-showing operator (``Tj``, ``TJ``, ``'``, ``"``) that drew it,
the ``TJ`` array element it came from, and the marked content around it.
From that:

- the tagger gets each text-showing operator's text and position, per
  content stream, in the order its parsed instructions show them
  (``PageGlyphs.ops``);
- the screen-reader reader gets what each marked-content ID reads as: its
  glyphs, with marked content that carries ``/ActualText`` read as that text
  instead (``PageGlyphs.marked``, ISO 32000-1, 14.9.4).

pdfminer interprets the whole text state (text and line matrices, leading,
font widths, ``TJ`` offsets, character and word spacing, horizontal scaling,
rise) and decodes text through each font's encoding and ToUnicode map. A
content stream is keyed by the names of the Form XObjects drawn to reach it
from the page (``()`` for the page's own content), which does not depend on
object numbers. Coordinates are raw user space (no MediaBox offset or page
rotation), the frame the tagger's structure elements use.
"""

from __future__ import annotations

import logging
import math
from collections import defaultdict
from collections.abc import Iterable
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from functools import cached_property
from pathlib import Path
from typing import Any

import pikepdf
from pdfminer.cmapdb import IdentityCMap, IdentityCMapByte
from pdfminer.converter import PDFLayoutAnalyzer
from pdfminer.layout import LTChar
from pdfminer.pdfdocument import PDFDocument, PDFNoPageLabels
from pdfminer.pdffont import PDFSimpleFont, PDFType1Font, PDFType3Font
from pdfminer.pdfinterp import PDFPageInterpreter, PDFResourceManager
from pdfminer.pdfpage import PDFPage
from pdfminer.pdfparser import PDFParser
from pdfminer.pdftypes import (
    PDFStream,
    dict_value,
    int_value,
    list_value,
    resolve_all,
    stream_value,
)
from pdfminer.psparser import literal_name
from pdfminer.utils import Matrix, apply_matrix_pt, decode_text, mult_matrix

from app.pipeline.pdf_repair import pdfminer_readable

logger = logging.getLogger(__name__)

IDENTITY = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)

# Where the box of a letter standing on the line begins, in parts of the type
# size, for the box's middle to be that of a small letter (which is 0.45 high in
# Times, 0.47 in Calibri and Cambria): a place all letters have ink around.
_ON_THE_LINE = 0.46 / 2 - 0.5


def _box_begins(font) -> float:
    """Where the box of a font's letters, as high as the type size, begins. They
    stand on the line, unless the font's symbols are all higher or lower, as
    TeX's large brackets, which hang from it. A font's /Ascent and /Descent are for its tallest and
    deepest symbol, not its letters: Cambria's are three times the type size up
    and two and a half down."""
    lowest, top = font.get_descent(), font.get_ascent()
    if not lowest and not top:
        return _ON_THE_LINE
    highest = top - 1
    if highest < lowest:
        return (lowest + highest) / 2
    return min(max(_ON_THE_LINE, lowest), highest)


# Names of the Form XObjects drawn to reach a content stream, without the
# leading slash; () is the page's own content.
StreamKey = tuple[str, ...]


@dataclass(frozen=True)
class MeasuredGlyph:
    text: str
    bbox: dict[str, float]
    # Index of the TJ array element that drew the glyph (0 for Tj, ', ").
    element: int = 0
    # The glyph's code: its byte span in that string, so a string can be cut
    # between glyphs.
    code: tuple[int, int] = (0, 0)
    # Quarter turns counterclockwise of the direction its text runs, from
    # its text rendering matrix: 1 for a page drawn sideways to be shown
    # upright by /Rotate 90.
    turn: int = 0
    font_name: str = ""
    font_size: float = 0.0
    # Whether its string was drawn here before (see _mark_repeats).
    again: bool = False
    # The point it is drawn at, where its baseline begins.
    at: tuple[float, float] | None = None


def _upright(box: dict[str, float], turn: int) -> dict[str, float]:
    """A user-space box turned so that text running `turn` quarter turns
    counterclockwise (see MeasuredGlyph.turn) runs left to right."""
    left, bottom, right, top = box["l"], box["b"], box["r"], box["t"]
    if turn == 1:
        return {"l": bottom, "b": -right, "r": top, "t": -left}
    if turn == 2:
        return {"l": -right, "b": -top, "r": -left, "t": -bottom}
    if turn == 3:
        return {"l": -top, "b": left, "r": -bottom, "t": right}
    return box


# pdfminer's word rule (LAParams.word_margin): characters farther apart than
# this share of the larger one's size are separate words.
WORD_MARGIN = 0.1


def _word_break(before: dict[str, float], after: dict[str, float]) -> bool:
    """Whether a word ends between two glyphs drawn one after the other: the
    second is on another line, or past the first by more than WORD_MARGIN of
    its size, or well back from it."""
    if not after["b"] <= (before["b"] + before["t"]) / 2 <= after["t"]:
        return True
    size = max(before["r"] - before["l"], before["t"] - before["b"])
    gap = after["l"] - before["r"]
    return gap > WORD_MARGIN * size or gap < -size


def word_ends_between(before: MeasuredGlyph, after: MeasuredGlyph) -> bool:
    """Whether two letters are of separate words: a space is one of them, or
    they are drawn apart."""
    return (
        not before.text.strip()
        or not after.text.strip()
        or before.turn != after.turn
        or _word_break(_upright(before.bbox, after.turn), _upright(after.bbox, after.turn))
    )


def code_spans(font, string: bytes) -> list[tuple[int, int]]:
    """The byte span of each glyph code in a string, as the font reads it:
    one byte for a simple font, two for an Identity CMap, and otherwise
    wherever decoding a longer prefix yields another code."""
    if isinstance(font, PDFSimpleFont) or isinstance(getattr(font, "cmap", None), IdentityCMapByte):
        width = 1
    elif isinstance(getattr(font, "cmap", None), IdentityCMap):
        width = 2
    else:
        spans: list[tuple[int, int]] = []
        start = seen = 0
        for end in range(1, len(string) + 1):
            count = len(list(font.decode(string[:end])))
            if count > seen:
                spans.append((start, end))
                start, seen = end, count
        return spans
    return [(i, i + width) for i in range(0, len(string) - width + 1, width)]


def is_in_passage(passage: dict[str, Any], at: tuple[float, float] | None) -> bool:
    """Whether a letter inside a passage's boxes, or a table cell's, is its own.
    Where other words are drawn inside them too, over its own or between them,
    the passage has the points its own ``letters`` are drawn at and those of
    the ``other_letters``, and the letter is of the nearer. PDF readers
    measure a letter's box each in its own way, but the point is the file's."""
    if at is None or not (others := passage.get("other_letters")):
        return True

    def nearest(letters: list[dict[str, float]]) -> float:
        return min(math.hypot(letter["l"] - at[0], letter["b"] - at[1]) for letter in letters)

    return nearest(passage["letters"]) <= nearest(others)


def union_bbox(boxes: Iterable[dict[str, float]]) -> dict[str, float] | None:
    boxes = list(boxes)
    if not boxes:
        return None
    return {
        "l": min(box["l"] for box in boxes),
        "b": min(box["b"] for box in boxes),
        "r": max(box["r"] for box in boxes),
        "t": max(box["t"] for box in boxes),
    }


def separated(previous: MeasuredGlyph, glyph: MeasuredGlyph) -> bool:
    """Whether a word break falls between two glyphs drawn one after the
    other: a new line, or a gap wider than 0.15 em."""
    size = max(glyph.bbox["t"] - glyph.bbox["b"], previous.bbox["t"] - previous.bbox["b"], 1.0)
    new_line = abs(glyph.bbox["b"] - previous.bbox["b"]) > 0.5 * size
    return new_line or glyph.bbox["l"] - previous.bbox["r"] > 0.15 * size


def join_glyphs(items: Iterable[MeasuredGlyph | str]) -> str:
    """Glyph text in drawing order, with a space at word breaks (many PDFs
    space words with TJ offsets, not space glyphs). A string item, an
    /ActualText, stands as its own word."""
    parts: list[str] = []
    previous: MeasuredGlyph | None = None
    for item in items:
        glyph = None if isinstance(item, str) else item
        if (
            parts
            and not parts[-1].endswith(" ")
            and (glyph is None or previous is None or separated(previous, glyph))
        ):
            parts.append(" ")
        parts.append(item if glyph is None else glyph.text)
        previous = glyph
    return "".join(parts)


@dataclass
class MeasuredTextOp:
    glyphs: list[MeasuredGlyph] = field(default_factory=list)
    # Its text matrix, on the page, how far along it the string begins and how
    # far the string moves what is drawn after it; None for one written
    # downwards.
    matrix: Matrix | None = None
    start: float = 0.0
    advance: float = 0.0

    @property
    def text(self) -> str:
        return join_glyphs(self.glyphs)

    @property
    def bbox(self) -> dict[str, float] | None:
        return union_bbox(glyph.bbox for glyph in self.glyphs)


@dataclass
class PageGlyphs:
    # Text-showing operators per content stream, in content order.
    ops: dict[StreamKey, list[MeasuredTextOp]] = field(default_factory=dict)
    # What each marked-content ID reads as, keyed by (stream, MCID).
    marked: dict[tuple[StreamKey, int], list[MeasuredGlyph | str]] = field(
        default_factory=lambda: defaultdict(list)
    )


@dataclass
class _MarkedContent:
    stream: StreamKey
    mcid: int | None
    # Read as /ActualText, here or in enclosing marked content.
    replaced: bool
    # Glyphs are kept only on a stream's first drawing.
    recording: bool


def _advance(textstate, seq) -> float:
    """How far a string moves what is drawn after it (ISO 32000-1, 9.4.4)."""
    font, across = textstate.font, 0.0
    for part in seq:
        if isinstance(part, (int, float)):
            across -= part / 1000 * textstate.fontsize
        elif isinstance(part, bytes):
            for cid in font.decode(part):
                across += font.char_width(cid) * textstate.fontsize + textstate.charspace
                if cid == 32 and not font.is_multibyte():
                    across += textstate.wordspace
    return across * textstate.scaling * 0.01


class _Recorder(PDFLayoutAnalyzer):
    def __init__(self, manager: PDFResourceManager) -> None:
        super().__init__(manager, laparams=None)
        self.page = PageGlyphs()
        self.streams: list[tuple[StreamKey, bool]] = []
        self.form_name: str | None = None
        self.marked: list[_MarkedContent] = []
        self.op: MeasuredTextOp | None = None
        self.op_elements: list[tuple[int, tuple[int, int]]] = []

    def enter_stream(self) -> None:
        key: StreamKey = (
            (*self.streams[-1][0], self.form_name)
            if self.streams and self.form_name is not None
            else ()
        )
        self.form_name = None
        # A form drawn more than once is recorded on its first drawing.
        recording = key not in self.page.ops
        if recording:
            self.page.ops[key] = []
        self.streams.append((key, recording))

    def leave_stream(self) -> None:
        self.streams.pop()

    def _target(self) -> _MarkedContent | None:
        return next((entry for entry in reversed(self.marked) if entry.mcid is not None), None)

    def begin_tag(self, tag, props=None) -> None:
        props = props if isinstance(props, dict) else {}
        mcid = props.get("MCID")
        actual_text = props.get("ActualText")
        enclosing_replaced = bool(self.marked) and self.marked[-1].replaced
        stream, recording = self.streams[-1]
        self.marked.append(
            _MarkedContent(
                stream=stream,
                mcid=int(mcid) if isinstance(mcid, int) else None,
                replaced=enclosing_replaced or actual_text is not None,
                recording=recording,
            )
        )
        target = self._target()
        if actual_text is not None and not enclosing_replaced and target and target.recording:
            text = decode_text(actual_text) if isinstance(actual_text, bytes) else str(actual_text)
            self.page.marked[(target.stream, target.mcid)].append(text)

    def end_tag(self) -> None:
        if self.marked:
            self.marked.pop()

    def begin_text_op(self, seq, font) -> None:
        self.op = MeasuredTextOp()
        stream, recording = self.streams[-1]
        if recording:
            self.page.ops[stream].append(self.op)
        # The TJ element and code span of each glyph pdfminer will draw, in
        # order.
        self.op_elements = [
            (index, span)
            for index, element in enumerate(seq)
            if isinstance(element, bytes) and font is not None
            for span in code_spans(font, element)
        ]

    def render_string(self, textstate, seq, ncs, graphicstate) -> None:
        font = textstate.font
        if self.op is not None and not font.is_vertical():
            self.op.matrix = mult_matrix(textstate.matrix, self.ctm)
            self.op.start = textstate.linematrix[0]
            self.op.advance = _advance(textstate, seq)
        super().render_string(textstate, seq, ncs, graphicstate)

    def render_char(self, matrix, font, fontsize, scaling, rise, cid, ncs, graphicstate):
        advance = super().render_char(matrix, font, fontsize, scaling, rise, cid, ncs, graphicstate)
        char = self.cur_item._objs[-1]
        if not isinstance(char, LTChar) or self.op is None:
            return advance
        bbox = {"l": char.x0, "b": char.y0, "r": char.x1, "t": char.y1}
        if isinstance(font, PDFType3Font):
            # Type 3 glyphs use the font's own coordinate system, which
            # need not be the usual 1000 units per em. LTChar assumes an
            # em-high box; with bitmap TeX fonts that can be 0.24 points
            # tall, entirely below the ink. Use the transformed FontBBox
            # height while keeping the measured advance for word spacing.
            corners = [
                apply_matrix_pt(font.matrix, (x, y))
                for x in (font.bbox[0], font.bbox[2])
                for y in (font.bbox[1], font.bbox[3])
            ]
            bottom = min(y for _, y in corners) * fontsize + rise
            top = max(y for _, y in corners) * fontsize + rise
        else:
            bottom = _box_begins(font) * fontsize + rise
            top = bottom + fontsize
        if not font.is_vertical():
            points = [
                apply_matrix_pt(matrix, (x, y))
                for x in (0, char.adv)
                for y in (bottom, top)
            ]
            bbox = {
                "l": min(x for x, _ in points), "r": max(x for x, _ in points),
                "b": min(y for _, y in points), "t": max(y for _, y in points),
            }
        element, code = self.op_elements[len(self.op.glyphs)]
        glyph = MeasuredGlyph(
            text=char.get_text(),
            font_name=char.fontname,
            font_size=abs(fontsize) * math.hypot(matrix[2], matrix[3]),
            bbox=bbox,
            element=element,
            code=code,
            turn=round(math.atan2(char.matrix[1], char.matrix[0]) / (math.pi / 2)) % 4,
            at=apply_matrix_pt(matrix, (0, rise)),
        )
        self.op.glyphs.append(glyph)
        target = self._target()
        replaced = bool(self.marked) and self.marked[-1].replaced
        if target and target.recording and not replaced:
            self.page.marked[(target.stream, target.mcid)].append(glyph)
        return advance

    def receive_layout(self, ltpage) -> None:
        return None


# What places and draws text, marks content, and draws forms. Nothing that
# draws or clips a path, sets a color or places an inline image moves a glyph.
TEXT_OPERATORS = "q Q cm Do BT ET Tc Tw Tz TL Tf Tr Ts Td TD Tm T* Tj TJ ' \" BMC BDC EMC"


def _text_only(streams) -> list[PDFStream]:
    """The streams without their drawing, which can be most of a page and
    which pdfminer would step through in Python. As they are read as one, the
    first gets what all of them hold."""
    streams = [stream_value(stream) for stream in streams]
    data = b"\n".join(stream.get_data() for stream in streams)
    with pikepdf.new() as holder:
        try:
            kept = pikepdf.parse_content_stream(holder.make_stream(data), TEXT_OPERATORS)
        except pikepdf.PdfError:
            return streams
        data = pikepdf.unparse_content_stream(kept)
    for number, stream in enumerate(streams):
        streams[number] = PDFStream({}, b"" if number else data)
        streams[number].set_objid(stream.objid, stream.genno)
    return streams


class _Interpreter(PDFPageInterpreter):
    device: _Recorder

    def execute(self, streams) -> None:
        super().execute(_text_only(streams))

    def render_contents(self, resources, streams, ctm=IDENTITY) -> None:
        self.device.enter_stream()
        try:
            super().render_contents(resources, streams, ctm=ctm)
        finally:
            self.device.leave_stream()

    def do_Do(self, xobjid_arg) -> None:
        self.device.form_name = literal_name(xobjid_arg)
        try:
            super().do_Do(xobjid_arg)
        finally:
            self.device.form_name = None

    def do_TJ(self, seq) -> None:
        # Every text-showing operator comes through here (Tj, ' and " call
        # it), and is counted even when it draws nothing.
        self.device.begin_text_op(seq, self.textstate.font)
        super().do_TJ(seq)

    def process_page(self, page: PDFPage) -> None:
        self.device.begin_page(page, IDENTITY)
        self.render_contents(page.resources, page.contents, ctm=IDENTITY)
        self.device.end_page(page)


class _Fonts(PDFResourceManager):
    def get_font(self, objid, spec):
        """A Type 3 font's box is its own; its descriptor, where pdfminer looks
        for it, may have none, and its glyphs would then have no height."""
        if spec and literal_name(spec.get("Subtype")) == "Type3" and "FontDescriptor" in spec and "FontBBox" in spec:
            descriptor = {**dict_value(spec["FontDescriptor"]), "FontBBox": spec["FontBBox"]}
            spec = {**spec, "FontDescriptor": descriptor}
        font = super().get_font(objid, spec)
        # pdfminer measures a standard font, such as Times-Roman, by a table of
        # its own, which has no width for a tab. The file's widths come first
        # (ISO 32000-1, 9.6.2.2).
        if spec and isinstance(font, PDFType1Font) and "Widths" in spec:
            first = int_value(spec.get("FirstChar", 0))
            font.widths = {**font.widths, **dict(enumerate(resolve_all(list_value(spec["Widths"])), first))}
        return font


class _UnlabeledDocument(PDFDocument):
    """Page labels are never needed here, and pdfminer fails on some."""

    def get_page_labels(self):
        raise PDFNoPageLabels


def _mark_repeats(page: PageGlyphs) -> None:
    """Mark each string drawn again over itself, as is done to make text look
    bold: the same characters in the same font and size, moved by less than a
    third of a character. It is one text, as PDFium (IsSameTextObject) and
    PDFBox (suppressDuplicateOverlappingText) also take it."""
    drawn: dict[tuple, list[list[MeasuredGlyph]]] = defaultdict(list)
    for op in (op for ops in page.ops.values() for op in ops):
        if not any(glyph.text.strip() for glyph in op.glyphs):
            continue
        before = drawn[tuple((g.text, g.font_name, round(g.font_size, 2)) for g in op.glyphs)]
        near = min(
            sum(g.bbox[end] - g.bbox[start] for g in op.glyphs) for start, end in ("lr", "bt")
        ) / len(op.glyphs) / 3
        if any(
            all(abs(g.bbox[side] - was.bbox[side]) < near for g, was in zip(op.glyphs, glyphs) for side in "lb")
            for glyphs in before
        ):
            op.glyphs = [replace(glyph, again=True) for glyph in op.glyphs]
        else:
            before.append(op.glyphs)


class PdfGlyphReader:
    """Opens a PDF and reads its pages' glyphs, each page once. A page
    pdfminer cannot read comes back empty, with a warning. Whoever opens the
    same file again can give the pages ``read`` before."""

    def __init__(self, pdf_path: Path, read: dict[int, PageGlyphs] | None = None) -> None:
        self._path = pdf_path
        self._read: dict[int, PageGlyphs] = {} if read is None else read
        self._resources = ExitStack()
        self._manager = _Fonts()

    @cached_property
    def _pages(self) -> list[PDFPage]:
        """Opened for the first page that was not read before."""
        try:
            readable = self._resources.enter_context(pdfminer_readable(self._path))
            handle = self._resources.enter_context(readable.open("rb"))
            return list(PDFPage.create_pages(_UnlabeledDocument(PDFParser(handle))))
        except Exception as exc:  # noqa: BLE001 - an unreadable file reads as no glyphs
            logger.warning("Could not read glyphs from %s: %s", self._path.name, exc)
            return []

    def __enter__(self) -> PdfGlyphReader:
        return self

    def __exit__(self, *exc_info) -> None:
        self._resources.close()

    def page(self, index: int) -> PageGlyphs:
        if index not in self._read:
            self._read[index] = self._measured(index)
        return self._read[index]

    def _measured(self, index: int) -> PageGlyphs:
        if not 0 <= index < len(self._pages):
            return PageGlyphs()
        device = _Recorder(self._manager)
        try:
            _Interpreter(self._manager, device).process_page(self._pages[index])
        except Exception as exc:  # noqa: BLE001 - one bad page must not stop the rest
            logger.warning("Could not read glyphs on page %s: %s", index + 1, exc)
            return PageGlyphs()
        _mark_repeats(device.page)
        return device.page
