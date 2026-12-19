"""Prepare and rewrite marked content, including reading-order votes and scan overlays."""

import dataclasses
import logging
import math
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

import pikepdf

from app.pipeline.element_text import (
    LIGATURES,
    SPACING_ACCENT_AFTER_LETTER,
    SPACING_ACCENTS,
    readable,
)
from app.pipeline.page_frame import PageFrame
from app.pipeline.page_glyphs import MeasuredGlyph, MeasuredTextOp
from app.pipeline.reading_order import choose_order
from app.pipeline.tagger_content_geometry import (
    ContentRegion,
    TextShowRun,
    _apply_measured_geometry,
    _extract_content_regions,
    _extract_form_invocations,
    _extract_painted_regions,
    _extract_text_show_runs,
    _measured_by_instruction,
    _page_content_bbox,
    _split_text_ops_across_targets,
    _strip_existing_markers,
)
from app.pipeline.tagger_geometry import (
    CONTENT_PAINT_OPERATORS,
    IDENTITY,
    LINK_TEXT_ELEMENT_TYPES,
    PATH_CONSTRUCTION_OPERATORS,
    PATH_PAINTING_OPERATORS,
    TEXT_SHOW_OPERATORS,
    ContentTarget,
    _as_positive_int,
    _bbox_area,
    _bbox_intersection,
    _bbox_intersection_box,
    _containment_ratio,
    _glyph_key,
    _mat_multiply,
    _region_bbox,
)
from app.pipeline.tagger_ownership import (
    _content_targets,
    _owner_of,
    _owner_of_glyphs,
    _page_has_hidden_text,
    _upright,
    _word_owners,
)
from app.pipeline.tagger_semantics import (
    _element_accessible_text,
    _element_actual_text,
    _formula_alt_text,
    _is_weak_figure_alt_text,
    is_placeholder_alt_text,
)
from app.pipeline.tagger_structure import StructTreeBuilder, _union_box

logger = logging.getLogger(__name__)


def _instruction_paints_content(instr: Any) -> bool:
    op = str(instr.operator) if hasattr(instr, "operator") else ""
    return op in CONTENT_PAINT_OPERATORS


def _artifact_properties_for_element(elem: dict | None) -> pikepdf.Dictionary | None:
    if not isinstance(elem, dict):
        return None

    artifact_type = str(elem.get("artifact_type") or "").strip().lower()
    properties = pikepdf.Dictionary()
    if artifact_type == "page_header":
        properties["/Type"] = pikepdf.Name("/Pagination")
        properties["/Subtype"] = pikepdf.Name("/Header")
        properties["/Attached"] = pikepdf.Array([pikepdf.Name("/Top")])
    elif artifact_type == "page_footer":
        properties["/Type"] = pikepdf.Name("/Pagination")
        properties["/Subtype"] = pikepdf.Name("/Footer")
        properties["/Attached"] = pikepdf.Array([pikepdf.Name("/Bottom")])
    elif artifact_type == "pagination":
        properties["/Type"] = pikepdf.Name("/Pagination")
    elif artifact_type in {"layout", "decorative", "decoration"}:
        properties["/Type"] = pikepdf.Name("/Layout")
    elif artifact_type == "background":
        properties["/Type"] = pikepdf.Name("/Background")
    elif artifact_type == "page":
        properties["/Type"] = pikepdf.Name("/Page")

    bbox = elem.get("bbox")
    if isinstance(bbox, dict):
        try:
            rect = [
                float(bbox["l"]),
                float(bbox["b"]),
                float(bbox["r"]),
                float(bbox["t"]),
            ]
        except (KeyError, TypeError, ValueError):
            rect = []
        if len(rect) == 4 and rect[2] > rect[0] and rect[3] > rect[1]:
            properties["/BBox"] = pikepdf.Array(rect)

    return properties if len(properties) else None


def _fragment_tag_for_element(elem: dict) -> str | None:
    elem_type = elem.get("type", "")
    if elem_type == "heading":
        level = _as_positive_int(elem.get("level", 1), default=1)
        return f"H{max(1, min(6, level))}"
    if elem_type == "figure":
        return "Figure"
    if elem_type == "list_item":
        return "LBody"
    if elem_type == "code":
        return "Code"
    if elem_type == "formula":
        return "Formula"
    if elem_type == "note":
        return "Note"
    if elem_type == "reference":
        return "Reference"
    if elem_type == "bib_entry":
        return "BibEntry"
    if elem_type == "caption":
        return "Caption"
    if elem_type == "toc_caption":
        return "Caption"
    if elem_type in {"toc_item", "toc_item_table"}:
        return "TOCI"
    if elem_type == "paragraph":
        return "P"
    return None


def _allocate_fragment_mcid(
    builder: StructTreeBuilder,
    elem: dict,
    page_index: int,
    page_ref: pikepdf.Object,
    alt_lookup: dict[int, str],
    decorative_figures: set[int],
    *,
    stream_owner: pikepdf.Object | None = None,
) -> tuple[str, int, str | None] | None:
    """Allocate an MCID for one fragmented content run."""
    if elem.get("type") == "figure":
        if elem.get("figure_index") in decorative_figures:
            return None
        if paragraph := elem.get("_figure_text_box"):
            elem = paragraph
    tag = _fragment_tag_for_element(elem)
    if tag is None:
        return None

    existing_elem = builder.source_element_struct(elem)
    if existing_elem is not None:
        mcid = builder.add_mcr_to_struct_elem(
            existing_elem,
            page_index,
            page_ref,
            stream_owner=stream_owner,
        )
        return tag, mcid, None

    elem_type = elem.get("type", "")
    elem_lang = elem.get("lang")
    # A formula's glyphs are often a math font's, which a screen reader
    # cannot read, so its text is always its replacement text, on a Span
    # holding the formula's content (BPG 4.3.2.1, Example B).
    actual_text = (
        _element_accessible_text(elem) if elem_type == "formula" else _element_actual_text(elem)
    ) or None

    if elem_type == "heading":
        mcid = builder.add_heading(
            _as_positive_int(elem.get("level", 1), default=1),
            page_index,
            page_ref,
            _element_accessible_text(elem),
            lang=elem_lang,
            stream_owner=stream_owner,
            is_title=bool(elem.get("_is_title")),
        )
    elif elem_type == "figure":
        fig_idx = elem.get("figure_index")
        if fig_idx in decorative_figures:
            return None
        alt = next(
            (
                candidate.strip()
                for candidate in (alt_lookup.get(fig_idx), elem.get("caption"), elem.get("text"))
                if isinstance(candidate, str) and not is_placeholder_alt_text(candidate)
            ),
            None,
        )
        mcid = builder.add_figure(
            page_index,
            page_ref,
            alt_text=alt,
            stream_owner=stream_owner,
        )
        actual_text = elem.get("author_actual_text")
    elif elem_type == "list_item":
        mcid = builder.add_list_item(
            page_index,
            page_ref,
            elem.get("list_group_ref"),
            parent_list_group_ref=elem.get("parent_list_group_ref"),
            marker=elem.get("marker"),
            enumerated=bool(elem.get("enumerated", False)),
            stream_owner=stream_owner,
        )
    elif elem_type == "code":
        mcid = builder.add_code(
            page_index,
            page_ref,
            lang=elem_lang,
            stream_owner=stream_owner,
        )
    elif elem_type == "formula":
        formula_alt = _formula_alt_text(actual_text or _element_accessible_text(elem))
        mcid = builder.add_formula(
            page_index,
            page_ref,
            alt_text=formula_alt or None,
            stream_owner=stream_owner,
        )
    elif elem_type == "note":
        mcid = builder.add_note(
            page_index,
            page_ref,
            stream_owner=stream_owner,
        )
    elif elem_type == "reference":
        mcid = builder.add_reference(
            page_index,
            page_ref,
            stream_owner=stream_owner,
        )
    elif elem_type == "bib_entry":
        mcid = builder.add_bib_entry(
            page_index,
            page_ref,
            stream_owner=stream_owner,
        )
    elif elem_type == "caption":
        mcid = builder.add_caption(
            page_index,
            page_ref,
            stream_owner=stream_owner,
        )
    elif elem_type == "toc_caption":
        mcid = builder.add_toc_caption(
            page_index,
            page_ref,
            elem.get("toc_group_ref"),
            stream_owner=stream_owner,
        )
    elif elem_type in {"toc_item", "toc_item_table"}:
        mcid = builder.add_toc_item(
            page_index,
            page_ref,
            elem.get("toc_group_ref"),
            stream_owner=stream_owner,
        )
    else:
        mcid = builder.add_paragraph(
            page_index,
            page_ref,
            lang=elem_lang,
            stream_owner=stream_owner,
        )

    builder.remember_source_element(elem, stream_owner or page_ref, mcid)
    struct_elem = builder.source_element_struct(elem)
    if elem_lang and struct_elem is not None:
        struct_elem["/Lang"] = pikepdf.String(elem_lang)
    if actual_text and struct_elem is not None:
        # An element's text covers all of its fragments, so it goes on the
        # structure tree rather than on the first fragment's marked content,
        # where the later fragments' own glyphs would be read again. A
        # Figure's source /ActualText stays the Figure's.
        if elem_type == "figure":
            struct_elem["/ActualText"] = pikepdf.String(actual_text)
        else:
            builder.set_actual_text(struct_elem, actual_text)
    return tag, mcid, None


def _is_full_page_scan_image_region(
    region: ContentRegion,
    content_owner,
    elements: list[dict],
) -> bool:
    if region.kind != "image" or not region.bbox:
        return False
    if not any(
        elem.get("type") in LINK_TEXT_ELEMENT_TYPES and isinstance(elem.get("bbox"), dict)
        for elem in elements
    ):
        return False
    content_bbox = _page_content_bbox(content_owner)
    if not content_bbox:
        return False
    return (
        _containment_ratio(region.bbox, content_bbox) >= 0.85
        and _containment_ratio(content_bbox, region.bbox) >= 0.85
    )


def _resolved_figure_alt_for_tagging(elem: dict, alt_lookup: dict[int, str]) -> str:
    fig_idx = elem.get("figure_index")
    alt = (
        alt_lookup.get(fig_idx)
        or elem.get("caption")
        or elem.get("text")
    )
    if not isinstance(alt, str):
        return ""
    alt = " ".join(alt.split()).strip()
    if _is_weak_figure_alt_text(alt):
        return ""
    return alt


def _image_region_targets(
    prepared: "PreparedContent",
    elements: list[dict],
    alt_lookup: dict[int, str],
    decorative_figures: set[int],
    pictures: "FigurePictures",
) -> tuple[list[tuple[ContentRegion, int]], set[int]]:
    """Figures that are part of a larger image, each with the image it is in.

    An image belongs to at most one figure (see _figure_of) and a scan behind
    the page's text to none, so a described region of one may have no content
    of its own to tag. An image much larger than its figure becomes an
    artifact when the figure has its region or a picture of its own, and stays
    the figure's otherwise, so that the description is not lost. Also returns
    the decorative figures whose image is an artifact."""
    overlay_targets: list[tuple[ContentRegion, int]] = []
    decorative_covered: set[int] = set()
    marks = prepared.marks
    # An image marked as text is inside that text's /ActualText (see
    # _prepare_content_stream), which must stay whole.
    images = [
        region
        for region in prepared.regions
        if region.kind == "image" and not isinstance(marks.get(region.start_idx), ContentTarget)
    ]
    for elem_idx, elem in enumerate(elements):
        box = elem.get("bbox")
        if elem.get("type") != "figure" or not isinstance(box, dict):
            continue
        larger = [
            region for region in images
            if marks.get(region.start_idx) == elem_idx and _is_much_larger(region.bbox, box)
        ]
        # A few lines or a tiny icon in the figure are not its picture.
        if pictures.covered.get(elem_idx, 0.0) < (0.5 if larger else 0.1):
            # Painting a see-through image again would darken it. The first of
            # equals is a layered scan's background: what is painted after it
            # stays on top.
            image = max(
                (region for region in images if region.opaque),
                key=lambda region: _containment_ratio(box, region.bbox), default=None,
            )
            if image is None or _containment_ratio(box, image.bbox) < 0.95:
                continue
            if elem.get("figure_index") in decorative_figures:
                if marks.get(image.start_idx) == _ARTIFACT_MARK:
                    decorative_covered.add(elem_idx)
                continue
            if elem.get("_figure_text_box") or not _resolved_figure_alt_for_tagging(elem, alt_lookup):
                continue
            overlay_targets.append((image, elem_idx))
        for region in larger:
            marks[region.start_idx] = _ARTIFACT_MARK
    return overlay_targets, decorative_covered


def _keep_scanned_text_figures(
    elements: list[dict], text_runs: list[TextShowRun], alt_lookup: dict[int, str],
) -> None:
    """Keep a described region of a scan a figure, however much OCR text is in it.

    A figure dense with text is tagged as that text alone (see
    _figure_text_elements). That holds for text the page shows; over a scan
    the text is OCR's reading of the picture, which the description is also of."""
    shown = [run for run in text_runs if run.render_mode != 3]
    for elem in elements:
        if (
            elem.get("_figure_text_box")
            and _resolved_figure_alt_for_tagging(elem, alt_lookup)
            and not any(_owner_of(run.bbox, [ContentTarget(0, box=elem["bbox"])]) for run in shown)
        ):
            del elem["_figure_text_box"]


def _make_clipped_image_figure_instructions(
    region: ContentRegion,
    elem: dict,
    builder: StructTreeBuilder,
    page_index: int,
    page_ref: pikepdf.Object,
    alt_lookup: dict[int, str],
    decorative_figures: set[int],
    *,
    stream_owner: pikepdf.Object | None = None,
) -> list[pikepdf.ContentStreamInstruction]:
    """Paint one figure's part of an image again, as that figure's content.

    For use right after the image's own Do: its graphics state and clip still
    apply, and whatever the page paints later stays on top."""
    clip_bbox = _bbox_intersection_box(elem.get("bbox"), region.bbox)
    if not clip_bbox:
        return []
    if clip_bbox["r"] - clip_bbox["l"] <= 1.0 or clip_bbox["t"] - clip_bbox["b"] <= 1.0:
        return []
    try:
        to_image = pikepdf.Matrix(*region.ctm).inverse()
    except ValueError:
        return []
    corners = [
        to_image.transform((clip_bbox[x], clip_bbox[y]))
        for x, y in (("l", "b"), ("r", "b"), ("r", "t"), ("l", "t"))
    ]

    allocated = _allocate_fragment_mcid(
        builder,
        elem,
        page_index,
        page_ref,
        alt_lookup,
        decorative_figures,
        stream_owner=stream_owner,
    )
    if allocated is None:
        return []
    tag, mcid, _actual_text = allocated
    builder.note_content_box(stream_owner or page_ref, mcid, page_index, clip_bbox)

    def instruction(operator: str, *operands) -> pikepdf.ContentStreamInstruction:
        return pikepdf.ContentStreamInstruction(list(operands), pikepdf.Operator(operator))

    return [
        _make_bdc(tag, mcid),
        instruction("q"),
        instruction("m", *corners[0]),
        *(instruction("l", *corner) for corner in corners[1:]),
        instruction("h"),
        instruction("W"),
        instruction("n"),
        instruction("Do", pikepdf.Name(region.xobject_name)),
        instruction("Q"),
        _make_emc(),
    ]


def _make_bdc(
    struct_type: str,
    mcid: int,
    *,
    actual_text: str | None = None,
) -> pikepdf.ContentStreamInstruction:
    attributes = pikepdf.Dictionary({"/MCID": mcid})
    normalized_actual_text = str(actual_text or "").strip()
    if normalized_actual_text:
        attributes["/ActualText"] = pikepdf.String(normalized_actual_text)
    return pikepdf.ContentStreamInstruction(
        [pikepdf.Name(f"/{struct_type}"), attributes],
        pikepdf.Operator("BDC"),
    )


def _make_emc() -> pikepdf.ContentStreamInstruction:
    return pikepdf.ContentStreamInstruction([], pikepdf.Operator("EMC"))


def _figure_of(
    region: ContentRegion,
    elements: list[dict],
    content_owner,
    page,
) -> int | None:
    """The figure an image belongs to: the one whose box and the image's
    overlap by at least half of the smaller of the two (an image cropped to
    the figure, or a figure made of several images). A full-page scan
    behind a page's text belongs to none, and an image that fills its form
    only to a figure of its size, not to a small one drawn over it."""
    box = _region_bbox(region)
    if not box or _is_full_page_scan_image_region(region, page, elements):
        return None
    fills_form = _is_full_page_scan_image_region(region, content_owner, elements)
    best: int | None = None
    best_share = 0.5
    for idx, elem in sorted(enumerate(elements), key=lambda pair: pair[1].get("_docling_order", pair[0])):
        figure_box = elem.get("bbox")
        if elem.get("type") != "figure" or not isinstance(figure_box, dict):
            continue
        if fills_form and _is_much_larger(box, figure_box):
            continue
        smaller = min(_bbox_area(box), _bbox_area(figure_box))
        share = _bbox_intersection(box, figure_box) / smaller if smaller > 0 else 0.0
        if share >= best_share:
            best, best_share = idx, share
    return best


def _is_much_larger(image: dict[str, float] | None, figure: dict[str, float]) -> bool:
    """Whether a figure is a small part of an image rather than a picture of
    the whole, with a box drawn a little tight."""
    return _bbox_area(figure) < 0.5 * _bbox_area(image)


def _figure_of_drawing(region: ContentRegion, elements: list[dict]) -> int | None:
    """The figure a drawn shape is part of: the smallest whose box holds at
    least 90% of what shows of it. A rule or border that reaches out of the
    figure is the page's, and one in a table is the table's."""
    holders = [
        (_bbox_area(elem["bbox"]), idx)
        for idx, elem in enumerate(elements)
        if elem.get("type") in {"figure", "table"}
        and _containment_ratio(region.bbox, elem.get("bbox")) >= 0.9
    ]
    idx = min(holders)[1] if holders else None
    return idx if idx is not None and elements[idx]["type"] == "figure" else None


@dataclass
class FigurePictures:
    """What a page's content, in its forms too, has of each figure, by the
    figure's position in ``elements``."""

    # The described figures that shapes are the picture of.
    drawn: set[int]
    # The share of each figure's box that those shapes, or images that are not
    # much larger than the figure, cover.
    covered: dict[int, float]


def _figure_pictures(page, elements: list[dict], described: set[int]) -> FigurePictures:
    """Find the shapes and images that the page's figures consist of.

    Where a figure lies in an image that is not its own (a photo behind the
    page's text, or a poster that the figure is a small part of), the image may
    be its picture and a bar across it is not: there the shapes must span at
    least half of the figure."""
    figures = {
        idx for idx, elem in enumerate(elements)
        if elem.get("type") == "figure" and isinstance(elem.get("bbox"), dict)
        and elem.get("figure_index") in described
    }
    spans: dict[int, dict[str, float]] = {}
    over_image: set[int] = set()
    covered: dict[int, float] = {}
    painted: dict[int, float] = {}

    def visit(owner, initial_ctm=IDENTITY, ancestors=frozenset()) -> None:
        try:
            instructions = _strip_existing_markers(
                list(pikepdf.parse_content_stream(owner)), owner.get("/Resources")
            )
        except pikepdf.PdfError:
            return
        for region in _extract_painted_regions(instructions, owner, initial_ctm=initial_ctm):
            box = region.bbox
            if region.kind == "image":
                own = _figure_of(region, elements, owner, page)
                if own is not None and _is_much_larger(box, elements[own]["bbox"]):
                    own = None
                if own is not None:
                    share = _containment_ratio(elements[own]["bbox"], box)
                    covered[own] = covered.get(own, 0.0) + share
                over_image.update(
                    idx for idx in figures
                    if idx != own and _containment_ratio(elements[idx]["bbox"], box) >= 0.95
                )
                continue
            idx = _figure_of_drawing(region, elements)
            if idx in figures and box is not None:
                span = spans.setdefault(idx, dict(box))
                for side, outer in (("l", min), ("b", min), ("r", max), ("t", max)):
                    span[side] = outer(span[side], box[side])
                # A line across a figure spans it without covering it.
                painted[idx] = painted.get(idx, 0.0) + _containment_ratio(elements[idx]["bbox"], box)
        for call in _extract_form_invocations(owner, instructions):
            if call.stream.objgen not in ancestors:
                visit(
                    call.stream, _mat_multiply(call.initial_ctm, initial_ctm),
                    ancestors | {call.stream.objgen},
                )

    if figures:
        visit(page)
    drawn = {
        idx for idx, span in spans.items()
        if idx not in over_image or _containment_ratio(elements[idx]["bbox"], span) >= 0.5
    }
    for idx in drawn:
        covered[idx] = covered.get(idx, 0.0) + painted[idx]
    return FigurePictures(drawn, covered)


def _mark_drawings(
    prepared: "PreparedContent", elements: list[dict], painted: list[ContentRegion],
    drawn_figures: set[int],
) -> None:
    """Mark the shapes of the given figures as theirs, but not the panel
    behind a figure tagged as the text it shows.

    What only sets up a shape joins it to the figure's content before it, so
    that a drawing is one piece of content and not one for every line. (A
    marked-content sequence need not balance q and Q, only BT and ET.)"""
    marks, instructions = prepared.marks, prepared.instructions
    for region in painted:
        if region.kind != "drawing":
            continue
        figure = _figure_of_drawing(region, elements)
        if figure is None or figure not in drawn_figures or region.start_idx in marks:
            continue
        if elements[figure].get("_figure_text_box"):
            continue
        before = region.start_idx - 1
        while (
            before >= 0 and before not in marks
            and not _instruction_paints_content(instructions[before])
            and str(instructions[before].operator) not in {"BT", "ET", "BMC", "BDC", "EMC"}
        ):
            before -= 1
        joined = before >= 0 and marks.get(before) == figure
        for idx in range(before + 1 if joined else region.start_idx, region.end_idx):
            marks[idx] = figure


_ARTIFACT_MARK: Literal["artifact"] = "artifact"
_PASSTHROUGH_MARK: Literal["passthrough"] = "passthrough"


@dataclass
class PreparedContent:
    instructions: list
    regions: list[ContentRegion]
    text_runs: list[TextShowRun]
    marks: dict[int, ContentTarget | int | Literal["artifact", "passthrough"]]
    passthrough: list[ContentRegion]
    # Glyphs read otherwise (see _glyph_corrections): by the instruction
    # that begins showing them, the instruction that ends it and what they
    # read as.
    corrections: dict[int, tuple[int, str]] = dataclasses.field(default_factory=dict)


def _reads_as_its_glyphs(elements: list[dict], target: ContentTarget) -> bool:
    """Whether a target's glyphs are what is read: not a formula's, a
    figure's or an artifact's, nor those of an element or cell whose whole
    text is replaced (see _allocate_fragment_mcid)."""
    elem = elements[target.elem_idx]
    if target.cell is not None:
        return not str(target.cell.get("actual_text") or "").strip()
    return elem.get("type") not in {"formula", "figure", "artifact"} and not _element_actual_text(elem)


def _drawn_over(accent: MeasuredGlyph, letter: MeasuredGlyph) -> bool:
    """Whether an accent glyph is drawn over a letter: its middle lies
    within the letter's width."""
    middle = (accent.bbox["l"] + accent.bbox["r"]) / 2
    return letter.bbox["l"] <= middle <= letter.bbox["r"]


def _glyph_corrections(
    instructions: list,
    measured: dict[int, MeasuredTextOp],
    word_owners: dict[tuple, ContentTarget | None],
    elements: list[dict],
) -> dict[tuple, tuple[int, str]]:
    """The owned glyphs whose text reads otherwise, by glyph key: each
    with the correction it belongs to and the correction's text.

    A presentation-form ligature (U+FB00-FB06) reads as its letters, and a
    spacing accent drawn over the letter just before or after it, of the
    same owner, reads with that letter as one accented letter (see
    element_text.readable). The correction is /ActualText on Span marked
    content around exactly those glyphs, as the Tagged PDF Best Practice
    Guide gives for ligatures (5.5.3.1, 4.3.2.2), so that the rest of the
    element, and any link in it, keeps its own glyphs.

    A reader places a replacement that spans several text-showing
    instructions at the first (PDFium does), so a Span across instructions
    must begin with the letter: an accent drawn first, by another
    instruction than its letter, is left as drawn, or the letter's text
    would sit in the accent's narrower box and split the word."""
    # The glyphs of each text object, in drawing order, with their owner
    # and instruction; owner None where the glyphs are read as they are
    # drawn anyway: unowned, or inside a replacement the PDF already had
    # (a retained source Span).
    runs: list[list[tuple[tuple, MeasuredGlyph, ContentTarget | None, int]]] = [[]]
    replaced = 0
    for index, instruction in enumerate(instructions):
        operator = str(instruction.operator)
        if operator in {"BT", "ET"}:
            runs.append([])
        elif operator in {"BDC", "BMC"}:
            replaced += 1
        elif operator == "EMC":
            replaced = max(0, replaced - 1)
        elif (op := measured.get(index)) is not None and operator in TEXT_SHOW_OPERATORS:
            for glyph in op.glyphs:
                key = _glyph_key(glyph)
                owner = word_owners.get(key)
                if replaced or owner is None or not _reads_as_its_glyphs(elements, owner):
                    owner = None
                runs[-1].append((key, glyph, owner, index))
    fixes: dict[tuple, tuple[int, str]] = {}
    for run in runs:
        for index, (key, glyph, owner, drawn_by) in enumerate(run):
            if owner is None or key in fixes:
                continue
            if any(char in LIGATURES for char in glyph.text):
                fixes[key] = (len(fixes), readable(glyph.text))
            elif glyph.text in SPACING_ACCENTS:
                for offset in (-1, 1):
                    if not 0 <= index + offset < len(run):
                        continue
                    letter_key, letter, letter_owner, letter_drawn_by = run[index + offset]
                    if (
                        letter_owner == owner
                        and letter_key not in fixes
                        and (offset < 0 or letter_drawn_by == drawn_by)
                        and SPACING_ACCENT_AFTER_LETTER.fullmatch(letter.text + glyph.text)
                        and _drawn_over(glyph, letter)
                    ):
                        group = (len(fixes), readable(letter.text + glyph.text))
                        fixes[letter_key] = fixes[key] = group
                        break
    return fixes


def _split_corrected_glyphs(
    instructions: list,
    measured: dict[int, MeasuredTextOp],
    word_owners: dict[tuple, ContentTarget | None],
    elements: list[dict],
) -> tuple[list, dict[int, MeasuredTextOp], list[int] | None, dict[int, tuple[int, str]]]:
    """Cut each text-showing instruction where a corrected glyph run
    begins or ends (see _glyph_corrections), as owners are cut; returns
    the instructions, their measurements, each old index's new index (None
    when nothing was cut) and the corrections (see PreparedContent).

    A correction drawn by two instructions (an accent from another font)
    is one correction from the first to the second, never one per
    instruction: that would leave one with an empty /ActualText, which
    PDFium ignores, so the letter would be read twice."""
    fixes = _glyph_corrections(instructions, measured, word_owners, elements)
    if not fixes:
        return instructions, measured, None, {}
    pieces: dict[tuple, tuple] = {}
    for op in measured.values():
        keys = [_glyph_key(glyph) for glyph in op.glyphs]
        if any(key in fixes for key in keys):
            for key in keys:
                pieces[key] = ("fix", fixes[key][0]) if key in fixes else ("text",)
    instructions, measured, new_index = _split_text_ops_across_targets(
        instructions, measured, pieces
    )
    texts = dict(fixes.values())
    glyphs_of: dict[int, set[tuple]] = {}
    for key, (group, _) in fixes.items():
        glyphs_of.setdefault(group, set()).add(key)
    # Each drawing of a correction's glyphs (the same glyphs may be drawn
    # again, over themselves) runs from its first piece until it has shown
    # them all.
    started: dict[int, tuple[int, set[tuple]]] = {}
    corrections: dict[int, tuple[int, str]] = {}
    for index in sorted(measured):
        keys = {_glyph_key(glyph) for glyph in measured[index].glyphs}
        kinds = {pieces.get(key) for key in keys}
        if len(kinds) != 1 or (kind := next(iter(kinds))) is None or kind[0] != "fix":
            continue
        start, shown = started.pop(kind[1], (index, set()))
        if (shown := shown | keys) >= glyphs_of[kind[1]]:
            corrections[start] = (index, texts[kind[1]])
        else:
            started[kind[1]] = (start, shown)
    return instructions, measured, new_index, corrections


def _prepare_content_stream(
    content_owner,
    page_index: int,
    elements: list[dict],
    *,
    page,
    initial_ctm: tuple[float, float, float, float, float, float] = IDENTITY,
    passthrough_regions: list[ContentRegion] | None = None,
    measured_ops: list[MeasuredTextOp] | None = None,
    word_owners: dict[tuple, ContentTarget | None] | None = None,
) -> PreparedContent | None:
    """Assign content to elements without writing tags. Used both for the
    drawing-order vote and the rewrite, including split strings and cells."""
    try:
        instructions = list(pikepdf.parse_content_stream(content_owner))
    except Exception as e:
        logger.warning(f"Could not parse content stream for page {page_index}: {e}")
        return None

    instructions = _strip_existing_markers(instructions, content_owner.get("/Resources"))
    if not instructions:
        return None

    passthrough_regions = passthrough_regions or []
    targets = _content_targets(elements)
    measured = _measured_by_instruction(instructions, measured_ops)
    if measured is not None:
        if word_owners is None:
            word_owners = _word_owners(measured, targets)
        instructions, measured, new_index = _split_text_ops_across_targets(
            instructions, measured, word_owners
        )
        passthrough_regions = [
            dataclasses.replace(
                region, start_idx=new_index[region.start_idx], end_idx=new_index[region.end_idx]
            )
            for region in passthrough_regions
        ]
    word_owners = word_owners or {}
    corrections: dict[int, tuple[int, str]] = {}
    if measured is not None:
        instructions, measured, new_index, corrections = _split_corrected_glyphs(
            instructions, measured, word_owners, elements
        )
        if new_index is not None:
            passthrough_regions = [
                dataclasses.replace(
                    region,
                    start_idx=new_index[region.start_idx],
                    end_idx=new_index[region.end_idx],
                )
                for region in passthrough_regions
            ]
    # Of an image, only what shows of it says whose picture it is.
    regions = [
        *(region for region in _extract_content_regions(
            instructions, content_owner, initial_ctm=initial_ctm
        ) if region.kind == "text"),
        *(region for region in _extract_painted_regions(
            instructions, content_owner, initial_ctm=initial_ctm
        ) if region.kind == "image"),
    ]
    text_runs = _extract_text_show_runs(instructions, initial_ctm=initial_ctm)
    if measured is not None:
        _apply_measured_geometry(regions, text_runs, measured)

    mark_by_idx: dict[int, ContentTarget | int | Literal["artifact", "passthrough"]] = {}
    for run in text_runs:
        op = measured.get(run.instruction_idx) if measured is not None else None
        owner = (
            _owner_of_glyphs(op.glyphs, word_owners)
            if op is not None and op.glyphs
            else _owner_of(run.bbox, targets)
        )
        for idx in range(run.segment_start_idx, run.segment_end_idx):
            mark_by_idx[idx] = owner if owner is not None else _ARTIFACT_MARK
    for region in regions:
        if region.kind == "image":
            figure = _figure_of(region, elements, content_owner, page)
            for idx in range(region.start_idx, region.end_idx):
                mark_by_idx[idx] = figure if figure is not None else _ARTIFACT_MARK
    for region in passthrough_regions:
        for idx in range(region.start_idx, region.end_idx):
            mark_by_idx[idx] = _PASSTHROUGH_MARK

    # Keep each source replacement inside one new MCID, with its closing
    # EMC inside that same sequence. Otherwise a new fragment boundary can
    # close the source Span early or leave its replacement outside the tree.
    replacements: list[int] = []
    for index, instr in enumerate(instructions):
        op = str(instr.operator)
        if op == "BDC":
            replacements.append(index)
        elif op == "EMC" and replacements:
            start = replacements.pop()
            marks = Counter(
                mark_by_idx[j] for j in range(start + 1, index)
                if str(instructions[j].operator) in TEXT_SHOW_OPERATORS and j in mark_by_idx
            )
            if marks:
                mark = marks.most_common(1)[0][0]
                for j in range(start, index + 1):
                    mark_by_idx[j] = mark

    return PreparedContent(
        instructions, regions, text_runs, mark_by_idx, passthrough_regions, corrections
    )


def _remap_word_owners(owners: dict, before: list[dict], after: list[dict]) -> None:
    indices = {id(elem): index for index, elem in enumerate(after)}
    owners.update({
        key: dataclasses.replace(owner, elem_idx=indices[id(before[owner.elem_idx])])
        for key, owner in owners.items() if owner is not None
    })


def _page_reading_order(
    page: pikepdf.Page, page_index: int, elements: list[dict],
    page_ops: dict[tuple[str, ...], list[MeasuredTextOp]], frame: PageFrame,
    decorative_figures: set[int],
    *, word_owners: dict[tuple, ContentTarget | None] | None = None,
) -> dict:
    """Vote before building any structure or normalizing heading levels.

    Forms are placed at their page invocation, not after page content. The
    preparation pass is discarded per page to bound memory; the rewrite
    repeats the same ownership calculation with the chosen element order.
    """
    first: dict[int, tuple[int, ...]] = {}

    def visit(owner, path=(), prefix=(), initial_ctm=IDENTITY, ancestors=frozenset()):
        try:
            instructions = _strip_existing_markers(
                list(pikepdf.parse_content_stream(owner)), owner.get("/Resources")
            )
        except pikepdf.PdfError:
            return
        forms = _extract_form_invocations(owner, instructions)
        passthrough = [
            ContentRegion(
                kind="passthrough", start_idx=call.start_idx, end_idx=call.end_idx,
                instructions=call.instructions, xobject_name=call.xobject_name,
            ) for call in forms
        ]
        prepared = _prepare_content_stream(
            owner, page_index, elements, page=page, initial_ctm=initial_ctm,
            passthrough_regions=passthrough, measured_ops=page_ops.get(path),
            word_owners=word_owners,
        )
        if prepared is None:
            return
        for index, instruction in enumerate(prepared.instructions):
            if not _instruction_paints_content(instruction):
                continue
            mark = prepared.marks.get(index)
            if isinstance(mark, ContentTarget):
                element_index = mark.elem_idx
            elif isinstance(mark, int):
                element_index = mark
            else:
                continue
            key = id(elements[element_index])
            position = (*prefix, index, 0)
            first[key] = min(first.get(key, position), position)
        for call, region in zip(forms, prepared.passthrough, strict=True):
            if call.stream.objgen in ancestors:
                continue
            visit(
                call.stream, (*path, call.xobject_name.lstrip("/")),
                (*prefix, region.start_idx), _mat_multiply(call.initial_ctm, initial_ctm),
                ancestors | {call.stream.objgen},
            )

    visit(page)

    semantic = [
        elem for elem in elements
        if elem.get("type") != "artifact"
        and not (elem.get("type") == "figure" and elem.get("figure_index") in decorative_figures)
    ]
    boxes = [
        _upright(elem["bbox"], frame.rotation // 90) if isinstance(elem.get("bbox"), dict) else None
        for elem in semantic
    ]
    chosen, diagnostics = choose_order(
        boxes, {i: first[id(elem)] for i, elem in enumerate(semantic) if id(elem) in first},
    )
    # Artifacts keep their slots. All existing consumers receive the chosen
    # sequence through the same list and reading_order keys as before.
    ordered = iter(semantic[i] for i in chosen)
    semantic_ids = {id(elem) for elem in semantic}
    before = list(elements)
    elements[:] = [next(ordered) if id(elem) in semantic_ids else elem for elem in elements]
    if word_owners is not None:
        _remap_word_owners(word_owners, before, elements)
    for order, elem in enumerate(elements):
        elem["reading_order"] = order
    return {"page": page_index, **diagnostics}


@dataclass
class _DeferredFigureText:
    """Append recovered glyph MCIDs after the page's original allocations.

    Keeping the instructions until the page is complete avoids renumbering
    any existing page or Form-stream MCID when previously untagged text is
    recovered earlier in paint order.
    """

    fragments: list[
        tuple[dict, ContentTarget, pikepdf.ContentStreamInstruction, pikepdf.Object | None]
    ] = dataclasses.field(default_factory=list)
    streams: list[tuple[Any, list]] = dataclasses.field(default_factory=list)
    # What each fragment paints, by its opening instruction (see
    # StructTreeBuilder.note_content_box).
    boxes: dict[int, dict[str, float] | None] = dataclasses.field(default_factory=dict)

    def mark(
        self, elem: dict, target: ContentTarget, stream_owner: pikepdf.Object | None,
    ) -> pikepdf.ContentStreamInstruction:
        instruction = _make_bdc("P", -1)
        self.fragments.append((elem, target, instruction, stream_owner))
        return instruction

    def finish(
        self, pdf: pikepdf.Pdf, builder: StructTreeBuilder, page_index: int,
        page_ref: pikepdf.Object,
    ) -> None:
        replacements: dict[int, pikepdf.ContentStreamInstruction] = {}
        for elem, target, instruction, stream_owner in self.fragments:
            with builder.at_reading_order(elem.get("reading_order")):
                allocated = _allocate_fragment_mcid(
                    builder, elem, page_index, page_ref, {}, set(), stream_owner=stream_owner,
                )
                assert allocated is not None
                tag, mcid, actual_text = allocated
                builder.note_content_box(
                    stream_owner or page_ref, mcid, page_index, self.boxes.get(id(instruction)),
                )
                if target.annotation is not None:
                    builder.put_mcid_in_link(
                        stream_owner or page_ref, mcid, page_ref, target.annotation,
                    )
                    tag, actual_text = "Link", None
                replacements[id(instruction)] = _make_bdc(tag, mcid, actual_text=actual_text)
        for owner, instructions in self.streams:
            data = pikepdf.unparse_content_stream([
                replacements.get(id(instruction), instruction) for instruction in instructions
            ])
            if isinstance(owner, pikepdf.Page):
                owner["/Contents"] = pdf.make_stream(data)
            else:
                owner.write(data)


def _rewrite_content_stream(
    pdf: pikepdf.Pdf,
    content_owner,
    page_index: int,
    elements: list[dict],
    builder: StructTreeBuilder,
    page_ref: pikepdf.Object,
    alt_lookup: dict[int, str],
    decorative_figures: set[int] | None = None,
    *,
    initial_ctm: tuple[float, float, float, float, float, float] = IDENTITY,
    stream_owner: pikepdf.Object | None = None,
    passthrough_regions: list[ContentRegion] | None = None,
    measured_ops: list[MeasuredTextOp] | None = None,
    word_owners: dict[tuple, ContentTarget | None] | None = None,
    deferred_figure_text: _DeferredFigureText | None = None,
    pictures: FigurePictures | None = None,
) -> set[int]:
    """Mark a content stream's content for the elements it belongs to.

    Each text-showing unit (a TJ string, or a whole Tj) belongs to the text
    element or table cell holding at least half of it (see _owner_of), TJs
    being split where the owner changes; each image belongs to the figure it
    overlaps (see _figure_of), and each shape of a drawn figure to the figure
    that holds it (see _figure_pictures). Consecutive content with one owner is
    one marked-content sequence. Everything else that paints is an artifact, a
    path object wrapped whole; OCR form calls pass through unmarked, to be
    tagged inside the form. A described region of a scan or of another larger
    image becomes a figure of its own, painted again from that image (see
    _image_region_targets). Returns the indices of the elements tagged."""
    prepared = _prepare_content_stream(
        content_owner, page_index, elements, page=page_ref, initial_ctm=initial_ctm,
        passthrough_regions=passthrough_regions, measured_ops=measured_ops,
        word_owners=word_owners,
    )
    if prepared is None:
        return set()
    instructions, text_runs = prepared.instructions, prepared.text_runs
    mark_by_idx = prepared.marks
    decorative_figures = decorative_figures or set()

    overlays: dict[int, list[tuple[ContentRegion, int]]] = {}
    tagged: set[int] = set()
    pictures = pictures or FigurePictures(set(), {})
    if stream_owner is None:
        if _page_has_hidden_text(content_owner):
            _keep_scanned_text_figures(elements, text_runs, alt_lookup)
        overlay_targets, tagged = _image_region_targets(
            prepared, elements, alt_lookup, decorative_figures, pictures,
        )
        for image, elem_idx in overlay_targets:
            overlays.setdefault(image.start_idx, []).append((image, elem_idx))
    painted = _extract_painted_regions(instructions, content_owner, initial_ctm=initial_ctm)
    if pictures.drawn:
        _mark_drawings(prepared, elements, painted, pictures.drawn)
    # What each instruction paints, in page user space: the boxes of
    # Figure, Formula and Table content and of artifacts.
    box_at: dict[int, dict[str, float]] = {}
    for run in text_runs:
        if run.bbox:
            box_at[run.instruction_idx] = _union_box(box_at.get(run.instruction_idx), run.bbox)
    for region in painted:
        if region.bbox and region.kind in {"image", "drawing"}:
            for idx in range(region.start_idx, region.end_idx):
                box_at[idx] = _union_box(box_at.get(idx), region.bbox)

    def box_of(indices) -> dict[str, float] | None:
        box = None
        for idx in indices:
            if idx in box_at:
                box = _union_box(box, box_at[idx])
        return box

    new_instructions: list = []
    active: ContentTarget | int | Literal["artifact"] | None = None
    active_box: dict[str, float] | None = None
    on_close: Callable[[dict[str, float] | None], None] | None = None
    pending_path: list[tuple[int, Any]] = []
    has_deferred = False
    span_end: int | None = None

    def spans_cleanly(start: int, end: int) -> bool:
        """Whether one Span can hold instructions start to end: they stay in
        the same marked content, and nothing between them paints."""
        return all(mark_by_idx.get(idx) == mark_by_idx.get(start) for idx in range(start, end + 1)) and not any(
            overlays.get(idx) or (start < idx and _instruction_paints_content(instructions[idx]))
            for idx in range(start, end)
        )

    def close_active() -> None:
        nonlocal active, active_box, on_close
        if active is not None:
            if on_close is not None:
                on_close(active_box)
            new_instructions.append(_make_emc())
            active, active_box, on_close = None, None, None

    def open_artifact(elem: dict | None = None) -> None:
        """Open an artifact whose box is known when it closes."""
        nonlocal on_close
        position = len(new_instructions)
        new_instructions.append(_make_bmc_artifact(elem))

        def finish(box: dict[str, float] | None) -> None:
            new_instructions[position] = _make_bmc_artifact(elem, bbox=box)

        on_close = finish

    def open_mark(mark: ContentTarget | int | Literal["artifact"]) -> None:
        """Open the marked content for a mark, or an artifact if no
        structure element can hold it."""
        nonlocal active, has_deferred, on_close
        if mark == _ARTIFACT_MARK:
            open_artifact()
            active = mark
            return
        elem_idx = mark if isinstance(mark, int) else mark.elem_idx
        elem = elements[elem_idx]
        if elem.get("_figure_text") and isinstance(mark, ContentTarget) and deferred_figure_text:
            instruction = deferred_figure_text.mark(elem, mark, stream_owner)
            new_instructions.append(instruction)
            boxes = deferred_figure_text.boxes

            def keep_box(box: dict[str, float] | None) -> None:
                boxes[id(instruction)] = box

            on_close = keep_box
            has_deferred = True
            tagged.add(elem_idx)
            active = mark
            return
        with builder.at_reading_order(elem.get("reading_order")):
            if elem.get("type") == "artifact":
                open_artifact(elem)
                active = mark
                return
            allocated: tuple[str, int, str | None] | None = None
            if isinstance(mark, ContentTarget) and mark.cell is not None:
                cell = builder.add_table_cell_fragment(
                    page_index, page_ref, elem, mark.cell, stream_owner=stream_owner
                )
                allocated = (*cell, None) if cell is not None else None
            else:
                allocated = _allocate_fragment_mcid(
                    builder,
                    elem,
                    page_index,
                    page_ref,
                    alt_lookup,
                    decorative_figures,
                    stream_owner=stream_owner,
                )
            if allocated is None:
                open_artifact()
                active = _ARTIFACT_MARK
                return
            tag, mcid, actual_text = allocated
            if isinstance(mark, ContentTarget) and mark.list_label:
                body = builder.source_element_struct(elem)
                if body is not None:
                    builder.move_fragment_to_list_label(body, stream_owner or page_ref, mcid)
                    tag = "Lbl"
            if isinstance(mark, ContentTarget) and mark.annotation is not None:
                builder.put_mcid_in_link(stream_owner or page_ref, mcid, page_ref, mark.annotation)
                tag, actual_text = "Link", None
            new_instructions.append(_make_bdc(tag, mcid, actual_text=actual_text))
            owner = stream_owner or page_ref

            def note_box(box: dict[str, float] | None) -> None:
                builder.note_content_box(owner, mcid, page_index, box)

            on_close = note_box
            tagged.add(elem_idx)
            active = mark

    def flush_path(paints: bool) -> None:
        if paints:
            new_instructions.append(
                _make_bmc_artifact(bbox=box_of(index for index, _ in pending_path))
            )
            new_instructions.extend(instr for _, instr in pending_path)
            new_instructions.append(_make_emc())
        else:
            new_instructions.extend(instr for _, instr in pending_path)
        pending_path.clear()

    for idx, instr in enumerate(instructions):
        mark = mark_by_idx.get(idx)
        if mark != active:
            close_active()
            if mark is not None and mark != _PASSTHROUGH_MARK:
                open_mark(mark)
        if mark is not None:
            correction = prepared.corrections.get(idx)
            if (
                correction is not None and span_end is None and active == mark
                and active != _ARTIFACT_MARK and spans_cleanly(idx, correction[0])
            ):
                # Glyphs that read otherwise, in Span marked content with
                # their reading (BPG 5.5.3, Example A).
                new_instructions.append(_make_actual_text_span(correction[1]))
                span_end = correction[0]
            new_instructions.append(instr)
            if idx == span_end:
                new_instructions.append(_make_emc())
                span_end = None
            if active is not None and idx in box_at:
                active_box = _union_box(active_box, box_at[idx])
            for image, elem_idx in overlays.get(idx, ()):
                close_active()
                with builder.at_reading_order(elements[elem_idx].get("reading_order")):
                    overlay = _make_clipped_image_figure_instructions(
                        image,
                        elements[elem_idx],
                        builder,
                        page_index,
                        page_ref,
                        alt_lookup,
                        decorative_figures,
                        stream_owner=stream_owner,
                    )
                if overlay:
                    new_instructions.extend(overlay)
                    tagged.add(elem_idx)
            continue
        op = str(instr.operator)
        if op in PATH_CONSTRUCTION_OPERATORS or (pending_path and op in PATH_PAINTING_OPERATORS):
            pending_path.append((idx, instr))
            if op in PATH_PAINTING_OPERATORS:
                flush_path(paints=op != "n")
            continue
        if pending_path:
            flush_path(paints=False)
        if _instruction_paints_content(instr):
            new_instructions.extend([_make_bmc_artifact(bbox=box_at.get(idx)), instr, _make_emc()])
        else:
            new_instructions.append(instr)

    if pending_path:
        flush_path(paints=False)
    close_active()
    if has_deferred:
        assert deferred_figure_text is not None
        deferred_figure_text.streams.append((content_owner, new_instructions))
        return tagged

    try:
        new_stream = pikepdf.unparse_content_stream(new_instructions)
        if isinstance(content_owner, pikepdf.Page):
            content_owner["/Contents"] = pdf.make_stream(new_stream)
        else:
            content_owner.write(new_stream)
    except Exception as e:
        logger.error(f"Failed to write content stream for page {page_index}: {e}")
        return set()

    return tagged


def _make_actual_text_span(text: str) -> pikepdf.ContentStreamInstruction:
    return pikepdf.ContentStreamInstruction(
        [pikepdf.Name("/Span"), pikepdf.Dictionary({"/ActualText": pikepdf.String(text)})],
        pikepdf.Operator("BDC"),
    )


def _make_bmc_artifact(
    elem: dict | None = None,
    *,
    bbox: dict[str, float] | None = None,
) -> pikepdf.ContentStreamInstruction:
    """Open an artifact with a property list: its Type from its structure
    element, or Layout for content no element owns, and the box of what it
    shows when known (ISO 32000-1, Table 330). W3C's WCAG technique PDF4
    asks for property lists because artifacts with no bounding box are
    likely to be dropped when the page is reflowed."""
    properties = _artifact_properties_for_element(elem) or pikepdf.Dictionary()
    if "/Type" not in properties:
        properties["/Type"] = pikepdf.Name("/Layout")
    if (
        "/BBox" not in properties
        and bbox
        and all(math.isfinite(bbox[side]) for side in "lbrt")
        and bbox["r"] > bbox["l"]
        and bbox["t"] > bbox["b"]
    ):
        properties["/BBox"] = pikepdf.Array([round(bbox[side], 2) for side in "lbrt"])
    return pikepdf.ContentStreamInstruction(
        [pikepdf.Name("/Artifact"), properties],
        pikepdf.Operator("BDC"),
    )
