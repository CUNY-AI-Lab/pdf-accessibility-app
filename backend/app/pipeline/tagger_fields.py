"""Where a page's form fields are announced: in the table cell each is in, or
among the words of the text around it."""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import Any

import pikepdf

from app.pipeline.page_glyphs import MeasuredGlyph, MeasuredTextOp
from app.pipeline.tagger_geometry import (
    LINK_TEXT_ELEMENT_TYPES,
    ContentTarget,
    _element_boxes,
    _glyph_key,
    _normalize_annotation_rect,
    _rect_array_to_bbox,
    _table_cell_bbox,
)
from app.pipeline.tagger_ownership import _best_bbox_match, _is_visible, _word_break

# On an element or a cell: the boxes of the fields a fixer said are heard in it,
# or by themselves after it.
ANNOUNCES = "announces"
ANNOUNCED_AFTER = "announced_after"
Box = dict[str, float]


@dataclass
class FieldPlace:
    """The element or cell a field is in, and where it comes among the parts
    its words are in (see _number_parts), or None for after them all. Or the
    element it comes after, by itself. ``turn`` is its place among those a
    fixer put there."""

    element: dict
    cell: tuple[int, int] | None = None
    part: tuple[int, ...] | None = None
    after: bool = False
    turn: int = 0


def field_key(box: Box) -> tuple[float, ...]:
    """A field's box, to know it by."""
    return tuple(round(box[side], 1) for side in "lbrt")


def field_box(annotation: Any) -> Box | None:
    """The box of a form field, or None for any other annotation."""
    if not isinstance(annotation, pikepdf.Dictionary) or annotation.get("/Subtype") != "/Widget":
        return None
    _normalize_annotation_rect(annotation)
    return _rect_array_to_bbox(annotation.get("/Rect"))


def place_fields(
    page: pikepdf.Page,
    measured: Iterable[MeasuredTextOp],
    owners: dict[tuple, ContentTarget | None],
    elements: list[dict],
) -> dict[tuple[float, ...], FieldPlace]:
    """Find where each field of a page is heard, by its box. One among an
    owner's words parts them, so that its tag can go between."""
    annotations = page.get("/Annots")
    fields = [
        box
        for annotation in (annotations if isinstance(annotations, pikepdf.Array) else [])
        if (box := field_box(annotation)) is not None
    ]
    if not fields:
        return {}
    homes = {field_key(box): home for box in fields if (home := _home_of(box, elements)) is not None}
    words: dict[tuple, list[MeasuredGlyph]] = defaultdict(list)
    for glyph in (glyph for op in measured for glyph in op.glyphs):
        owner = owners.get(_glyph_key(glyph))
        if owner is not None:
            words[owner.elem_idx, owner.cell_key].append(glyph)
    places: dict[tuple[float, ...], FieldPlace] = {}
    among: dict[tuple, list[tuple[int, Box]]] = defaultdict(list)
    for box in fields:
        if (home := homes.get(field_key(box))) is None:
            continue
        index, cell = home
        # A heading is also a place to go to, by its words.
        spoken = (_cell_at(elements[index], cell) if cell else elements[index]) or {}
        put = [*(spoken.get(ANNOUNCED_AFTER) or []), *(spoken.get(ANNOUNCES) or [])]
        after = list(field_key(box)) in (spoken.get(ANNOUNCED_AFTER) or [])
        after = after or elements[index].get("type") == "heading"
        turn = put.index(list(field_key(box))) if list(field_key(box)) in put else len(put)
        places[field_key(box)] = FieldPlace(elements[index], cell, after=after, turn=turn)
        if after:
            continue
        # Words replaced as a whole have no place among them.
        if words[home] and not str(spoken.get("actual_text") or "").strip():
            among[home].append((_heard_before(box, words[home]), box))
    for home, held in among.items():
        _part_words_at(held, words[home], owners, places)
    return places


def _home_of(box: Box, elements: list[dict]) -> tuple[int, tuple[int, int] | None] | None:
    """The element, by index, and the cell of it that a field is in: where a
    fixer put it, or else where it lies."""
    for index, element in enumerate(elements):
        if list(field_key(box)) in (element.get(ANNOUNCED_AFTER) or []):
            return index, None
        for cell in (None, *(element.get("cells") or [])):
            if list(field_key(box)) in ((element if cell is None else cell).get(ANNOUNCES) or []):
                return index, None if cell is None else (int(cell["row"]), int(cell["col"]))
    held = [e for e in elements if e.get("type") in LINK_TEXT_ELEMENT_TYPES | {"table"}]
    around = _best_bbox_match(box, held) or next((e for e in held if _is_between(box, _element_boxes(e))), None)
    if around is None:
        return None
    index = next(i for i, element in enumerate(elements) if element is around)
    return index, _cell_in_line_with(around, box) if around.get("type") == "table" else None


def _is_between(box: Box, parts: list[Box]) -> bool:
    """Whether an element's boxes are on both sides of a field on its line."""
    line = [own for own in parts if box["b"] <= (own["b"] + own["t"]) / 2 <= box["t"]]
    return any(own["r"] <= box["l"] for own in line) and any(own["l"] >= box["r"] for own in line)


def _cell_at(table: dict, place: tuple[int, int]) -> dict | None:
    """The cell that covers a place of a table's grid."""
    row, col = place
    return next(
        (
            cell
            for cell in table.get("cells") or []
            if 0 <= row - int(cell.get("row", 0)) < int(cell.get("row_span") or 1)
            and 0 <= col - int(cell.get("col", 0)) < int(cell.get("col_span") or 1)
        ),
        None,
    )


def _cell_in_line_with(table: dict, box: Box) -> tuple[int, int] | None:
    """The cell a field is in. A cell with no words is not in the layout
    step's list, but the words of its row and of its column show where it is."""

    def beside(place: str, span: str, low: str, high: str) -> int | None:
        reach: dict[int, float] = {}
        for cell in table.get("cells") or []:
            own = _table_cell_bbox(table, cell)
            if own is None or int(cell.get(span) or 1) > 1:
                continue
            shared = min(own[high], box[high]) - max(own[low], box[low])
            number = int(cell.get(place, 0))
            reach[number] = max(shared, reach.get(number, 0.0))
        best = max(reach, key=lambda number: reach[number], default=None)
        return best if best is not None and reach[best] > 0 else None

    x, y = (box["l"] + box["r"]) / 2, (box["b"] + box["t"]) / 2
    for cell in table.get("cells") or []:
        if any(own["l"] <= x <= own["r"] and own["b"] <= y <= own["t"] for own in _element_boxes(cell)):
            return int(cell.get("row", 0)), int(cell.get("col", 0))
    row, col = beside("row", "row_span", "b", "t"), beside("col", "col_span", "l", "r")
    if row is None or col is None:
        return None
    covering = _cell_at(table, (row, col))
    return (int(covering["row"]), int(covering["col"])) if covering else (row, col)


def _heard_before(box: Box, glyphs: list[MeasuredGlyph]) -> int:
    """How many of an owner's glyphs, as drawn, come before a field: up to the
    last one left of it on its line, or on the line above if it begins one."""

    def middle(of: Box, low: str, high: str) -> float:
        return (of[low] + of[high]) / 2

    seen = [(at, glyph.bbox) for at, glyph in enumerate(glyphs) if _is_visible(glyph.text)]
    if not seen or any(glyph.turn for glyph in glyphs):
        return len(glyphs)
    height = middle(box, "b", "t")
    beside = [
        (at, own)
        for at, own in seen
        if box["b"] <= middle(own, "b", "t") <= box["t"] or own["b"] <= height <= own["t"]
    ]
    if not beside:
        return max((at + 1 for at, own in seen if own["b"] >= height), default=0)
    _, nearest = min(beside, key=lambda held: abs(middle(held[1], "b", "t") - height))
    line = [(middle(own, "l", "r"), at) for at, own in beside if nearest["b"] <= middle(own, "b", "t") <= nearest["t"]]
    before = max((place for place in line if place[0] < box["l"]), default=None)
    at = before[1] + 1 if before else min(line)[1]
    def unbroken(at: int) -> bool:
        return 0 < at < len(glyphs) and not _word_break(glyphs[at - 1].bbox, glyphs[at].bbox)

    # A box can reach over the end of a word, or begin after the blank printed
    # for it, a run of one mark.
    while unbroken(at) and glyphs[at - 1].text.isalnum() and glyphs[at].text.isalnum():
        at += 1
    while unbroken(at) and glyphs[at - 1].text == glyphs[at].text and not glyphs[at].text.isalnum():
        at -= 1
    return at


def _part_words_at(
    held: list[tuple[int, Box]],
    glyphs: list[MeasuredGlyph],
    owners: dict[tuple, ContentTarget | None],
    places: dict[tuple[float, ...], FieldPlace],
) -> None:
    """Number an owner's words by how many fields come before them."""

    def order(field: tuple[int, Box]) -> tuple[int, int, int, float]:
        at, box = field
        height = (box["b"] + box["t"]) / 2
        return at, places[field_key(box)].turn, sum(other["b"] >= height for _, other in held), box["l"]

    def part_of(at: int) -> tuple[int, ...]:
        return owners[_glyph_key(glyphs[at])].part or (0, 0)

    numbered = [(at, part_of(max(0, at - 1)), box) for at, box in sorted(held, key=order)]
    for number, (_, part, box) in enumerate(numbered, start=1):
        places[field_key(box)].part = (*part, number, 0)
    parts = [
        (*part_of(at), max((n for n, (begins, *_) in enumerate(numbered, start=1) if begins <= at), default=0), 1)
        for at in range(len(glyphs))
    ]
    for glyph, part in zip(glyphs, parts, strict=True):
        key = _glyph_key(glyph)
        owners[key] = replace(owners[key], part=part)
