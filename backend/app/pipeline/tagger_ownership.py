"""Match measured words to elements and recover unowned page text."""

import dataclasses
import math
import re
import unicodedata
from collections import Counter, defaultdict
from itertools import accumulate, groupby, pairwise
from typing import Any

import pikepdf
import regex

from app.pipeline.element_text import beside_leaders, in_leaders
from app.pipeline.page_frame import PageFrame
from app.pipeline.page_glyphs import (
    MeasuredGlyph,
    MeasuredTextOp,
    _upright,
    _word_break,
    is_in_passage,
    union_bbox,
)
from app.pipeline.tagger_content_geometry import (
    _extract_form_invocations,
    _extract_text_show_runs,
    _strip_existing_markers,
    _text_runs_look_like_hidden_ocr_layer,
)
from app.pipeline.tagger_geometry import (
    IDENTITY,
    LINK_TEXT_ELEMENT_TYPES,
    PATH_PAINTING_OPERATORS,
    ContentTarget,
    _as_positive_int,
    _bbox_area,
    _bbox_intersection,
    _bbox_iou,
    _containment_ratio,
    _element_boxes,
    _expand_bbox,
    _glyph_key,
    _mat_multiply,
    _table_cell_bbox,
    _transform_point,
)
from app.pipeline.tagger_layout_tables import BULLET
from app.pipeline.tagger_semantics import _element_actual_text
from app.services.pdf_objects import link_destination


def _content_targets(elements: list[dict]) -> list[ContentTarget]:
    """Every box text can belong to: each cell of a table with cells, and
    each box of a text or artifact element (a table without cells is read
    as text)."""
    targets: list[ContentTarget] = []
    # Of equal boxes the first has the text. One made for drawn words says any
    # the file has under them too, so that nothing around it says them again.
    # Otherwise the order stays when the page vote reorders elements.
    for idx, elem in sorted(
        enumerate(elements),
        key=lambda pair: (not pair[1].get("drawn_words"), pair[1].get("_docling_order", pair[0])),
    ):
        elem_type = elem.get("type")
        cells = [cell for cell in elem.get("cells") or [] if isinstance(cell, dict)]
        if elem_type == "table" and cells:
            for cell in cells:
                box = _table_cell_bbox(elem, cell)
                # Without a box of its own a cell has only a guessed one, and
                # when it is blank that would take the words of another.
                blank = not (isinstance(cell.get("bbox"), dict) or str(cell.get("text") or "").strip())
                if box is not None and not blank:
                    key = (
                        _as_positive_int(cell.get("row", 0), default=0),
                        _as_positive_int(cell.get("col", 0), default=0),
                    )
                    targets += _passage_targets(idx, cell, key)
                    targets += [
                        ContentTarget(idx, key, part, cell, item=(number, _path_in_cell(item)))
                        for number, item in enumerate(cell.get("items") or [])
                        for part in item["boxes"]
                    ]
                    targets.append(ContentTarget(idx, key, box, cell))
                    targets += [
                        ContentTarget(idx, key, more, cell) for more in cell.get("extra_bboxes") or []
                    ]
        elif elem_type in LINK_TEXT_ELEMENT_TYPES or elem_type in {"artifact", "table"}:
            targets += _passage_targets(idx, elem)
            targets.extend(ContentTarget(idx, None, box) for box in _element_boxes(elem))
    return targets


def _path_in_cell(piece: dict) -> tuple[tuple[str, int], ...]:
    """The elements around a piece of a cell, a heading at its level now."""
    return tuple(
        (f"H{piece['level']}" if role.startswith("H") else role, number) for role, number in piece["path"]
    )


def _passage_targets(
    idx: int, owner: dict, cell_key: tuple[int, int] | None = None
) -> list[ContentTarget]:
    """Where an element's or cell's passages are. Words spoken as others are in
    the language of the passage most of them are in."""
    cell = owner if cell_key is not None else None
    passages = owner.get("passages") or []
    languages = [
        (passage, (number, str(passage["lang"]), ""))
        for number, passage in enumerate(passages)
        if passage.get("lang") and not is_replaced(passage)
    ]
    targets = []
    for number, passage in enumerate(passages):
        around = next(
            (key for outer, key in languages if is_replaced(passage) and mostly_in(passage, outer)), None
        )
        lang = str(passage.get("lang") or (around or ("", ""))[1])
        said = None if passage.get("silent") else str(passage.get("spoken") or "")
        targets += [
            ContentTarget(
                idx, cell_key, box, cell, passage=(number, lang, said), around=around, passage_drawn=passage
            )
            for box in passage["boxes"]
        ]
    return targets


def is_replaced(passage: dict) -> bool:
    """Whether a passage is spoken as other words, or not at all."""
    return bool(passage.get("spoken") or passage.get("silent"))


def mostly_in(passage: dict, other: dict) -> bool:
    """Whether most of what one passage covers is in another one too."""
    held = sum(_bbox_intersection(box, around) for box in passage["boxes"] for around in other["boxes"])
    return held > sum(map(_bbox_area, passage["boxes"])) / 2


def _owner_of(
    box: dict[str, float], targets: list[ContentTarget], turn: int = 0, at: tuple[float, float] | None = None
) -> ContentTarget | None:
    """The target content belongs to: one whose box holds the middle of the
    content's height and at least half of its width, as element text takes
    the words its boxes hold at least half of (see pdfium_text). A passage has
    a box for each size its letters are drawn in, which hold them together. Glyph boxes
    run from the font's descent to its ascent, taller than the ink Docling
    draws its boxes around, so height is judged by the middle. Of several
    (nested boxes, such as line numbers inside a paragraph's box), the
    smallest. Height and width are the text's own, for text that runs `turn` quarter turns from left to right.
    ``at`` is the point its first letter is drawn at (see is_in_passage)."""
    box = _upright(box, turn)
    middle = (box["b"] + box["t"]) / 2
    width = box["r"] - box["l"]
    best: ContentTarget | None = None
    best_area = math.inf
    inside: list[tuple[float, float, ContentTarget]] = []
    in_passage: dict[ContentTarget, float] = defaultdict(float)
    for target in targets:
        target_box = _upright(target.box, turn)
        if not target_box["b"] <= middle <= target_box["t"]:
            continue
        if width > 0:
            overlap = min(box["r"], target_box["r"]) - max(box["l"], target_box["l"])
            share = max(overlap, 0.0) / width
        else:
            share = 1.0 if target_box["l"] <= box["l"] <= target_box["r"] else 0.0
        area = _bbox_area(target_box)
        if target.cell is not None and not is_in_passage(target.cell, at):
            continue
        if target.passage is not None:
            # A passage's box is drawn around its own words, line by line. A large
            # first letter's hangs over the line below, whose words are not its.
            if not (
                box["b"] <= (target_box["b"] + target_box["t"]) / 2 <= box["t"]
                and is_in_passage(target.passage_drawn, at)
            ):
                continue
            in_passage[target] += share
            share = in_passage[target]
        if share < 0.5:
            continue
        away = abs((target_box["b"] + target_box["t"]) / 2 - middle)
        if target.passage is not None or target.item is not None:
            inside.append((away if target.item is not None else 0.0, area, target))
            continue
        if (
            best is not None and target.cell is not None and best.cell is not None
            and target.elem_idx == best.elem_idx
        ):
            # Cell boxes fitted to adjacent lines can overlap, as can those of
            # the pieces in a cell. The smaller box may be the next row's short
            # number; choose the line whose middle is closest before using area
            # to break a tie.
            best_box = _upright(best.box, turn)
            best_away = abs((best_box["b"] + best_box["t"]) / 2 - middle)
            better = (away, area) < (best_away, best_area)
        else:
            better = area < best_area
        if better:
            best, best_area = target, area
    if best is not None:
        # The smallest, but words spoken as others are one piece, whatever is in it.
        for *_, target in sorted(
            inside, key=lambda held: (bool(held[2].passage and held[2].passage[2] != ""), -held[0], -held[1])
        ):
            if (target.elem_idx, target.cell_key) == (best.elem_idx, best.cell_key):
                best = dataclasses.replace(best, item=target.item or best.item)
                if target.passage is not None:
                    best = dataclasses.replace(best, passage=target.passage, around=target.around)
    return best


def _measured_words(
    measured: dict[int, MeasuredTextOp], stream_starts: set[int] | None = None,
    written: list[ContentTarget] | None = None,
) -> tuple[list[list[MeasuredGlyph]], list[tuple[MeasuredGlyph, int]]]:
    """The words content is owned by (see _word_owners): glyphs in drawing
    order, broken at white space and by _word_break, and each space glyph
    with the index of the word before it. A string drawn again over itself
    has none, so nobody owns it. ``written`` are the cells of tables
    written out word by word: where two of them meet a word ends, though the
    page may draw "Evidence" and, in the next cell, "Data" with no gap."""
    words: list[list[MeasuredGlyph]] = []
    spaces: list[tuple[MeasuredGlyph, int]] = []
    previous: MeasuredGlyph | None = None
    cell: ContentTarget | None = None
    for idx in sorted(measured):
        if stream_starts and idx in stream_starts:
            previous = None
        for glyph in measured[idx].glyphs:
            if glyph.again:
                continue
            last, cell = cell, _owner_of(glyph.bbox, written, glyph.turn, glyph.at) if written else None
            if not glyph.text.strip():
                spaces.append((glyph, len(words) - 1))
                previous = None
                continue
            if (
                previous is None
                or previous.turn != glyph.turn
                or (cell is not None and last is not None and cell is not last)
                or _word_break(
                    _upright(previous.bbox, glyph.turn), _upright(glyph.bbox, glyph.turn)
                )
            ):
                words.append([])
            words[-1].append(glyph)
            previous = glyph
    return words, spaces


def _parted_by_passages(
    word: list[MeasuredGlyph], targets: list[ContentTarget], replaced: list[ContentTarget]
) -> list[list[MeasuredGlyph]]:
    """A word apart from the letters at its ends that are outside the passage
    it is in, where that is spoken as other words. PDF readers can end a word
    where there is hardly a gap, as between a subscript and a full stop, and
    what they have as another word is not replaced."""
    turn = word[0].turn
    box = _upright(union_bbox(glyph.bbox for glyph in word), turn)
    owner = _owner_of(union_bbox(glyph.bbox for glyph in word), targets, turn, word[0].at)
    if owner is None or owner.passage is None or owner.passage[2] == "":
        return [word]
    around = [
        held
        for target in replaced
        if (target.elem_idx, target.cell_key, target.passage) == (owner.elem_idx, owner.cell_key, owner.passage)
        and (held := _upright(target.box, turn))["b"] <= (box["b"] + box["t"]) / 2 <= held["t"]
    ]
    first, last = min(held["l"] for held in around), max(held["r"] for held in around)
    letters = [_upright(glyph.bbox, turn) for glyph in word]
    inside = [at for at, own in enumerate(letters) if first <= (own["l"] + own["r"]) / 2 <= last]
    if not inside:
        return [word]
    start, end = inside[0], inside[-1] + 1
    no_room = [math.isclose(own["l"], own["r"]) for own in letters]
    # What takes no room of its own, as the slash of a "not equal" sign, is
    # drawn over the letter beside it and goes with that.
    while start and no_room[start - 1]:
        start -= 1
    while end < len(word) and no_room[end]:
        end += 1
    return [part for part in (word[:start], word[start:end], word[end:]) if part]


def _word_owners(
    measured: dict[int, MeasuredTextOp],
    targets: list[ContentTarget],
    *,
    elements: list[dict] | None = None,
    frame: PageFrame | None = None,
    scanned: bool = False,
    diagnostic: dict[str, int] | None = None,
    stream_starts: set[int] | None = None,
    vertical_rules: list[dict] | None = None,
) -> dict[tuple, ContentTarget | None]:
    """Each glyph's owner, decided for its whole word (see _owner_of), as
    element text takes whole words: a box that stops short of a word's last
    letters, or of a "%" drawn on its own, still holds them. Words are the
    glyphs in drawing order, broken at white space and by _word_break. A
    space glyph (some PDFs draw every word space) goes with the word before
    it, or the first word if none precedes it, so the words around it stay
    apart when read; it is in a passage spoken as other words only between
    two of its words. Words and boxes are judged in the direction the text
    runs, as a page drawn sideways for /Rotate runs up."""
    written = [
        target
        for target in targets
        if target.cell is not None and target.passage is None and target.item is None
        and elements is not None and elements[target.elem_idx].get("cells_written")
    ]
    words, spaces = _measured_words(measured, stream_starts, written)
    cells = [t for t in targets if t.cell is not None and t.passage is None and t.item is None]
    replaced = [t for t in targets if t.passage is not None and t.passage[2] != ""]
    if cells or replaced:
        parted = [
            [
                part
                for in_cell in (_parted_by_cells(word, cells) if cells else [word])
                for part in (_parted_by_passages(in_cell, targets, replaced) if replaced else [in_cell])
            ]
            for word in words
        ]
        ends = list(accumulate(map(len, parted)))
        words = [part for parts in parted for part in parts]
        spaces = [(glyph, ends[at] - 1 if at >= 0 else at) for glyph, at in spaces]
    owners: dict[tuple, ContentTarget | None] = {}
    word_owner: list[ContentTarget | None] = []
    for word in words:
        owner = _owner_of(union_bbox(glyph.bbox for glyph in word), targets, word[0].turn, word[0].at)
        word_owner.append(owner)
        for glyph in word:
            owners[_glyph_key(glyph)] = owner
    before = sum(owner is None for owner in word_owner)
    if elements is not None and frame is not None:
        _recover_unowned_words(words, word_owner, targets, elements, frame, scanned, vertical_rules or [])
        _give_stray_words_a_piece(words, word_owner, targets)
        _mark_owned_list_labels(words, word_owner, elements)
        for word, owner in zip(words, word_owner, strict=True):
            for glyph in word:
                owners[_glyph_key(glyph)] = owner
    if scanned:
        for index in _ocr_cell_rule_words(words, word_owner):
            word_owner[index] = None
            for glyph in words[index]:
                owners[_glyph_key(glyph)] = None
    if diagnostic is not None:
        diagnostic["before"] = before
        diagnostic["after"] = sum(owner is None for owner in word_owner)
    leaders = _silence_leaders(words, word_owner, owners, elements or [])
    for glyph, word_index in spaces:
        if word_owner:
            beside = words[max(word_index, 0)][-1], words[min(word_index + 1, len(words) - 1)][0]
            if all(_glyph_key(other) in leaders for other in beside):
                owners[_glyph_key(glyph)] = owners[_glyph_key(beside[0])]
                continue
            owner = word_owner[max(word_index, 0)]
            after = word_owner[word_index + 1] if 0 <= word_index < len(word_owner) - 1 else None
            if owner is not None and owner.passage and owner.passage[2] and (
                after is None or after.passage != owner.passage
            ):
                # Words spoken in place of a passage stand for its words, not
                # the space after them, which is read with the text around.
                owner = dataclasses.replace(owner, passage=owner.around)
            owners[_glyph_key(glyph)] = owner
    return owners


def _silence_leaders(
    words: list[list[MeasuredGlyph]],
    word_owner: list[ContentTarget | None],
    owners: dict[tuple, ContentTarget | None],
    elements: list[dict],
) -> set[tuple]:
    """Leave the dots between an entry of a table of contents and its page
    number out of what is spoken, and return them. They are artifacts (PDF
    Association, Tagged PDF Best Practice Guide 4.1.4.3; ISO 14289-2 8.2.5.8)."""
    entries: dict[int, list[list[MeasuredGlyph]]] = {}
    for word, owner in zip(words, word_owner, strict=True):
        if owner is not None and owner.elem_idx < len(elements) and elements[owner.elem_idx].get("type") == "toc_item":
            entries.setdefault(owner.elem_idx, []).append(word)
    leaders = set()
    for held in entries.values():
        glyphs = [glyph for word in held for glyph in word]
        leading = in_leaders([[glyph.text for glyph in word] for word in held])
        for glyph, leads in zip(glyphs, leading, strict=True):
            if leads and (owner := owners[_glyph_key(glyph)]) is not None:
                owners[_glyph_key(glyph)] = dataclasses.replace(owner, passage=(-1, "", None))
                leaders.add(_glyph_key(glyph))
    return leaders


def _written_words(word: list[MeasuredGlyph]) -> list[list[MeasuredGlyph]]:
    """Glyphs drawn together, as the words they spell: "17\u201321" is two with a
    dash between. Words end where Unicode says they do (UAX #29), and where
    the type size changes, as it does at a note's mark."""
    ends = {m.start() for m in regex.finditer(r"(?wV1)\b", "".join(g.text for g in word))}
    written: list[list[MeasuredGlyph]] = []
    at, size = 0, None
    for glyph in word:
        if at in ends or size is None or not math.isclose(glyph.font_size, size, rel_tol=0.01):
            written.append([])
        written[-1].append(glyph)
        at, size = at + len(glyph.text), glyph.font_size
    return written


def _parted_by_links(word: list[MeasuredGlyph], links: list[ContentTarget]) -> list[list[MeasuredGlyph]]:
    """A word at the marks inside it, as in "9,42" or, where a space was left
    out, "policy.It", when a link ends or begins at one."""
    parts = [list(part) for _, part in groupby(word, key=lambda glyph: bool(regex.fullmatch(r"\w+", glyph.text)))]
    over = [_link_over(union_bbox(glyph.bbox for glyph in part), links) for part in parts]
    return parts if len({link and link.link_key for link in over}) > 1 else [word]


def _parted_by_cells(
    word: list[MeasuredGlyph], cells: list[ContentTarget]
) -> list[list[MeasuredGlyph]]:
    """The dots that lead to a page number, drawn with no space before the
    number, and the number, when they are in different cells of a table."""
    parts = [word[start:end] for start, end in beside_leaders([glyph.text for glyph in word])]
    if len(parts) == 1:
        return parts
    owners = [_owner_of(union_bbox(glyph.bbox for glyph in part), cells, word[0].turn, part[0].at) for part in parts]
    held = {(owner.elem_idx, owner.cell_key) for owner in owners if owner is not None}
    return parts if len(held) > 1 else [word]


def _link_over(box: dict[str, float], links: list[ContentTarget]) -> ContentTarget | None:
    """The smallest link that holds the middle of a box."""
    x, y = (box["l"] + box["r"]) / 2, (box["b"] + box["t"]) / 2
    held = [
        link for link in links
        if link.box["l"] <= x <= link.box["r"] and link.box["b"] <= y <= link.box["t"]
    ]
    return min(held, key=lambda link: _bbox_area(link.box), default=None)


def _give_stray_words_a_piece(
    words: list[list[MeasuredGlyph]], owners: list[ContentTarget | None], targets: list[ContentTarget]
) -> None:
    """Put a word that is in a cell but in none of the pieces its contents
    were set out in, with the nearest: one on its line, if there is one."""
    pieces: dict[tuple, list[ContentTarget]] = {}
    for target in targets:
        if target.item is not None:
            pieces.setdefault((target.elem_idx, target.cell_key), []).append(target)
    for index, (word, owner) in enumerate(zip(words, owners, strict=True)):
        if owner is None or owner.item is not None:
            continue
        turn = word[0].turn
        box = _upright(union_bbox(glyph.bbox for glyph in word), turn)

        def away(piece: ContentTarget, box: dict[str, float] = box, turn: int = turn) -> tuple[float, float]:
            other = _upright(piece.box, turn)
            middle = (box["b"] + box["t"]) / 2
            return max(other["b"] - middle, middle - other["t"], 0.0), _axis_gap(box, other, "l", "r")

        if near := pieces.get((owner.elem_idx, owner.cell_key)):
            owners[index] = dataclasses.replace(owner, item=min(near, key=away).item)


def _beyond_cells(
    owners: dict[tuple, ContentTarget | None]
) -> dict[int, list[tuple[int, int, dict[str, float]]]]:
    """Each table's letters that are a cell's though none of its boxes holds
    them, by the table's place among the elements: the cell's row and column,
    and the letter's box."""
    beyond: dict[int, list[tuple[int, int, dict[str, float]]]] = {}
    for key, owner in owners.items():
        if owner is None or owner.cell_key is None or owner.cell is None or not key[0].strip():
            continue
        letter = dict(zip("lbrt", key[-4:], strict=True))
        if not any(_owner_of(letter, [ContentTarget(0, box=box)]) for box in _element_boxes(owner.cell)):
            beyond.setdefault(owner.elem_idx, []).append((*owner.cell_key, letter))
    return beyond


def _number_parts(owners: dict[tuple, ContentTarget | None], elements: list[dict]) -> None:
    """An element's boxes, or a cell's, are listed in reading order: a paragraph
    that runs on in the next column has a box in each. Where the file draws
    their words in another order, number each word's box, for the tagger to
    put them in that order."""
    drawn: dict[tuple, list[tuple[tuple, ContentTarget]]] = {}
    for key, owner in owners.items():
        if owner is not None and not elements[owner.elem_idx].get("_figure_text"):
            drawn.setdefault((owner.elem_idx, owner.cell_key), []).append((key, owner))
    for (index, _), held in drawn.items():
        holder = held[0][1].cell or elements[index]
        items = {owner.item is None for _, owner in held}
        if len(items) > 1:
            continue
        boxes = (
            [(0, number, box) for number, box in enumerate(_element_boxes(holder))]
            if items == {True}
            else [
                (piece, number, box)
                for piece, item in enumerate(holder.get("items") or [])
                for number, box in enumerate(item["boxes"])
            ]
        )
        if len(boxes) < 2:
            continue
        parts: dict[tuple, tuple[int, int]] = {}
        order: list[tuple[int, int]] = []
        for key, owner in held:
            # A piece's words have the whole cell's box, so go by their own.
            piece = owner.item[0] if owner.item else 0
            own = [(number, box) for of, number, box in boxes if of == piece]
            glyph = dict(zip("lbrt", key[-4:], strict=True))
            shares = {number: _bbox_intersection(glyph, box) for number, box in own}
            number = next((number for number, box in own if box == owner.box), None)
            if number is None:
                # A blank at the end of a line can be outside every box.
                x, y = (glyph["l"] + glyph["r"]) / 2, (glyph["b"] + glyph["t"]) / 2
                number, _ = min(
                    own,
                    key=lambda line: (
                        # Up or down first, or the end of a long line goes with
                        # a longer one further away.
                        -shares[line[0]],
                        max(line[1]["b"] - y, y - line[1]["t"], 0.0),
                        max(line[1]["l"] - x, x - line[1]["r"], 0.0),
                    ),
                )
            parts[key] = at = (piece, number)
            if key[0].strip():
                order.append(at)
        # A space can be drawn before the words of the piece it is in.
        if items == {False} or order != sorted(order):
            for key, owner in held:
                owners[key] = dataclasses.replace(owner, part=parts[key])


def _is_visible(text: str) -> bool:
    return any(not char.isspace() and unicodedata.category(char) not in {"Cf", "Cc"} for char in text)


def _leave_words_partly_in_a_link(owners: dict[tuple, ContentTarget | None]) -> None:
    """Words spoken in place of a passage are one Span, which is in a link or
    not. A passage that is partly in one reads as it is printed."""
    links: dict[tuple, set[tuple[int, int] | None]] = {}
    for owner in owners.values():
        if owner is not None and owner.passage and owner.passage[2]:
            links.setdefault((owner.elem_idx, owner.cell_key, owner.passage), set()).add(owner.link_key)
    for key, owner in owners.items():
        if owner is not None and len(links.get((owner.elem_idx, owner.cell_key, owner.passage), ())) > 1:
            owners[key] = dataclasses.replace(owner, passage=owner.around)


# What an entry of a table of contents ends with.
_PAGE_NUMBER = re.compile(r"\d+|[ivxlcdm]+")


def _give_links_their_words(
    measured: dict[int, MeasuredTextOp],
    owners: dict[tuple, ContentTarget | None],
    elements: list[dict],
    links: list[ContentTarget],
    stream_starts: set[int] | None = None,
) -> tuple[dict[tuple[int, int], str], dict[tuple[int, int], tuple[int, int]]]:
    """Put the words under a link in that link, inside the element they are
    already in, and return each link's words, and for each link that is the
    rest of another, which.

    A link's box is the file's own record of what it covers. A word is in the
    link that holds its middle, so a box that stops short of a letter, or runs
    over one of the next word, does not cut the word, but it can end at a mark
    inside one (see _parted_by_links). Only where that leaves a link in the word
    with none, as in "197,335mt" with one on the unit, is the word shared by
    letter. A link
    has one place in the tags, so it is in the element, cell or item with most
    of its letters, and any words of another stay there as text. Silent text
    stays silent.

    A link that runs over a line is often two in the file, one on each. Links
    to the same place with nothing between their words are one link, and go
    in one /Link tag with an annotation for each. The entries of a table of
    contents that share a page go to the same place too, and each is a link."""
    if not links:
        return {}, {}
    words, spaces = _measured_words(measured, stream_starts)
    whole: list[tuple[int, list[MeasuredGlyph], list[ContentTarget | None], ContentTarget | None]] = []
    for number, drawn in enumerate(words):
        if not any(_link_over(glyph.bbox, links) for glyph in drawn):
            continue
        for word in (part for written in _written_words(drawn) for part in _parted_by_links(written, links)):
            box = union_bbox(glyph.bbox for glyph in word)
            over = [_link_over(glyph.bbox, links) for glyph in word]
            whole.append((number, word, over, _link_over(box, links) if box else None))
    speaking = {link.link_key for *_, link in whole if link}
    drawn_on: list[tuple[int, list[MeasuredGlyph], ContentTarget | None]] = []
    for number, word, over, link in whole:
        within = {held.link_key for held in over if held}
        if not within <= speaking:
            drawn_on += [(number, [g], held) for g, held in zip(word, over, strict=True)]
        else:
            drawn_on.append((number, word, link))
    # A link on nothing but a blank, a zero-width space included, has no words.
    seen = {link.link_key for _, glyphs, link in drawn_on if link and any(_is_visible(g.text) for g in glyphs)}
    drawn_on = [(number, glyphs, link if link and link.link_key in seen else None) for number, glyphs, link in drawn_on]
    parts = [(number, glyphs, link) for number, glyphs, link in drawn_on if link]

    def place(glyph: MeasuredGlyph) -> tuple | None:
        owner = owners.get(_glyph_key(glyph))
        if owner is None or (
            elements[owner.elem_idx].get("type") not in LINK_TEXT_ELEMENT_TYPES | {"table"}
        ):
            return None
        return owner.elem_idx, owner.cell_key, owner.item

    def give(glyph: MeasuredGlyph, link: ContentTarget) -> None:
        if (owner := owners.get(_glyph_key(glyph))) is not None:
            owners[_glyph_key(glyph)] = dataclasses.replace(
                owner, link_key=link.link_key, annotation=link.annotation
            )

    places: dict[tuple[int, int] | None, Counter] = {}
    texts: dict[tuple[int, int] | None, dict[int, str]] = {}
    for number, glyphs, link in parts:
        text = texts.setdefault(link.link_key, {})
        text[number] = text.get(number, "") + "".join(glyph.text for glyph in glyphs)
        places.setdefault(link.link_key, Counter()).update(
            at for glyph in glyphs if (at := place(glyph)) is not None
        )
    homes = {key: held.most_common(1)[0][0] for key, held in places.items() if held}

    def part_of(glyph: MeasuredGlyph) -> tuple[int, int] | None:
        owner = owners.get(_glyph_key(glyph))
        return owner.part if owner else None

    # The first and last letter of each part of a text (see _number_parts).
    ends: dict[tuple | None, dict[tuple[int, int], list[MeasuredGlyph]]] = {}
    for glyph in (glyph for word in words for glyph in word):
        if (part := part_of(glyph)) is not None:
            ends.setdefault(place(glyph), {}).setdefault(part, [glyph, glyph])[1] = glyph

    def goes_on(before: MeasuredGlyph, after: MeasuredGlyph) -> bool:
        """Whether a text is read straight on from one letter to the other."""
        here, there = part_of(before), part_of(after)
        if here is None or there is None or here == there:
            return here == there
        of = ends[place(before)]
        return (
            there in of and there == min((part for part in of if part > here), default=None)
            and of[here][1] is before and of[there][0] is after
        )

    def ends_entry(word: list[MeasuredGlyph]) -> bool:
        """Whether a word is the page number that ends an entry of a table of contents."""
        at = place(word[-1])
        return at is not None and elements[at[0]].get("type") == "toc_item" and bool(
            _PAGE_NUMBER.fullmatch("".join(glyph.text for glyph in word).strip())
        )

    # Each link by the first of the ones it is the rest of, or by itself.
    whole_link = {link.link_key: link for *_, link in parts}
    for (number, before, link), (following, after, more) in pairwise(drawn_on):
        if (
            link and more and following - number <= 1
            # In the same text, or both in text that stays silent.
            and homes.get(link.link_key) == homes.get(more.link_key)
            and goes_on(before[-1], after[0])
            and not ends_entry(before)
            and (first := whole_link[link.link_key]).link_key != whole_link[more.link_key].link_key
            and link_destination(link.annotation) == link_destination(more.annotation) is not None
        ):
            rest = whole_link[more.link_key].link_key
            whole_link |= {key: first for key, held in whole_link.items() if held.link_key == rest}
    for _, glyphs, link in parts:
        for glyph in glyphs:
            if (at := place(glyph)) is not None and at == homes[link.link_key]:
                give(glyph, whole_link[link.link_key])
    # A space goes with the word before it, in its link too if it is under it
    # or the next word is in the same one.
    for space, before in spaces:
        last = owners.get(_glyph_key(words[before][-1])) if before >= 0 else None
        if last is None or last.link_key is None:
            continue
        following = owners.get(_glyph_key(words[before + 1][0])) if before + 1 < len(words) else None
        under = _link_over(space.bbox, links)
        if (under and under.link_key in whole_link and whole_link[under.link_key].link_key == last.link_key) or (
            following and following.link_key == last.link_key
        ):
            give(space, whole_link[last.link_key])
    _leave_words_partly_in_a_link(owners)
    said: dict[tuple[int, int], dict[int, str]] = {}
    for key, text in texts.items():
        together = said.setdefault(whole_link[key].link_key, {})
        for number, words_there in text.items():
            together[number] = together.get(number, "") + words_there
    return (
        {key: " ".join(said[held.link_key].values()) for key, held in whole_link.items()},
        {key: held.link_key for key, held in whole_link.items() if key != held.link_key},
    )


def _ocr_cell_rule_words(
    words: list[list[MeasuredGlyph]], owners: list[ContentTarget | None],
) -> set[int]:
    """Cell-edge OCR tokens aligned within +/-2 pt on three grid rows.

    Work on whole measured words, never substrings. Require other text in
    the cell so repeated genuine single-letter/roman-numeral cells survive.
    A cluster has a bounded width (4 pt), never a chain of near neighbors.
    """
    by_cell: dict[tuple[int, tuple[int, int]], list[int]] = {}
    for index, owner in enumerate(owners):
        if owner is not None and owner.cell_key is not None:
            by_cell.setdefault((owner.elem_idx, owner.cell_key), []).append(index)
    tables: dict[int, list[tuple[float, int, int]]] = {}
    for (table, (row, _)), indices in by_cell.items():
        if not any("".join(g.text for g in words[i]) not in {"|", "l", "I", "!"} for i in indices):
            continue
        turn = words[indices[0]][0].turn
        # Drawing order can differ from reading order; position decides cell edges.
        indices.sort(key=lambda i: (
            -round(_upright(words[i][0].bbox, turn)["b"], 1),
            _upright(words[i][0].bbox, turn)["l"],
        ))
        for index in {indices[0], indices[-1]}:
            word = words[index]
            if len(word) == 1 and word[0].text in {"|", "l", "I", "!"}:
                if (word[0].text == "I" and index == indices[0] and len(indices) > 1
                        and words[indices[1]][0].text[:1].islower()):
                    # Aligned survey answers can all begin "I thought ...".
                    # A plausible pronoun is content, even at a cell edge.
                    continue
                box = _upright(word[0].bbox, turn)
                tables.setdefault(table, []).append(((box["l"] + box["r"]) / 2, row, index))
    artifacts: set[int] = set()
    for candidates in tables.values():
        candidates.sort()
        for start, (x, _, _) in enumerate(candidates):
            cluster = []
            for candidate in candidates[start:]:
                if candidate[0] - x > 4.0:
                    break
                cluster.append(candidate)
            if len({row for _, row, _ in cluster}) >= 3:
                artifacts.update(index for _, _, index in cluster)
    return artifacts


# Only unclaimed text is subject to these guards. Existing ownership wins.
UNOWNED_MARGIN_BAND = 0.08
SCAN_PICTURE_MIN_PAGE_SHARE = 0.80
LIST_LABEL_MAX_LINE_HEIGHTS = 2.0


# A marker inside a list item's box: a bullet, a number, or a letter or roman
# numeral with its punctuation, set apart from the item's text by more than a
# word space (half a line height) and at most as far as a hanging marker.
OWNED_LIST_LABEL = re.compile(
    rf"{BULLET}|[○□‣⁃►▸➢✓✔·–]|\(?\d{{1,3}}(?:\.\d{{1,3}})*[.)]?"
    rf"|\(?(?:[A-Za-z]|[ivxlcIVXLC]{{1,5}})[.)]"
)
OWNED_LIST_LABEL_MIN_LINE_HEIGHTS = 0.5
# Share of the item's other words that must be in the text layout read for it.
OWNED_LIST_LABEL_MIN_TEXT_MATCH = 0.8


def _mark_owned_list_labels(
    words: list[list[MeasuredGlyph]],
    owners: list[ContentTarget | None],
    elements: list[dict],
) -> None:
    """Read a marker inside a list item's box as the item's label.

    Layout often folds a marker into its item's text, and the item's glyphs
    are then read in drawing order, so a number drawn after its step is heard
    after it. The marker is the leftmost word of the item's first line, at the
    item's left edge, followed on that line by the item's text (see
    OWNED_LIST_LABEL). The item's other words must be the ones layout read for
    it, the first drawn first: where boxes and glyphs disagree, an item can
    own the end of the item above, and moving a marker ahead of that would
    read worse. An item already
    given a hanging label, or whose text a correction replaces, is left alone.
    """
    by_item: dict[int, list[tuple[int, ContentTarget]]] = {}
    for index, owner in enumerate(owners):
        if owner is not None and owner.cell_key is None:
            if elements[owner.elem_idx].get("type") == "list_item":
                by_item.setdefault(owner.elem_idx, []).append((index, owner))
    for item, owned in by_item.items():
        indices = [index for index, _ in owned]
        turn = words[indices[0]][0].turn
        if (
            _element_actual_text(elements[item])
            or any(owner.list_label or words[i][0].turn != turn for i, owner in owned)
        ):
            continue
        boxes = {i: _upright(union_bbox(g.bbox for g in words[i]), turn) for i in indices}
        # Lines go by each word's middle, as a large bullet's box can reach
        # above the line it is set on.
        middle = {i: (boxes[i]["b"] + boxes[i]["t"]) / 2 for i in indices}
        top = boxes[max(indices, key=lambda i: (middle[i], -i))]
        line = sorted(
            (i for i in indices if top["b"] <= middle[i] <= top["t"]),
            key=lambda i: (boxes[i]["l"], i),
        )
        if len(line) < 2:
            continue
        label, text = boxes[line[0]], boxes[line[1]]
        height = max(label["t"] - label["b"], 1.0)
        marker = "".join(g.text for g in words[line[0]]).strip()
        expected = re.findall(r"\w+", str(elements[item].get("text") or "").lower())
        marker_tokens = re.findall(r"\w+", marker.lower())
        if expected[: len(marker_tokens)] == marker_tokens:
            expected = expected[len(marker_tokens):]
        # Words are in drawing order.
        found = [
            token for i in indices if i != line[0]
            for token in re.findall(r"\w+", "".join(g.text for g in words[i]).lower())
        ]
        if (
            found
            and expected
            and found[0] == expected[0]
            and sum(token in set(expected) for token in found)
            >= OWNED_LIST_LABEL_MIN_TEXT_MATCH * len(found)
            and OWNED_LIST_LABEL.fullmatch(marker)
            and label["l"] <= min(boxes[i]["l"] for i in indices) + 1.0
            and OWNED_LIST_LABEL_MIN_LINE_HEIGHTS * height
            <= text["l"] - label["r"]
            <= LIST_LABEL_MAX_LINE_HEIGHTS * height
        ):
            owners[line[0]] = dataclasses.replace(dict(owned)[line[0]], list_label=True)


def _axis_gap(a: dict, b: dict, low: str, high: str) -> float:
    return max(a[low] - b[high], b[low] - a[high], 0.0)


def _column_overlap(a: dict, b: dict) -> float:
    width = min(a["r"] - a["l"], b["r"] - b["l"])
    return max(0.0, min(a["r"], b["r"]) - max(a["l"], b["l"])) / max(width, 1.0)


def _fallback_reading_order(box: dict, elements: list[dict], turn: int) -> float:
    """Place new text beside its nearest existing reading-order anchor.

    Preserve Docling's order between existing elements, including columns;
    within the gap after/before an anchor, increasing distance moves the new
    paragraph farther after/before it. What stands beside it on its own line
    (see _word_lines) is nearest, and there the left comes first.
    """
    height = max(box["t"] - box["b"], 1.0)
    anchors = []
    for elem in elements:
        if elem.get("type") not in LINK_TEXT_ELEMENT_TYPES | {"table", "figure"} or elem.get(
            "fallback"
        ):
            continue
        for raw in _element_boxes(elem):
            other = _upright(raw, turn)
            beside = _axis_gap(box, other, "l", "r") <= 2 * height and all(
                a["b"] <= (b["b"] + b["t"]) / 2 <= a["t"] for a, b in ((box, other), (other, box))
            )
            anchors.append(
                (
                    not beside,
                    _column_overlap(box, other) < 0.5,
                    _axis_gap(box, other, "b", "t"),
                    _axis_gap(box, other, "l", "r"),
                    elem["reading_order"],
                    other,
                )
            )
    if not anchors:
        return -box["t"] + box["l"] / 100000
    apart, *_, order, other = min(anchors, key=lambda item: item[:5])
    distance = abs(other["t"] - box["t"])
    offset = 0.49 * (distance + 1) / (distance + height + 1)
    after = box["t"] < other["t"] if apart else box["l"] > other["l"]
    return order + (offset if after else -offset)


def _word_lines(
    indices: list[int], words: list[list[MeasuredGlyph]], boxes: list[dict]
) -> list[list[int]]:
    """Physical lines, split at column gutters wider than two line heights."""
    lines: list[list[int]] = []
    for index in sorted(
        indices,
        key=lambda i: (
            words[i][0].turn,
            -_upright(boxes[i], words[i][0].turn)["t"],
            _upright(boxes[i], words[i][0].turn)["l"],
        ),
    ):
        box = _upright(boxes[index], words[index][0].turn)
        for line in reversed(lines):
            last = line[-1]
            other = _upright(boxes[last], words[last][0].turn)
            height = max(box["t"] - box["b"], 1.0)
            if (
                words[last][0].turn == words[index][0].turn
                and abs(box["b"] - other["b"]) <= 0.5 * height
                and _axis_gap(box, other, "l", "r") <= 2 * height
            ):
                line.append(index)
                break
        else:
            lines.append([index])
    return lines


def _line_boxes(
    measured: dict[int, MeasuredTextOp],
    owners: dict[tuple, ContentTarget | None],
    elem_idx: int,
    stream_starts: set[int] | None = None,
) -> list[dict]:
    """The box of each line of text an element holds."""
    words = [
        word
        for word in _measured_words(measured, stream_starts)[0]
        if (owner := owners.get(_glyph_key(word[0]))) is not None and owner.elem_idx == elem_idx
    ]
    boxes = [union_bbox(glyph.bbox for glyph in word) for word in words]
    return [
        union_bbox(boxes[i] for i in line)
        for line in _word_lines(list(range(len(words))), words, boxes)
    ]


def _says_too(said: str, word: list[MeasuredGlyph], held: list[list[MeasuredGlyph]]) -> bool:
    """Whether what is said in place of the words an element holds says this
    word as well: more often than they have it."""
    text = "".join(glyph.text for glyph in word).casefold()
    return said.casefold().split().count(text) > sum(
        "".join(glyph.text for glyph in other).casefold() == text for other in held
    )


def _recover_unowned_words(
    words: list[list[MeasuredGlyph]],
    owners: list[ContentTarget | None],
    targets: list[ContentTarget],
    elements: list[dict],
    frame: PageFrame,
    scanned: bool,
    vertical_rules: list[dict],
) -> None:
    """Recover text missed by layout boxes without disturbing any exact owner.

    Table rows precede hanging list labels, then the rest of a line an element
    holds part of. A line no element holds any of becomes a paragraph of its
    own: which of its neighbors it belongs with, if any, is for whoever looks
    at the page to say.
    Figure text is excluded unless an OCR layer is under a scan-sized picture.
    All comparisons run upright, like the primary ownership rule.
    """
    if all(owner is not None for owner in owners):
        return
    tables = [
        ContentTarget(i, box=region)
        for i, elem in enumerate(elements)
        if elem.get("type") == "table"
        for region in _element_boxes(elem)
    ]
    boxes = [union_bbox(g.bbox for g in word) for word in words]
    original = list(owners)
    line_boxes, line_of = {}, {}
    for line in _word_lines(list(range(len(words))), words, boxes):
        line_box = union_bbox(boxes[i] for i in line)
        for i in line:
            line_boxes[i], line_of[i] = line_box, line
    page_box = {"l": frame.left, "b": frame.bottom, "r": frame.right, "t": frame.top}
    page_turn = frame.rotation // 90
    displayed_page = _upright(page_box, page_turn)
    pending: list[int] = []
    for index, (word, raw_box) in enumerate(zip(words, boxes, strict=True)):
        if owners[index] is not None:
            continue
        turn = word[0].turn
        box = _upright(raw_box, turn)
        height = max(box["t"] - box["b"], 1.0)
        displayed = _upright(raw_box, page_turn)
        middle = (displayed["b"] + displayed["t"]) / 2
        band = UNOWNED_MARGIN_BAND * (displayed_page["t"] - displayed_page["b"])
        table = _owner_of(raw_box, tables, turn)
        if table is None and not displayed_page["b"] + band < middle < displayed_page["t"] - band:
            continue
        # Explicit pagination regions remain hidden, even when a word only
        # grazes their box and so missed the primary half-width rule.
        if any(
            elem.get("artifact_type", elem.get("type")) in {"page_header", "page_footer"}
            and any(
                _bbox_intersection(line_boxes[index], region) > 0 for region in _element_boxes(elem)
            )
            for elem in elements
        ):
            continue

        # Unowned single strokes near table geometry are usually OCR's
        # reading of a rule. Keep exactly owned letters and body words.
        if "".join(g.text for g in word) in {"|", "l", "I", "!"}:
            near_table = any(
                _axis_gap(box, _upright(target.box, turn), "l", "r") <= height / 2
                and _axis_gap(box, _upright(target.box, turn), "b", "t") <= height / 2
                for target in tables
            )
            near_rule = any(
                rule["t"] - rule["b"] >= 3 * max(rule["r"] - rule["l"], 1)
                and _axis_gap(box, rule, "l", "r") <= height / 2
                and _axis_gap(box, rule, "b", "t") == 0
                for raw_rule in vertical_rules for rule in [_upright(raw_rule, turn)]
            )
            if near_table or near_rule:
                continue
        if table is not None:
            rows: dict[int, list[ContentTarget]] = {}
            for target in targets:
                if (
                    target.elem_idx == table.elem_idx and target.cell_key is not None
                    and target.passage is None and target.item is None
                ):
                    rows.setdefault(target.cell_key[0], []).append(target)
            if rows:
                row = min(
                    rows.values(),
                    key=lambda cells: (
                        _axis_gap(box, union_bbox(_upright(c.box, turn) for c in cells), "b", "t"),
                        abs(
                            sum(
                                _upright(c.box, turn)["b"] + _upright(c.box, turn)["t"]
                                for c in cells
                            )
                            / (2 * len(cells))
                            - (box["b"] + box["t"]) / 2
                        ),
                    ),
                )
                owners[index] = min(
                    row,
                    key=lambda cell: (
                        -max(
                            0,
                            min(box["r"], _upright(cell.box, turn)["r"])
                            - max(box["l"], _upright(cell.box, turn)["l"]),
                        ),
                        _axis_gap(box, _upright(cell.box, turn), "l", "r"),
                        abs(
                            sum(_upright(cell.box, turn)[s] for s in ("l", "r"))
                            - box["l"]
                            - box["r"]
                        ),
                    ),
                )
                continue

        labels = []
        for target in targets:
            elem = elements[target.elem_idx]
            if elem.get("type") not in LINK_TEXT_ELEMENT_TYPES:
                continue
            other = _upright(target.box, turn)
            if (
                elem.get("type") == "list_item"
                and 0 <= other["l"] - box["r"] <= LIST_LABEL_MAX_LINE_HEIGHTS * height
            ):
                # Use the item's actual owned words, not its multi-line box,
                # to establish that the number is on the same physical line.
                if any(
                    owner is not None
                    and owner.elem_idx == target.elem_idx
                    and words[j][0].turn == turn
                    and abs(
                        sum(_upright(boxes[j], turn)[s] for s in ("b", "t")) - box["b"] - box["t"]
                    )
                    <= height
                    for j, owner in enumerate(original)
                ):
                    labels.append((other["l"] - box["r"], target))
        if labels:
            owners[index] = dataclasses.replace(
                min(labels, key=lambda item: item[:1])[1], list_label=True
            )
            continue

        pictures = [
            region
            for elem in elements
            if elem.get("type") in {"figure", "picture"}
            for region in _element_boxes(elem)
            if _owner_of(raw_box, [ContentTarget(0, box=region)], turn)
        ]
        scan_picture = scanned and any(
            _bbox_intersection(region, page_box)
            >= SCAN_PICTURE_MIN_PAGE_SHARE * _bbox_area(page_box)
            for region in pictures
        )
        if pictures and not scan_picture:
            continue
        # A correction's ActualText replaces all its descendants; new words
        # must get their own P rather than be hidden by it, unless it says them.
        beside = [
            (_axis_gap(box, _upright(boxes[j], turn), "l", "r"), j)
            for j in line_of[index]
            if (owner := original[j]) is not None
            and (elem := elements[owner.elem_idx]).get("type") in LINK_TEXT_ELEMENT_TYPES
            and elem.get("type") != "formula"
            and (
                not (said := _element_actual_text(elem))
                or _says_too(said, word, [
                    other for other, its in zip(words, owners, strict=True)
                    if its is not None and its.elem_idx == owner.elem_idx
                ])
            )
        ]
        if beside and not scan_picture:
            owners[index] = original[min(beside)[1]]
        else:
            pending.append(index)

    # A physical line is a safe P boundary when layout supplied no text box.
    lines = _word_lines(pending, words, boxes)
    for line in lines:
        raw_box = union_bbox(boxes[i] for i in line)
        turn = words[line[0]][0].turn
        elem = {
            "type": "paragraph",
            "page": elements[0].get("page", 0) if elements else 0,
            "bbox": raw_box,
            "fallback": True,
            "reading_order": _fallback_reading_order(_upright(raw_box, turn), elements, turn),
        }
        target = ContentTarget(len(elements), box=raw_box)
        elements.append(elem)
        for index in line:
            owners[index] = target


def _page_vertical_rules(owner, initial_ctm=IDENTITY, ancestors=frozenset()) -> list[dict]:
    """Painted straight rules in page coordinates, including inside forms."""
    try:
        instructions = _strip_existing_markers(
            list(pikepdf.parse_content_stream(owner)), owner.get("/Resources")
        )
    except pikepdf.PdfError:
        return []
    ctm, stack, pending, rules = initial_ctm, [], [], []
    point = None
    for instruction in instructions:
        op, operands = str(instruction.operator), instruction.operands
        if op == "q":
            stack.append(ctm)
        elif op == "Q" and stack:
            ctm = stack.pop()
        elif op == "cm" and len(operands) == 6:
            ctm = _mat_multiply(tuple(float(v) for v in operands), ctm)
        elif op in {"m", "l"} and len(operands) == 2:
            end = _transform_point(ctm, *(float(v) for v in operands))
            if op == "l" and point is not None:
                pending.append({"l": min(point[0], end[0]), "r": max(point[0], end[0]),
                                "b": min(point[1], end[1]), "t": max(point[1], end[1])})
            point = end
        elif op == "re" and len(operands) == 4:
            x, y, width, height = (float(v) for v in operands)
            points = [_transform_point(ctm, a, b) for a, b in
                      [(x, y), (x + width, y), (x + width, y + height), (x, y + height)]]
            for first, last in zip(points, points[1:] + points[:1], strict=True):
                pending.append({"l": min(first[0], last[0]), "r": max(first[0], last[0]),
                                "b": min(first[1], last[1]), "t": max(first[1], last[1])})
        elif op in PATH_PAINTING_OPERATORS:
            if op != "n":
                rules.extend(box for box in pending if
                             min(box["r"] - box["l"], box["t"] - box["b"]) <= 2
                             and max(box["r"] - box["l"], box["t"] - box["b"]) >= 6)
            pending, point = [], None
    for call in _extract_form_invocations(owner, instructions):
        if call.stream.objgen not in ancestors:
            rules.extend(_page_vertical_rules(
                call.stream, _mat_multiply(call.initial_ctm, initial_ctm),
                ancestors | {call.stream.objgen},
            ))
    return rules


def _page_has_hidden_text(owner, ancestors=frozenset()) -> bool:
    try:
        instructions = _strip_existing_markers(
            list(pikepdf.parse_content_stream(owner)), owner.get("/Resources")
        )
    except pikepdf.PdfError:
        return False
    if _text_runs_look_like_hidden_ocr_layer(_extract_text_show_runs(instructions)):
        return True
    return any(
        _page_has_hidden_text(call.stream, ancestors | {call.stream.objgen})
        for call in _extract_form_invocations(owner, instructions)
        if call.stream.objgen not in ancestors
    )


def _owner_of_glyphs(
    glyphs: list[MeasuredGlyph], word_owners: dict[tuple, ContentTarget | None]
) -> ContentTarget | None:
    """The owner most of these glyphs' words have."""
    counts = Counter(word_owners.get(_glyph_key(glyph)) for glyph in glyphs if glyph.text.strip())
    if not counts:
        counts = Counter(word_owners.get(_glyph_key(glyph)) for glyph in glyphs)
    return counts.most_common(1)[0][0] if counts else None


def _best_bbox_match(
    target_bbox: dict[str, float] | None,
    items: list[dict[str, Any]] | None,
    *,
    margin: float = 0.0,
) -> dict[str, Any] | None:
    """The item the target region overlaps best, or, when it overlaps none,
    the one it comes nearest to within ``margin``."""
    if not target_bbox or not items:
        return None

    expanded_bbox = _expand_bbox(target_bbox, margin)
    best_item: dict[str, Any] | None = None
    best_score = (0.0, 0.0)
    for item in items:
        if not isinstance(item, dict):
            continue
        for bbox in _element_boxes(item):
            overlap = _bbox_intersection(target_bbox, bbox)
            relaxed_overlap = _bbox_intersection(expanded_bbox, bbox)
            score = max(
                _bbox_iou(target_bbox, bbox),
                _containment_ratio(target_bbox, bbox),
                _containment_ratio(bbox, target_bbox),
            )
            if overlap <= 0 and relaxed_overlap <= 0 and score < 0.5:
                continue
            if (score, relaxed_overlap) > best_score:
                best_item = item
                best_score = (score, relaxed_overlap)
    return best_item
