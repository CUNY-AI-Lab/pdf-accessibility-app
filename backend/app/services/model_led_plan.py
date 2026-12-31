"""The plan a model edits to tag a PDF, and what the file it makes says.

The plan is the structure step's element list. The first compile turns it into
the tagger's own draft (its reading order, and a paragraph for any text the
structure step missed); from then on the plan decides and the tagger follows.
Every compile is read back from the finished file: what each page says, what it
shows but never says, and how the PDF/UA check and the page pictures come out.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import io
import json
import logging
import math
import re
import tempfile
import unicodedata
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from collections.abc import Awaitable, Collection, Iterable, Iterator, Sequence
from dataclasses import dataclass, replace
from difflib import SequenceMatcher
from html import unescape
from itertools import accumulate, groupby, pairwise
from pathlib import Path
from typing import Any, cast

import pikepdf
import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c
from PIL import Image, ImageChops, ImageDraw, ImageFont
from rapidfuzz.distance import Levenshtein

from app.config import Settings
from app.pdfium_guard import PDFIUM_LOCK
from app.pipeline.alt_text import AltTextResult
from app.pipeline.author_structure import apply_author_structure
from app.pipeline.fidelity import (
    _canonical_named_destination,
    _iter_name_tree_entries,
    _output_figures,
)
from app.pipeline.page_frame import PageFrame
from app.pipeline.page_glyphs import is_in_passage
from app.pipeline.pdfium_text import (
    LINE_END_HYPHEN,
    PdfiumText,
    dropped_spaces,
    letter_point,
    raised_letters,
)
from app.pipeline.qr_codes import qr_destinations
from app.pipeline.tagger import SourceReading, TaggingResult, annotation_rect, tag_pdf
from app.pipeline.tagger_annotations import WHOLE_LINK_SHARE
from app.pipeline.tagger_bookmarks import _bookmark_plan_entries, follow_headings
from app.pipeline.tagger_content_geometry import _extract_painted_regions
from app.pipeline.tagger_fields import ANNOUNCED_AFTER, ANNOUNCES
from app.pipeline.tagger_geometry import LINK_TEXT_ELEMENT_TYPES, ContentTarget, place_by_position
from app.pipeline.tagger_layout_tables import MARKER
from app.pipeline.tagger_normalization import _normalize_heading_hierarchy, placed_headings
from app.pipeline.tagger_ownership import (
    _owner_of,
    _page_vertical_rules,
    _word_break,
    is_replaced,
    mostly_in,
)
from app.pipeline.tagger_semantics import _is_weak_figure_alt_text
from app.pipeline.tagger_structure import group_lists_in_order
from app.pipeline.tagger_table_structure import (
    GO_IN_LIST_ITEMS,
    heads_row,
    other_header,
    share_header_columns,
    table_continued_in,
    tables_in_line,
)
from app.pipeline.validator import ValidationResult, validate_pdf
from app.services.figure_state import FigureStatus
from app.services.form_fields import field_value, spoken_field
from app.services.model_led_review import (
    CHECKS,
    NO_MEANING,
    UNREADABLE_SYMBOL,
    Problem,
    page_digest,
    spoken_for_review,
    with_empties_counted,
    without_marks,
)
from app.services.page_letters import letters_at
from app.services.pdf_inspection import inspection_pdf
from app.services.plan_elements import PlanElements
from app.services.structure_text import screen_reader_page_markdown
from app.services.table_decisions import is_layout
from app.services.table_writing import (
    Cell,
    Found,
    Glyph,
    Table,
    cell_boxes,
    divided_by_lines,
    in_another_order,
    letters_apart,
    letters_of,
    parse_table,
    pieces_of,
    place_in_table,
    place_words,
    words_held,
)
from app.services.table_writing import squeezed as _squeezed
from app.services.thread_work import to_thread
from app.services.unspoken_text import (
    UnspokenLine,
    goes_on_from,
    in_rows,
    line_key,
    unspoken_lines,
    with_running_lines,
    words_by_page,
)

logger = logging.getLogger(__name__)

MAX_MAP_ITEMS = 400
# The row or column that means all of them.
EVERY = -1
# Pages shown together, small: the most in one picture, how they are laid out,
# and the box each is fitted in, in pixels.
# How large a picture of a page is, on its longer side. In a December 2026 test
# Inkling 2 Small copied every number of a dense page of tables from one this
# size, and got a third of the rows wrong or more at 1,210. A part of a page is
# drawn as large, so that zooming in shows more.
PICTURE_PIXELS = 2200
SHARPEST_DPI = 400
TOGETHER_PAGES, TOGETHER_COLUMNS = 8, 4
TOGETHER_WIDTH, TOGETHER_HEIGHT = 420, 600
MAX_PAGES_ACROSS = 40
# A heading in a page's reading: a line of its own, or one in a table cell.
_HEADING = re.compile(r"^(#{1,6}) (.+)$|(?<!\\)<h([1-6])>(.*?)</h\3>", re.MULTILINE)

CELL_HEADERS = (
    "column_header", "row_header", "is_header", "header_given", "author_header", "author_scope",
)

VALID_TYPES = frozenset(
    {
        "heading",
        "paragraph",
        "list_item",
        "caption",
        "artifact",
        "figure",
        "note",
        "code",
        "formula",
        "table",
        "toc_item",
        "toc_caption",
    }
)

HAVE_LIST_LEVELS = frozenset({"list_item", "toc_item"})
# What says which kind of thing an element is, and so what joining it to another changes.
WHAT_IT_IS = ("type", "level", "list_level", "begins_list")

ROLE_COLORS: dict[str, tuple[int, int, int]] = {
    "heading": (210, 40, 40),
    "paragraph": (30, 100, 210),
    "list_item": (30, 145, 90),
    "figure": (165, 50, 195),
    "table": (210, 120, 15),
    "artifact": (130, 130, 130),
    "caption": (0, 145, 165),
    "formula": (180, 30, 120),
    "note": (120, 90, 40),
}
FIELD_COLOR = (0, 110, 120)


def _boxes_of(elem: dict[str, Any]) -> list[dict[str, float]]:
    """Every box an element's content is in, in the order its text runs."""
    return [b for b in (elem.get("bbox"), *(elem.get("extra_bboxes") or [])) if isinstance(b, dict)]


def _letters(text: str) -> str:
    """What makes text the same on another page, whatever number or hyphens it has there."""
    return re.sub(r"[^\w#]", "", line_key(text))


def _word_key(word: str) -> str:
    """A word whatever its case and the punctuation around it."""
    return re.sub(r"[\W_]+", "", _squeezed(word))


def _same_place(boxes: list[dict[str, float]], others: list[dict[str, float]]) -> bool:
    return any(_share_of(a, b) > 0 for a in boxes for b in others)


def _scale_to_show(width: float, height: float) -> float:
    return min(SHARPEST_DPI / 72.0, PICTURE_PIXELS / max(width, height, 1.0))


def _picture_url(img: Image.Image) -> str:
    buf = io.BytesIO()
    img.save(buf, format="WEBP", quality=80)
    return f"data:image/webp;base64,{base64.b64encode(buf.getvalue()).decode('ascii')}"


def _open_to_show(pdf_path: Path) -> pdfium.PdfDocument:
    """The file, opened to draw its pages as a PDF reader shows them, with the
    boxes of its form fields and what is filled in or chosen in them."""
    doc = pdfium.PdfDocument(str(pdf_path))
    doc.init_forms()
    return doc


def _render_page_image_sync(
    pdf_path: Path,
    page_index: int,
    page_elements: Iterable[tuple[int, dict[str, Any]]] = (),
    fields: Iterable[tuple[int, dict[str, float]]] = (),
) -> str:
    """A page, with a numbered box around each of these elements and form fields."""
    with PDFIUM_LOCK:
        doc = _open_to_show(pdf_path)
        try:
            page = doc[page_index]
            pw, ph = page.get_size()
            img = page.render(scale=_scale_to_show(pw, ph)).to_pil().convert("RGB")
        finally:
            doc.close()

    draw = ImageDraw.Draw(img)
    iw, ih = img.size
    sx = iw / pw if pw else 1.0
    sy = ih / ph if ph else 1.0
    size = max(10, round(max(iw, ih) / 100))
    font = ImageFont.load_default(size=size)

    def number(bbox: dict[str, Any], label: str, color: tuple[int, int, int], *, inside: bool = False) -> None:
        x0 = max(0, min(iw - 1, int(float(bbox["l"]) * sx)))
        x1 = max(0, min(iw - 1, int(float(bbox["r"]) * sx)))
        y0 = max(0, min(ih - 1, int((ph - float(bbox["t"])) * sy)))
        y1 = max(0, min(ih - 1, int((ph - float(bbox["b"])) * sy)))
        x1, y1 = max(x1, min(iw - 1, x0 + 2)), max(y1, min(ih - 1, y0 + 2))
        draw.rectangle([x0, y0, x1, y1], outline=color, width=max(2, size // 6))
        # Beside the box: a label above it would cover the line above.
        tw, th = math.ceil(font.getlength(label)) + 4, round(size * 1.2)
        if inside and x1 - x0 >= tw:
            lx = x0
        else:
            lx = x0 - tw if x0 >= tw else min(iw - tw, x1 + 1)
        draw.rectangle([lx, y0, lx + tw, y0 + th], fill=color)
        draw.text((lx + 2, y0), label, fill=(255, 255, 255), font=font)

    for elem_id, elem in page_elements:
        color = ROLE_COLORS.get(str(elem.get("type", "paragraph")), (60, 60, 60))
        for bbox in _boxes_of(elem):
            number(bbox, str(elem_id), color)
    # A field is a blank to fill in, so its label is in it where there is room.
    for index, bbox in fields:
        number(bbox, f"F{index}", FIELD_COLOR, inside=True)

    return _picture_url(img)


def _same_pictures_sync(pdf_path: Path, figures: list[dict[str, Any]]) -> dict[int, int]:
    """The pictures that look the same in the same place on several pages, by
    id: each with the id of the first of them. Boxes drawn around one picture
    differ a little from page to page, so what is compared is all that either
    box holds."""
    overlapping = [
        elem
        for elem in figures
        if any(elem["page"] != e["page"] and _same_place(_boxes_of(elem), _boxes_of(e)) for e in figures)
    ]
    looks: dict[int, Any] = {}
    with PDFIUM_LOCK:
        doc = pdfium.PdfDocument(str(pdf_path))
        try:
            for number in {elem["page"] for elem in overlapping}:
                looks[number] = doc[number].render(grayscale=True).to_numpy().copy()
        finally:
            doc.close()

    def same(elem: dict[str, Any], other: dict[str, Any]) -> bool:
        page, there = looks[elem["page"]], looks[other["page"]]
        if elem["page"] == other["page"] or page.shape != there.shape or not _same_place(_boxes_of(elem), _boxes_of(other)):
            return False
        around = _around([(b["l"], b["b"], b["r"], b["t"]) for e in (elem, other) for b in _boxes_of(e)])
        rows = slice(max(0, math.floor(len(page) - around["t"])), math.ceil(len(page) - around["b"]))
        columns = slice(max(0, math.floor(around["l"])), math.ceil(around["r"]))
        return bool((page[rows, columns] == there[rows, columns]).all())

    first: dict[int, int] = {}
    kinds: list[dict[str, Any]] = []
    for elem in sorted(overlapping, key=lambda e: e["page"]):
        if (known := next((kind for kind in kinds if same(kind, elem)), None)) is None:
            kinds.append(elem)
        else:
            first[known["_id"]] = first[elem["_id"]] = known["_id"]
    return first


def _render_pages_together_sync(pdf_path: Path, pages: Sequence[int]) -> str:
    """Several pages small in one picture, each under its number, to see what
    looks alike from page to page."""
    small = []
    with PDFIUM_LOCK:
        doc = _open_to_show(pdf_path)
        try:
            for number in pages:
                page = doc[number]
                scale = min(TOGETHER_WIDTH / page.get_width(), TOGETHER_HEIGHT / page.get_height())
                small.append(page.render(scale=scale).to_pil().convert("RGB"))
        finally:
            doc.close()
    gap, title = 8, 28
    height = max(img.height for img in small) + title
    rows = math.ceil(len(small) / TOGETHER_COLUMNS)
    sheet = Image.new("RGB", (TOGETHER_COLUMNS * (TOGETHER_WIDTH + gap), rows * height), (110, 110, 110))
    draw, font = ImageDraw.Draw(sheet), ImageFont.load_default(size=20)
    for place, (number, img) in enumerate(zip(pages, small, strict=True)):
        x, y = place % TOGETHER_COLUMNS * (TOGETHER_WIDTH + gap), place // TOGETHER_COLUMNS * height
        sheet.paste(img, (x, y + title))
        draw.text((x + 6, y + 2), f"page {number + 1}", fill=(255, 255, 255), font=font)
    return _picture_url(sheet)


def _decode_figure_qr_urls_sync(pdf_path: Path, page_index: int, bbox: dict[str, Any]) -> list[str]:
    """Decode any QR code URLs inside a figure's bounding box."""
    try:
        with PDFIUM_LOCK:
            doc = pdfium.PdfDocument(str(pdf_path))
            try:
                page = doc[page_index]
                pw, ph = page.get_size()
                img = page.render(scale=200 / 72.0).to_pil().convert("RGB")
            finally:
                doc.close()
        iw, ih = img.size
        sx, sy = (iw / pw if pw else 1.0), (ih / ph if ph else 1.0)
        x0 = max(0, int((float(bbox.get("l", 0.0)) - 12) * sx))
        x1 = min(iw, int((float(bbox.get("r", pw)) + 12) * sx))
        y0 = max(0, int((ph - float(bbox.get("t", ph)) - 12) * sy))
        y1 = min(ih, int((ph - float(bbox.get("b", 0.0)) + 12) * sy))
        if x1 <= x0 + 8 or y1 <= y0 + 8:
            return []
        crop = img.crop((x0, y0, x1, y1))
        with tempfile.NamedTemporaryFile(suffix=".png", delete=True) as tmp:
            crop.save(tmp.name, format="PNG")
            return list(qr_destinations(Path(tmp.name)))
    except Exception:  # noqa: BLE001
        return []


def _render_part_sync(pdf_path: Path, page_index: int, box: dict[str, Any], padding: float = 24) -> str:
    """Part of a page, with some of what is around it, drawn as large as a page is."""
    with PDFIUM_LOCK:
        doc = _open_to_show(pdf_path)
        try:
            page = doc[page_index]
            width, height = page.get_size()
            left, bottom = (max(0.0, float(box[side]) - padding) for side in "lb")
            right, top = (
                min(size, float(box[side]) + padding) for side, size in (("r", width), ("t", height))
            )
            left, bottom = min(left, width - 12), min(bottom, height - 12)
            right, top = max(right, left + 12), max(top, bottom + 12)
            scale = _scale_to_show(right - left, top - bottom)
            img = page.render(scale=scale, crop=(left, bottom, width - right, height - top))
            return _picture_url(img.to_pil().convert("RGB"))
        finally:
            doc.close()


def _looks_different(before: pdfium.PdfDocument, after: pdfium.PdfDocument, page: int) -> bool:
    """Whether a page is drawn differently. Tagging splits runs of text, and a
    letter then rounded the other way, by far less than anyone could see, can
    fall across an edge of the pixel grid. That depends on the grid, so what
    is different at one size only is not a difference in the page. Nor is a
    color one step apart, the least a pixel can be, which rounding gives."""
    found: Image.Image | None = None
    for scale in (2.0, 2.7):
        drawn, now = (
            doc[page].render(scale=scale).to_pil().convert("RGB") for doc in (before, after)
        )
        if drawn.size != now.size:
            return True
        red, green, blue = ImageChops.difference(drawn, now).split()
        apart = ImageChops.lighter(ImageChops.lighter(red, green), blue).point(
            lambda v: 255 if v > 1 else 0
        )
        if apart.getbbox() is None:
            return False
        if found is not None:
            here = apart.resize(found.size, Image.Resampling.BOX).point(lambda v: v and 255)
            return ImageChops.multiply(found, here).getbbox() is not None
        found = apart
    return False


def _check_visual_fidelity_sync(input_pdf: Path, output_pdf: Path) -> dict[str, Any]:
    """Whether every page still looks the same."""
    with PDFIUM_LOCK:
        in_doc = pdfium.PdfDocument(str(input_pdf))
        out_doc = pdfium.PdfDocument(str(output_pdf))
        try:
            if len(in_doc) != len(out_doc):
                return {
                    "zero_diff": False,
                    "reason": f"page count changed {len(in_doc)} -> {len(out_doc)}",
                }
            diff_pages = [p for p in range(len(in_doc)) if _looks_different(in_doc, out_doc, p)]
            return {"zero_diff": not diff_pages, "diff_pages": diff_pages}
        finally:
            in_doc.close()
            out_doc.close()


@dataclass
class ReadBack:
    """What the compiled file says, read from the file itself, page by page.
    Pages that were not made this time are empty."""

    readings: list[str]
    silent: list[list[UnspokenLine]]
    annotations: list[dict[str, list[dict[str, Any]]]]
    bookmarks: list[dict[str, Any]]
    figures: list[dict[str, Any]]
    # What each of the plan's text elements on those pages says.
    held: dict[int, str]
    # Those with a bullet of their own, which is not among their words.
    bulleted: set[int]
    # What each cell of its tables says, by the table's number, its row and column.
    cells: dict[tuple[int, int, int], str]


def _read_back_sync(pdf_path: Path, only_pages: Collection[int] | None = None) -> ReadBack:
    held: dict[int, str] = {}
    links: dict[tuple[int, int], str] = {}
    owners: dict[tuple[int, int], int] = {}
    bulleted: set[int] = set()
    cells: dict[tuple[int, int, int], str] = {}
    readings, in_figures, marked = screen_reader_page_markdown(
        pdf_path, only_pages, held, links, owners, bulleted, cells
    )
    return ReadBack(
        held=held,
        bulleted=bulleted,
        cells=cells,
        readings=readings,
        silent=unspoken_lines(pdf_path, in_figures, marked, only_pages),
        annotations=_read_annotations_sync(pdf_path, links, owners),
        bookmarks=_read_bookmarks_sync(pdf_path),
        figures=[
            {
                "alt": next(iter(f["descriptions"]), ""),
                "page": f["page"] - 1 if isinstance(f.get("page"), int) else None,
            }
            for f in _output_figures(pdf_path)
        ],
    )


def _links_as_tagged(pdf: pikepdf.Pdf) -> tuple[set[tuple[int, int]], dict[tuple[int, int], tuple[int, int]]]:
    """Link annotations whose tag holds some of the page's words as well, and
    those that are only the rest of another, whose tag they share."""
    root = pdf.Root.get("/StructTreeRoot")
    if not isinstance(root, pikepdf.Dictionary) or "/ParentTree" not in root:
        return set(), {}
    tags = pikepdf.NumberTree(root.ParentTree)
    found, rest = set(), {}
    first: dict[tuple[int, int], tuple[int, int]] = {}
    for page in pdf.pages:
        for annot in page.get("/Annots") or []:
            if not isinstance(annot, pikepdf.Dictionary) or annot.get("/Subtype") != "/Link":
                continue
            # A hidden link has no tag, nor has one on a page not made this time.
            number = annot.get("/StructParent")
            tag = tags[int(number)] if number is not None and int(number) in tags else None
            kids = tag.get("/K") if isinstance(tag, pikepdf.Dictionary) else None
            if tag is not None and first.setdefault(tag.objgen, annot.objgen) != annot.objgen:
                rest[annot.objgen] = first[tag.objgen]
            if isinstance(kids, pikepdf.Array) and any(
                not isinstance(kid, pikepdf.Dictionary) or kid.get("/Type") != "/OBJR" for kid in kids
            ):
                found.add(annot.objgen)
    return found, rest


def _named_destinations(pdf: pikepdf.Pdf) -> dict[str, Any]:
    """The file's named destinations: the catalog's /Dests dictionary and the
    /Dests name tree (ISO 32000-1, 12.3.2.3)."""
    named: dict[str, Any] = {}
    dests = pdf.Root.get("/Dests")
    if isinstance(dests, pikepdf.Dictionary):
        for key in dests.keys():
            if name := _canonical_named_destination(key):
                named[name] = dests[key]
    names = pdf.Root.get("/Names")
    tree = names.get("/Dests") if isinstance(names, pikepdf.Dictionary) else None
    if isinstance(tree, pikepdf.Dictionary):
        named.update(_iter_name_tree_entries(tree))
    return named


def _destination_page(dest: Any, named: dict[str, Any], page_index: dict[Any, int]) -> int | None:
    """The page a destination goes to, looking a named one up."""
    if (name := _canonical_named_destination(dest)) is not None:
        dest = named.get(name)
    if isinstance(dest, pikepdf.Dictionary) and "/D" in dest:
        dest = dest["/D"]
    target = dest[0] if isinstance(dest, pikepdf.Array) and len(dest) else dest
    return page_index.get(getattr(target, "objgen", None))


def _read_annotations_sync(
    pdf_path: Path,
    said: dict[tuple[int, int], str] | None = None,
    owners: dict[tuple[int, int], int] | None = None,
) -> list[dict[str, list[dict[str, Any]]]]:
    """Each page's links and form fields as announced, numbered as the label
    tools number them. ``said`` is the words of the page's own each link
    speaks (see screen_reader_page_markdown), which its label may not be, and
    ``owners`` the element of the plan each is spoken in."""

    def inherited(node: Any, key: str) -> Any:
        for _ in range(8):
            if not isinstance(node, pikepdf.Dictionary):
                return None
            if key in node:
                return node[key]
            node = node.get("/Parent")
        return None

    pages = []
    with inspection_pdf(pdf_path) as pdf:
        page_index = {page.obj.objgen: idx for idx, page in enumerate(pdf.pages)}
        named = _named_destinations(pdf)
        speaking, rest = _links_as_tagged(pdf)
        for page in pdf.pages:
            links: list[dict[str, Any]] = []
            fields: list[dict[str, Any]] = []
            numbers: dict[tuple[int, int], int] = {}
            for annot in page.get("/Annots") or []:
                if not isinstance(annot, pikepdf.Dictionary):
                    continue
                subtype = str(annot.get("/Subtype") or "")
                box = annotation_rect(annot)
                if subtype == "/Link":
                    action = annot.get("/A")
                    target = str(action.get("/URI") or "") if isinstance(action, pikepdf.Dictionary) else ""
                    if not target:
                        dest = annot.get("/Dest") or (
                            action.get("/D") if isinstance(action, pikepdf.Dictionary) else None
                        )
                        number = _destination_page(dest, named, page_index)
                        target = f"page {number + 1} of this document" if number is not None else "a place in this document"
                    numbers[annot.objgen] = len(links)
                    links.append(
                        {
                            "index": len(links),
                            "rest_of": numbers.get(rest.get(annot.objgen, (0, 0))),
                            "label": str(annot.get("/Contents") or "").strip(),
                            "target": target[:300],
                            "own_words": annot.objgen in speaking,
                            "words": (said or {}).get(annot.objgen, ""),
                            "in_element": (owners or {}).get(annot.objgen),
                            "rect": box,
                            "hidden": bool(int(annot.get("/F", 0)) & 2),
                        }
                    )
                elif subtype == "/Widget":
                    spoken = spoken_field(annot)
                    fields.append(
                        {
                            "index": len(fields),
                            "field_type": spoken[1] if spoken else "hidden field, never spoken",
                            "hidden": spoken is None,
                            "field_name": str(inherited(annot, "/T") or ""),
                            "label": str(inherited(annot, "/TU") or "").strip(),
                            "value": field_value(annot),
                            "rect": box,
                        }
                    )
            pages.append({"links": links, "fields": fields})
    return pages


def _read_bookmarks_sync(pdf_path: Path) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    with inspection_pdf(pdf_path) as pdf:
        page_index = {page.obj.objgen: idx for idx, page in enumerate(pdf.pages)}
        named = _named_destinations(pdf)

        def walk(items: Any, level: int) -> None:
            for item in items:
                dest = item.destination
                if dest is None and item.action is not None:
                    dest = item.action.get("/D")
                page = _destination_page(dest, named, page_index)
                entries.append(
                    {
                        "title": str(item.title or "").strip(),
                        "page": page,
                        "level": min(6, level),
                        "broken_destination": page is None,
                    }
                )
                walk(item.children, level + 1)

        with pdf.open_outline() as outline:
            walk(outline.root, 1)
    return entries


def _area(box: dict[str, float]) -> float:
    return max(0.0, box["r"] - box["l"]) * max(0.0, box["t"] - box["b"])


def _share_of(inner: dict[str, float], outer: dict[str, float]) -> float:
    """How much of ``inner`` lies in ``outer``; a hairline counts by its length."""
    share = 1.0
    for low, high in (("l", "r"), ("b", "t")):
        extent = inner[high] - inner[low]
        inside = min(inner[high], outer[high]) - max(inner[low], outer[low])
        if extent > 0:
            share *= max(0.0, inside) / extent
        elif inside < 0:
            return 0.0
    return share


def _drawn_boxes_sync(
    pdf_path: Path, page_index: int, *, images: bool = True
) -> list[dict[str, float]]:
    """Where shapes, and images too unless told not to, are painted on a page,
    in PDF user space."""
    boxes: list[dict[str, float]] = []
    with PDFIUM_LOCK:
        doc = pdfium.PdfDocument(str(pdf_path))
        try:
            matrices: dict[int, pdfium.PdfMatrix] = {}
            for obj in cast(Any, doc[page_index].get_objects(max_depth=15)):
                parent = matrices[obj.level - 1] if obj.level else pdfium.PdfMatrix()
                if obj.type == pdfium_c.FPDF_PAGEOBJ_FORM:
                    matrices[obj.level] = obj.get_matrix().multiply(parent)
                    continue
                if obj.type == pdfium_c.FPDF_PAGEOBJ_TEXT or (
                    obj.type == pdfium_c.FPDF_PAGEOBJ_IMAGE and not images
                ):
                    continue
                left, bottom, right, top = parent.on_rect(*obj.get_bounds())
                boxes.append({"l": left, "b": bottom, "r": right, "t": top})
        finally:
            doc.close()
    return boxes


def _images_sync(pdf_path: Path, page_index: int) -> list[dict[str, float]]:
    """Where images are painted on a page, in PDF user space."""
    with_images = _drawn_boxes_sync(pdf_path, page_index)
    for shape in _drawn_boxes_sync(pdf_path, page_index, images=False):
        with_images.remove(shape)
    return with_images


def _opaque_images_sync(pdf_path: Path, page_index: int) -> list[dict[str, float]]:
    """Where a page paints images that hide what is under them, in PDF user
    space. Only these can be spoken in part (see
    tagger_content._image_region_targets)."""
    with pikepdf.open(pdf_path) as pdf:
        page = pdf.pages[page_index]
        regions = _extract_painted_regions(list(pikepdf.parse_content_stream(page)), page)
        return [region.bbox for region in regions if region.kind == "image" and region.bbox and region.opaque]


def _row_texts(table: dict[str, Any], at: int) -> dict[int, str]:
    """What each cell says of one of a table's rows, counted from its end if
    below 0, by its column."""
    rows: dict[int, list[dict[str, Any]]] = {}
    for cell in table.get("cells") or []:
        rows.setdefault(int(cell.get("row", 0)), []).append(cell)
    if not rows:
        return {}
    row = sorted(rows[sorted(rows)[at]], key=lambda cell: int(cell.get("col", 0)))
    return {int(cell.get("col", 0)): said_for(cell) for cell in row}


def _set_boxes(
    elem: dict[str, Any], boxes: list[dict[str, float]], letters: dict[str, list[dict[str, float]]] | None = None
) -> None:
    for key in ("extra_bboxes", *LETTERS):
        elem.pop(key, None)
    elem |= letters or {}
    if boxes:
        elem["bbox"] = boxes[0]
    if len(boxes) > 1:
        elem["extra_bboxes"] = boxes[1:]


def _read_with(
    pages: set[int], elements: list[dict[str, Any]], alts: list[dict[str, Any]]
) -> set[int]:
    """The pages beside these that are read differently when these change: one
    with a table, which may no longer run on from or to them, and either side
    of a break where the later page begins with a list, which goes on the list
    before it or parts from it."""
    tables, begins = set(), {}
    described = {alt["figure_index"] for alt in alts if not alt["decorative"]}
    for elem in elements:
        page = int(elem.get("page", 0))
        tables |= {page} if elem.get("type") == "table" else set()
        if elem.get("figure_index") in described if elem.get("type") == "figure" else elem.get("type") != "artifact":
            begins.setdefault(page, elem.get("type") == "list_item" or elem.get("list_level") is not None)
    return {
        near
        for page in pages
        for near in (page - 1, page + 1)
        if near in tables or begins.get(max(near, page))
    }


def _held_by(elem: dict[str, Any]) -> str:
    """The same as long as an element is of the same words."""
    return json.dumps([elem.get("text"), _boxes_of(elem)], sort_keys=True)


UNHEARD = (
    "everything drawn in its box belongs to other elements, or is part of a larger see-through picture, "
    "which is only heard whole. If those elements say all that it shows, mark a picture decorative, or "
    "make anything else an artifact. If a larger picture holds it, say it in that picture's description. "
    "If a picture's description should be heard in place of silent text there, set its "
    "text_in_description. If its box is wrong, make another one with add_drawn_element."
)


NEW_ITEM = (
    "The page prints a bullet, box, number or letter before element {id}, which is now read out in the middle of "
    "the text it was joined to. If that begins an item, set its continued_from_page_before to false. For the "
    "list to go on from the page before, set its begins_list to false."
)


# What is said of a cell's words that are drawn, or part of an image.
GIVE_ELEMENT = (
    "Give words that are drawn, or part of an image, an element with add_drawn_element and a box "
    "around just them, and write the table again with its id as well."
)
DRAWN = (
    "nothing drawn there is without an element, or the cell's words are not text in the file. "
    + GIVE_ELEMENT
)


DRAWN_BUT_UNHEARD = (
    "what is drawn in the box they were given belongs to other elements, or is part of a larger see-through "
    "picture, which is only heard whole. Write the cell without them. Then, if a larger picture holds them, say "
    "them in that picture's description, or if the box was wrong, make another with add_drawn_element and "
    "write the table again with its id as well."
)


FIELDS_CUT_OFF = (
    "has form fields between its words ({fields}), and actual_text is spoken as one piece, so they would be heard "
    "after all of it and not beside their labels. This was not applied. To change only the words that are "
    "wrong, use replace_words."
)
ITS_OWN_WORDS = (
    "These are already the words that are spoken there, so nothing was put in their place. If something is wrong "
    "there, it is not the words."
)


SAID_AS_ONE = (
    "Take that back first, by replacing those words with themselves, and replace only the words "
    "that are wrong."
)
UNSAID = (
    "replace_words could not change it there. Give the whole element its words with actual_text, or "
    "take this back by replacing the words with themselves."
)


# The points a cell's letters are drawn at and those of others in its boxes (see letters_apart).
LETTERS = ("letters", "other_letters")


def _mark_replaced(glyphs: list[Glyph], owners: Iterable[dict[str, Any]]) -> None:
    """Mark the letters that replace_words has silenced or given other words."""
    passages = [p for owner in owners for p in owner.get("passages") or [] if is_replaced(p)]
    for glyph in glyphs:
        held = [p for p in passages if is_in_passage(p, glyph.at) and any(_holds(box, glyph) for box in p["boxes"])]
        glyph.replaced, glyph.silent = bool(held), any(p.get("silent") for p in held)


TO_GO_DEEPER = "It can go deeper only under a heading heard before it, so if one belongs above it, that one is read first."
IN_THE_SAME_COLUMNS = (
    "A table goes on in the same columns: write one of them again with write_table, with an empty cell where a "
    "column has nothing. The rest of a table printed inside a cell is written the same way: a row in the columns "
    "of the table around it, with a <table continued> in its cell."
)


def _apart_from_it(elements: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "left_out": {
            "why": "These words are outside what you wrote, so they are elements of their own.",
            "elements": [{"id": e["_id"], "text": e["text"][:80]} for e in elements],
        }
    }


def _heard_otherwise(found: Found) -> dict[str, Any]:
    """What a tool says when what is heard is not what a model wrote."""
    heard: dict[str, Any] = _apart_from_it(found.apart) if found.apart else {}
    if spoken := [*found.kept, *found.unwritten]:
        heard["still_spoken"] = {
            "words": spoken[:60],
            "why": "They are printed there, so they stay, though you did not write them. If a listener should not "
            "hear them, or should hear others, use replace_words.",
        }
    if found.silent:
        heard["still_silent"] = {
            "words": found.silent[:60],
            "why": "You wrote them, but replace_words made them silent. If a listener should hear them, use "
            "replace_words with the same words as `spoken`.",
        }
    return heard


def _places(cells: list[dict[str, Any]]) -> str:
    """Where some cells of a table are."""
    named = [f"row {cell.get('row', 0)}, column {cell.get('col', 0)}" for cell in cells[:12]]
    return "; ".join(named) + ("; and more" if len(cells) > 12 else "")


def _clipped(said: str, most: int = 600) -> str:
    return said if len(said) <= most else f"{said[:most]}\u2026"


def _put_back(said: str, now: str, file_has: str) -> str:
    """Words as they are heard, with what the file has where it was replaced."""
    if not now or not file_has:
        return said
    return re.sub(rf"(?<!\w){re.escape(now)}(?!\w)", lambda _: file_has, said)


def _some(words: list[str]) -> str:
    listed = " ".join(words[:60])
    return f"{listed} (and {len(words) - 60} more)" if len(words) > 60 else listed


# Lines as _by_row gives them: "3:4-3:9".
_RUN_OF_LINES = re.compile(r"\s*(?P<page>\d+):(?P<first>\d+)\s*[-\u2013]\s*(?:(?P=page):)?(?P<last>\d+)\s*")


def _drawn_where(line: UnspokenLine) -> tuple[object, ...]:
    """The same for the same line whenever the file is made again."""
    return line.page, line.text, round(line.bbox["l"]), round(line.bbox["b"])


def _by_row(lines: dict[str, UnspokenLine]) -> dict[str, str]:
    """Lines by their ids. A table has a line for each cell, and a page can have
    thousands of them, so those printed along one row are given together."""
    rows: list[list[str]] = []
    for key, line in lines.items():
        if rows and goes_on_from(line, lines[rows[-1][-1]]):
            rows[-1].append(key)
        else:
            rows.append([key])
    return {
        row[0] if len(row) == 1 else f"{row[0]}-{row[-1]}": " | ".join(lines[key].text for key in row)
        for row in rows
    }


def _quoted_by_row(lines: list[UnspokenLine]) -> str:
    """The words of lines, those printed along one row together."""
    quoted = [f'"{lines[0].text}']
    for before, line in pairwise(lines):
        quoted.append(f" | {line.text}" if goes_on_from(line, before) else f'", "{line.text}')
    return "".join(quoted) + '"'


def _text_of(lines: dict[str, UnspokenLine]) -> str:
    return " ".join(line.text for line in lines.values())


def _these_lines(holder: int | None, lines: dict[str, UnspokenLine]) -> str:
    first, last = next(iter(lines)), next(reversed(lines))
    named = f"line {first}" if first == last else f"lines {first}-{last}"
    return named if holder is None else f"{named} in element {holder}, which is silent"


def _what_to_do(holder: int | None) -> str:
    """How to account for lines that are never spoken, in no element or in a silent one."""
    each = "Speak what a listener needs with add_element, and say why not of the rest with keep_silent."
    return each if holder is None else (
        f"Speak element {holder}, or say why not with its `silent_because`. Or line by line: "
        f"{each[0].lower()}{each[1:]}"
    )


def _cell_is_at(cell: dict[str, Any], row: int | None, col: int | None) -> bool:
    top, left = int(cell.get("row", 0)), int(cell.get("col", 0))
    return (row is None or top <= row < top + int(cell.get("row_span") or 1)) and (
        col is None or left <= col < left + int(cell.get("col_span") or 1)
    )


def _fill_grid(table: dict[str, Any]) -> None:
    """Give a table a cell, with nothing in it, for each place in its rows and
    columns that has none. The layout step leaves blank ones out."""
    cells = table.get("cells") or []
    held = {
        (row, col)
        for cell in cells
        for row in range(int(cell.get("row", 0)), int(cell.get("row", 0)) + int(cell.get("row_span") or 1))
        for col in range(int(cell.get("col", 0)), int(cell.get("col", 0)) + int(cell.get("col_span") or 1))
    }
    blank = [
        {"row": row, "col": col, "row_span": 1, "col_span": 1, "text": ""}
        for row in range(int(table.get("num_rows") or 0))
        for col in range(int(table.get("num_cols") or 0))
        if (row, col) not in held
    ]
    if cells and blank:
        table["cells"] = sorted(
            [*cells, *blank], key=lambda c: (int(c.get("row", 0)), int(c.get("col", 0)))
        )


def _words_of(elem: dict[str, Any] | None) -> str:
    return str((elem or {}).get("text") or "")


def said_for(elem: dict[str, Any]) -> str:
    """What is spoken for an element, or for a heading in a cell: the words it
    was given, or else its own."""
    return " ".join((str(elem.get("actual_text") or "").strip() or _words_of(elem)).split())


# The marks in what is spoken that say which language the words in them are in.
_LANGUAGE_MARK = re.compile(r'<(/?)(lang|table|tr|td|th)\b([^>]*)>')


def words_by_language(reading: str) -> Counter[str]:
    """How many of a page's spoken words are marked as being in each language,
    and, under "", in none."""
    counted: Counter[str] = Counter()
    inside = [""]
    at = 0
    for mark in [*_LANGUAGE_MARK.finditer(reading), None]:
        words = without_marks(reading[at : mark.start() if mark else None]).split()
        counted[inside[-1]] += sum(any(map(str.isalnum, word)) for word in words)
        if mark is None:
            break
        at = mark.end()
        closes, tag, rest = mark.groups()
        if closes:
            del inside[max(1, len(inside) - 1) :]
        else:
            named = rest.split()[:1] if tag == "lang" else re.findall(r'\blang="([^"]*)"', rest)
            inside.append(named[0] if named else inside[-1])
    return +counted


def _begins_with_a_mark(words: str) -> bool:
    """Whether a text begins as an item of a list does: with a number, a letter,
    a bullet or another symbol, such as a box to tick."""
    return bool(MARKER.match(words)) or unicodedata.category(words.lstrip()[:1] or "x") == "So"


def _head_cell(cell: dict[str, Any], level: int, page: int) -> str | None:
    """Make all of a cell's words a heading, or no heading, or say why not."""
    where = f"The cell at row {cell.get('row')}, column {cell.get('col')}"
    pieces = cell.get("items") or []
    several = len(pieces) > 1 or any(piece.get("type") != "heading" for piece in pieces)
    if several and not level:
        cell["items"] = [
            {"path": [*piece["path"][:-1], ["P", piece["path"][-1][1]]], "boxes": piece["boxes"]}
            if piece.get("type") == "heading"
            else piece
            for piece in pieces
        ]
        return None
    if several:
        return f"{where} holds several pieces. Say which of them is a heading with `html`."
    cell.pop("items", None)
    if not level:
        return None
    if not (boxes := _boxes_of(cell)) or not (text := str(cell.get("text") or "").strip()):
        return f"{where} holds no words."
    cell["items"] = [
        {"path": [[f"H{level}", 0]], "boxes": boxes, "type": "heading", "level": level, "text": text, "page": page}
    ]
    return None


def _span_cell(
    table: dict[str, Any], row: int, col: int, rows: int | None, cols: int | None
) -> str | None:
    """Make one cell of every cell in a block, or say why that can't be done.
    A smaller block than before takes a joined cell apart again."""
    cells = list(table["cells"])
    if now := next((c for c in cells if (c.get("row", 0), c.get("col", 0)) == (row, col)), None):
        rows = rows or int(now.get("row_span") or 1)
        cols = cols or int(now.get("col_span") or 1)
        cells.remove(now)
        cells += now.get("joined") or [{**now, "row_span": 1, "col_span": 1}]
    rows, cols = rows or 1, cols or 1
    if row + rows > int(table.get("num_rows") or 0) or col + cols > int(table.get("num_cols") or 0):
        return f"A cell at row {row}, column {col} can't span that far: the table ends first."
    inside, outside = [], []
    for cell in cells:
        top, left = int(cell.get("row", 0)), int(cell.get("col", 0))
        bottom = top + int(cell.get("row_span") or 1)
        right = left + int(cell.get("col_span") or 1)
        if top >= row and left >= col and bottom <= row + rows and right <= col + cols:
            inside.append(cell)
        elif top < row + rows and bottom > row and left < col + cols and right > col:
            return f"The cell at row {top}, column {left} is only partly inside that block."
        else:
            outside.append(cell)
    inside.sort(key=lambda c: (int(c.get("row", 0)), int(c.get("col", 0))))
    with_text = [c for c in inside if str(c.get("text") or "").strip()]
    whole = dict((with_text or inside or [{}])[0])
    if len(inside) > 1:
        whole["joined"] = inside
    whole.update(
        row=row,
        col=col,
        row_span=rows,
        col_span=cols,
        text=" ".join(str(c["text"]).strip() for c in with_text),
    )
    if boxes := [box for c in with_text or inside for box in _boxes_of(c)]:
        whole["bbox"] = _around([(b["l"], b["b"], b["r"], b["t"]) for b in boxes])
    if beyond := [box for c in with_text or inside for box in c.get("beyond") or []]:
        whole["beyond"] = beyond
    table["cells"] = sorted(
        [*outside, whole], key=lambda c: (int(c.get("row", 0)), int(c.get("col", 0)))
    )
    return None


def _can_be_one_text(first: dict[str, Any], rest: dict[str, Any]) -> bool:
    """Whether the parts of a text on two pages can be one element, by their
    types. The rest of a list item looks like a paragraph to whoever sees only
    its page, so between those two the first part says which it is."""
    kinds = {first.get("type"), rest.get("type")}
    return len(kinds) == 1 or kinds == {"paragraph", "list_item"}


def _are_one_text(first: dict[str, Any], rest: dict[str, Any]) -> bool:
    """Whether two parts that could be one text are: nobody said that the
    first ends on its page, or that the other begins on its own."""
    return not first.get("ends_here") and not rest.get("starts_here") and _can_be_one_text(first, rest)


def _join_continued(elements: list[dict[str, Any]]) -> None:
    """Say which parts of text that runs over pages are still one element, of
    the type its first part has: a part that was split off, or made something
    else, such as a heading, begins a new one."""
    groups: dict[Any, list[list[dict[str, Any]]]] = {}
    for elem in sorted(elements, key=lambda e: int(e.get("page", 0))):
        ref = elem.get("continued_ref")
        for cell in elem.get("cells") or []:
            cell.pop("joined", None)
        if not ref or elem.get("type") == "artifact":
            continue
        runs = groups.setdefault(ref, [])
        if not runs or not _are_one_text(runs[-1][-1], elem) or not _can_be_one_text(runs[-1][0], elem):
            runs.append([])
        runs[-1].append(elem)
    for elem in elements:
        for key in ("starts_here", "ends_here", "before_joining"):
            elem.pop(key, None)
    for ref, runs in groups.items():
        for number, run in enumerate(runs):
            for place, elem in enumerate(run):
                elem["continued_ref"] = f"{ref}/{number}"
                elem["continuation"] = place > 0
                for key in ("type", "level", "list_level") if place else ():
                    elem.pop(key, None)
                    if key in run[0]:
                        elem[key] = run[0][key]
                if len(run) == 1:
                    del elem["continued_ref"]


def _around(boxes: list[tuple[float, float, float, float]]) -> dict[str, float]:
    return {
        "l": round(min(box[0] for box in boxes), 2),
        "b": round(min(box[1] for box in boxes), 2),
        "r": round(max(box[2] for box in boxes), 2),
        "t": round(max(box[3] for box in boxes), 2),
    }


# (box number, character, its own box)
Shown = tuple[int, str, tuple[float, float, float, float]]
def _left_out(own: str, spoken: str) -> list[str]:
    """Words of the file's own text that its replacement no longer says, or
    says fewer times."""
    said, had = (_squeezed(unicodedata.normalize("NFKC", text)) for text in (spoken, own))
    words = re.findall(r"[^\W\d_]{4,}", unicodedata.normalize("NFKC", own))
    return [
        word
        for word in {_squeezed(word): word for word in reversed(words)}.values()
        if said.count(_squeezed(word)) < had.count(_squeezed(word))
    ]


def _dropped(own: str, spoken: str) -> list[str]:
    """Each run of an element's words that are not said elsewhere now, and that
    less than half as many letters are given in the place of."""
    had, says = own.split(), spoken.split()
    lost = Counter(had) - Counter(says)
    runs: list[list[str]] = []
    for same, i, j, k, m in SequenceMatcher(None, had, says, autojunk=False).get_opcodes():
        if same not in {"delete", "replace"}:
            continue
        # Words can be run together or broken up, so their letters say which stands for which.
        given = [
            range(op.src_start, op.src_end)
            for op in Levenshtein.opcodes("".join(had[i:j]), "".join(says[k:m]))
            if op.tag in {"equal", "replace"}
        ]
        runs.append([])
        start = 0
        for word in had[i:j]:
            letters = [start + at for at, char in enumerate(word) if char.isalnum()]
            start += len(word)
            kept = sum(any(at in own for own in given) for at in letters)
            if word in lost and re.search(r"[^\W\d_]{4,}", word) and 2 * kept < len(letters):
                runs[-1].append(word)
            else:
                runs.append([])
    return [" ".join(run) for run in runs if run]


def _characters_in_sync(
    input_pdf: Path, page_index: int, boxes: list[dict[str, float]]
) -> list[Shown]:
    """The characters drawn inside boxes in user space, in the order the text
    runs, without spaces."""
    characters = [(_squeezed(char), box) for char, box in _characters(input_pdf, page_index)]
    return [
        (number, char[0], (left, bottom, right, top))
        for number, box in enumerate(boxes)
        for char, (left, bottom, right, top) in characters
        if char
        and box["l"] - 3 <= 0.5 * (left + right) <= box["r"] + 3
        and box["b"] - 3 <= 0.5 * (bottom + top) <= box["t"] + 3
    ]


def _characters(input_pdf: Path, page_index: int) -> list[tuple[str, CharBox]]:
    """Every character of a page and its box in user space, in the order the
    text runs."""
    return [(_shown(char), box) for char, box, _ in _drawn_characters(input_pdf, page_index)]


def _shown(text: str) -> str:
    return text.replace(LINE_END_HYPHEN, "-")


def _character(page: Any, index: int) -> str:
    """A character of a page's text. PDFium counts one beyond U+FFFF, as most
    letters of mathematics are, as two, and the second is nothing by itself."""
    code = pdfium_c.FPDFText_GetUnicode(page.raw, index)
    if 0xDC00 <= code < 0xE000:
        return ""
    return page.get_text_range(index, 2 if 0xD800 <= code < 0xDC00 else 1)


def _drawn_characters(
    input_pdf: Path, page_index: int
) -> list[tuple[str, CharBox, dict[str, float]]]:
    """These, and the point each is drawn at, as a box of no size. A hyphen
    that ends a line is LINE_END_HYPHEN."""
    with PDFIUM_LOCK:
        doc = pdfium.PdfDocument(str(input_pdf))
        try:
            page = doc[page_index].get_textpage()
            spaced = dropped_spaces(page)
            drawn = [
                shown
                for i in range(page.count_chars())
                for box in [page.get_charbox(i, loose=True)]
                for at in [_as_box(letter_point(page, i) * 2)]
                for shown in ([(" ", (box[0], box[1], box[0], box[3]), at)] if i in spaced else [])
                + [(_character(page, i), box, at)]
            ]
        finally:
            doc.close()
    return [(LINE_END_HYPHEN if char in {"\x02", "\ufffe"} else char, box, at) for char, box, at in drawn]


def _recognized_sync(input_pdf: Path, page_index: int) -> list[tuple[CharBox, bool]]:
    """The letters of a page, and whether each was read from a picture. Text
    recognition puts what it reads behind the picture as text that is not
    drawn (render mode 3, ISO 32000-1, 9.3.6). None at all where no letter was."""
    with PDFIUM_LOCK:
        doc = pdfium.PdfDocument(str(input_pdf))
        try:
            page = doc[page_index].get_textpage()
            letters = [
                (page.get_charbox(i, loose=True), pdfium_c.FPDFTextObj_GetTextRenderMode(drawn) == 3)
                for i in range(page.count_chars())
                if not pdfium_c.FPDFText_IsGenerated(page.raw, i)
                and _squeezed(chr(pdfium_c.FPDFText_GetUnicode(page.raw, i)))
                and (drawn := pdfium_c.FPDFText_GetTextObject(page.raw, i))
            ]
        finally:
            doc.close()
    return letters if any(read for _, read in letters) else []


def _changed_words(own: str, spoken: str) -> list[str]:
    """Each stretch of words that differs, as it was and as it is now."""
    had, says = own.split(), spoken.split()
    return [
        f'"{" ".join(had[i:j])}" is now "{" ".join(says[k:m])}"'
        for same, i, j, k, m in SequenceMatcher(None, had, says, autojunk=False).get_opcodes()
        if same != "equal"
    ]


def _glyphs_sync(input_pdf: Path, page_index: int, frame: PageFrame) -> list[Glyph]:
    """Every character drawn on a page, in the order the text runs, with its
    box in the plan's frame."""
    drawn = _drawn_characters(input_pdf, page_index)
    recognized = {char for char, read in _recognized_sync(input_pdf, page_index) if read}
    glyphs: list[Glyph] = []
    spaced = True
    for text, char, at in drawn:
        if not _squeezed(text):
            spaced = True
            continue
        box = frame.to_docling(_as_box(char))
        point = frame.to_docling(at)
        glyphs.append(Glyph(_shown(text), box, spaced, recognized=char in recognized, at=(point["l"], point["b"])))
        spaced = False
    return glyphs


def _upright_lines_sync(input_pdf: Path, page_index: int, frame: PageFrame) -> list[dict[str, float]]:
    """The upright straight lines a page draws, edges of boxes among them."""
    with pikepdf.open(input_pdf) as pdf:
        lines = [frame.to_docling(line) for line in _page_vertical_rules(pdf.pages[page_index])]
    return [line for line in lines if line["r"] - line["l"] <= line["t"] - line["b"]]


def _holds(box: dict[str, float], glyph: Glyph, room: float = 0.0) -> bool:
    return (
        box["l"] - room <= glyph.x <= box["r"] + room
        and box["b"] - room <= glyph.y <= box["t"] + room
    )


def _is_in_cell(cell: dict[str, Any], glyph: Glyph) -> bool:
    return is_in_passage(cell, glyph.at) and any(_holds(box, glyph) for box in _boxes_of(cell))


class _ByHeight:
    """A page's letters, sorted by how high they are, so that those in a cell
    are found without a look at each: a page of numbers has thousands of
    letters and hundreds of cells."""

    def __init__(self, glyphs: list[Glyph]):
        self.glyphs = glyphs
        self._sorted = sorted(range(len(glyphs)), key=lambda i: glyphs[i].y)
        self._heights = [glyphs[i].y for i in self._sorted]

    def in_cell(self, cell: dict[str, Any]) -> list[Glyph]:
        """The letters that are the cell's (see _is_in_cell), in the order the text runs."""
        level = {
            i
            for box in _boxes_of(cell)
            for i in self._sorted[bisect_left(self._heights, box["b"]) : bisect_right(self._heights, box["t"])]
        }
        return [glyph for glyph in map(self.glyphs.__getitem__, sorted(level)) if _is_in_cell(cell, glyph)]


def _replaced_words(owner: dict[str, Any]) -> list[dict[str, str]]:
    """The stretches of an element's or cell's text spoken as other words, or
    not at all, unless words given for all of it say them now."""
    if str(owner.get("actual_text") or "").strip():
        return []
    return [
        {"words": spoken_for_review(p["words"]), "spoken": p["spoken"]}
        for p in owner.get("passages") or []
        if is_replaced(p)
    ]


def _place_in_table(owner: dict[str, Any]) -> tuple[int, int] | None:
    """A cell's row and column; None for an element."""
    return (owner["row"], owner["col"]) if "row" in owner else None


def _given_in(owner: dict[str, Any]) -> list[dict[str, str]]:
    """What an element or cell was given to say, and for which words. ``fix``
    is what to do when it is not heard."""
    words = str(owner.get("text") or "")
    given = [replaced | {"fix": UNSAID} for replaced in _replaced_words(owner)]
    if "row" in owner and (spoken := str(owner.get("actual_text") or "").strip()):
        given.append({"words": words, "spoken": spoken, "fix": DRAWN_BUT_UNHEARD if owner.get("drawn") else DRAWN})
    elif drawn := owner.get("drawn"):
        given += [{"words": piece["text"], "spoken": piece["text"], "fix": DRAWN_BUT_UNHEARD} for piece in drawn]
    return given


def _in_boxes(bbox: dict[str, float] | None, boxes: list[dict[str, float]]) -> bool:
    return isinstance(bbox, dict) and any(_share_of(bbox, box) >= 0.5 for box in boxes)


def _marked_words(owner: dict[str, Any]) -> list[str]:
    return [f'{p["lang"]}: {p["words"]}' for p in owner.get("passages") or [] if p.get("lang")]


def _marks_cut_off(owner: dict[str, Any]) -> str | None:
    """Why all of an element's or cell's words can't be given, when some are
    marked as another language."""
    marked = [f'"{p["words"][:60]}" ({p["lang"]})' for p in owner.get("passages") or [] if p.get("lang")]
    return marked and (
        f"has words marked as another language, {', '.join(marked)}, and actual_text is spoken as one "
        "piece, in one language, so this was not applied. To change only the words that are wrong, "
        "use replace_words."
    ) or None


def _fields_among(heard: str) -> list[str]:
    """The form fields that an element or a cell is heard to have words after."""
    return [
        f"field {field[1]}"
        for field in re.finditer(r"\[Field (\d+): [^\]]*\]", heard)
        if without_marks(heard[field.end() :]).strip()
    ]


def _said_as_one(owner: dict[str, Any], place: dict[str, Any]) -> str | None:
    """How words are spoken that are only some of those another text is spoken for."""
    return next(
        (
            f'part of "{p["words"][:80]}", which is spoken as one piece, "{str(p["spoken"])[:80]}"'
            for p in owner.get("passages") or []
            if is_replaced(p) and mostly_in(place, p) and not mostly_in(p, place)
        ),
        None,
    )


def _meet(one: dict[str, float], other: dict[str, float]) -> bool:
    """Whether two boxes hold some of the same letters: the middle of one is
    in the other both ways, as the box of a line reaches a little into the
    lines beside it."""
    return all(
        one[low] <= (other[low] + other[high]) / 2 <= one[high]
        or other[low] <= (one[low] + one[high]) / 2 <= other[high]
        for low, high in (("l", "r"), ("b", "t"))
    )


def _same_cell(cells: list[dict[str, Any]], words: str, boxes: list[dict[str, float]]) -> dict[str, Any]:
    """The cell that had these very words, where they are: others can have the
    same ones, and empty cells all do."""
    return next(
        (
            cell
            for cell in cells
            if _squeezed(str(cell.get("text") or "")) == _squeezed(words)
            and any(_meet(was, box) for was in _boxes_of(cell) for box in boxes)
        ),
        {},
    )


def _parts_in(lines: list[dict[str, float]], boxes: list[dict[str, float]]) -> list[dict[str, float]]:
    """The stretch of each of these lines that is in each of these boxes. A
    line's box reaches a little into the lines beside it, so it is in a box
    when the middle of one is in the other."""
    return [
        line | {"l": left, "r": right}
        for line in lines
        for box in boxes
        if line["b"] <= (box["b"] + box["t"]) / 2 <= line["t"] or box["b"] <= (line["b"] + line["t"]) / 2 <= box["t"]
        for left, right in [(max(line["l"], box["l"]), min(line["r"], box["r"]))]
        if left < right
    ]


def _divided(passage: dict[str, Any], parts: list[tuple[str, list[dict[str, float]]]]) -> dict[int, dict[str, Any]]:
    """The replaced words of a passage that ends up in several parts, each with
    its text and its boxes, as one passage for each: its own words, and those
    of the spoken ones that stand for them. None when the parts do not divide
    them between words, one after another."""
    words = str(passage["words"])
    printed = list(re.finditer(r"\S+", words))
    runs = []
    for number, (text, boxes) in enumerate(parts):
        inside = _parts_in(passage["boxes"], boxes)
        same = SequenceMatcher(None, text.split(), words.split(), autojunk=False).find_longest_match()
        if inside and same.size:
            runs.append((printed[same.b].start(), printed[same.b + same.size - 1].end(), number, inside))
    runs.sort(key=lambda run: run[0])
    ends = [0, *(end for _, end, *_ in runs)]
    if len(runs) < 2 or any(words[min(end, start) : max(end, start)].strip() for end, (start, *_) in zip(ends, runs)) or (
        words[ends[-1] :].strip()
    ):
        return {}
    spoken = str(passage.get("spoken") or "")
    starts = [words[start:end].strip() for start, end, *_ in runs[1:]]
    cuts = _cut_at(words, spoken, starts) if spoken else ([start for start, *_ in runs], [0] * len(runs))
    if isinstance(cuts, str) or any(re.match(r"\S\S", words[max(cut - 1, 0) :]) for cut in cuts[0][1:]):
        return {}
    made = {}
    for (_, _, number, boxes), own, said in zip(
        runs, pairwise([*cuts[0], len(words)]), pairwise([*cuts[1], len(spoken)]), strict=True
    ):
        says = spoken[slice(*said)].strip()
        made[number] = passage | {"words": words[slice(*own)].strip(), "spoken": says, "silent": not says, "boxes": boxes}
        if "letters" in passage:
            made[number]["letters"] = [
                at
                for at in passage["letters"]
                if any(b["l"] - 0.5 <= at["l"] <= b["r"] and b["b"] <= at["b"] <= b["t"] for b in boxes)
            ]
            if not made[number]["letters"]:
                return {}
    return made


def _runs_over(words: str, before: str, after: str) -> bool:
    """Whether these words end one text and go on in the next."""
    return any(
        before.endswith(words[:at].strip()) and after.startswith(words[at:].strip())
        for _, at in _words_at(words)[1:]
    )


def _share_passages(passages: list[dict[str, Any]], parts: list[dict[str, Any]]) -> None:
    """Replaced words, and words marked with a language, go with the letters
    they are printed as when what held them is made into other elements or
    cells. Replaced words that are not divided between words are spoken as one
    piece, in the part that has most of them; a language is marked in every
    part that has some of its words."""
    shared: list[list[dict[str, Any]]] = [[] for _ in parts]
    for passage in passages:
        held = [sum(map(_area, _parts_in(passage["boxes"], _boxes_of(part)))) for part in parts]
        if not any(held):
            continue
        if is_replaced(passage):
            divided = _divided(passage, [(str(part.get("text") or ""), _boxes_of(part)) for part in parts])
            for number, own in (divided or {held.index(max(held)): passage}).items():
                if own["words"] != own["spoken"]:
                    shared[number].append(own)
            continue
        for part, own, size in zip(parts, shared, held, strict=True):
            text, words = str(part.get("text") or ""), str(passage["words"])
            same = SequenceMatcher(None, text, words, autojunk=False).find_longest_match()
            if size and (stretch := text[same.a : same.a + same.size].strip()):
                own.append(passage | {"words": stretch})
    for part, own in zip(parts, shared, strict=True):
        part.pop("passages", None)
        if own:
            part["passages"] = own


def _share_in_pieces(cell: dict[str, Any]) -> None:
    """Have each paragraph, list item or heading in a cell say its own part of
    the words replaced in it, as one that spans two would be said in both."""
    if not (pieces := [(str(piece.get("text") or ""), piece["boxes"]) for piece in cell.get("items") or []]):
        return
    if passages := cell.get("passages"):
        cell["passages"] = [
            own
            for passage in passages
            for own in ((is_replaced(passage) and list(_divided(passage, pieces).values())) or [passage])
            if own.get("words") != own.get("spoken")
        ]


def _join_spoken(merged: dict[str, Any], targets: list[dict[str, Any]]) -> None:
    """Keep what each element is spoken as, and in what language, when they
    become one."""
    langs = {str(e.get("lang") or "") for e in targets}
    if any(str(e.get("actual_text") or "").strip() for e in targets):
        # Text in place of the whole of one would silence the rest, so it now
        # stands for all of them.
        spoken = []
        for elem in targets:
            text = str(elem.get("text") or "")
            for part in _replaced_words(elem):
                text = text.replace(part["words"], part["spoken"], 1)
            spoken.append(str(elem.get("actual_text") or "").strip() or text.strip())
        merged["actual_text"] = " ".join(filter(None, spoken))
        # What was replaced before is still what the file has there (changed_numbers).
        merged["passages"] = [p for elem in targets for p in elem.get("passages") or [] if is_replaced(p)]
    else:
        passages = [
            passage
            for elem in targets
            for passage in [
                *(
                    [{"lang": elem["lang"], "words": str(elem.get("text") or ""), "boxes": _boxes_of(elem)}]
                    if len(langs) > 1 and elem.get("lang")
                    else []
                ),
                *(elem.get("passages") or []),
            ]
        ]
        if passages:
            merged["passages"] = passages
    if len(langs) > 1:
        merged.pop("lang", None)


CharBox = tuple[float, float, float, float]


def _as_box(char: CharBox) -> dict[str, float]:
    return dict(zip("lbrt", char, strict=True))


def _drawn_at(
    drawn: list[tuple[str, CharBox, dict[str, float]]], numbers: set[int]
) -> dict[str, list[dict[str, float]]]:
    """Where these of a page's characters are, for a passage of the plan: a
    box around each stretch of them. Where the boxes also hold other words,
    the points its own letters and theirs are drawn at (see is_in_passage)."""
    boxes = _line_boxes([box for number, (_, box, _) in enumerate(drawn) if number in numbers])
    around = [ContentTarget(0, box=box, passage=passage) for box in boxes for passage in (None, (0, "", None))]
    others: list[dict[str, float]] = []
    word: list[int] = []
    for number, (char, box, _) in enumerate([*drawn, (" ", (0.0,) * 4, {})]):
        ends = not _squeezed(char)
        if word and (ends or _word_break(_as_box(drawn[word[-1]][1]), _as_box(box))):
            held = _around([drawn[letter][1] for letter in word])
            if numbers.isdisjoint(word) and any(
                (owner := _owner_of(held, around, turn)) and owner.passage for turn in (0, 1)
            ):
                others += [drawn[letter][2] for letter in word]
            word = []
        if not ends:
            word.append(number)
    if not others:
        return {"boxes": boxes}
    return {"boxes": boxes, "letters": [drawn[number][2] for number in sorted(numbers)], "other_letters": others}


@dataclass(frozen=True)
class WordPlace:
    """One place words stand on a page."""

    chars: list[CharBox]
    # The letters of the printed words it begins and ends in that it leaves
    # out. Words end where the page has a space or a gap, as the tagger breaks
    # them (tagger_ownership._measured_words), and are tagged whole.
    before: str
    after: str
    # Whether its capitals are where the words asked for have them.
    same_case: bool
    # The page's text around it.
    around: str
    # Where it is, as a passage has it (see _drawn_at).
    drawn_at: dict[str, list[dict[str, float]]]


def _around_unreadable(reading: str) -> list[str]:
    """Each character with no meaning in what is spoken, with the words around it."""
    if NO_MEANING not in reading:
        return []
    spoken = " ".join(without_marks(reading).split())
    return [spoken[max(at.start() - 20, 0) : at.end() + 20].strip() for at in re.finditer(NO_MEANING, spoken)]


def _capitals(text: str) -> list[bool]:
    """Which of its letters are capitals."""
    return [char.isupper() for char in unicodedata.normalize("NFKC", text) if char.isalpha()]


def _spans(words: str, text: str) -> Iterator[tuple[int, int]]:
    """Where these squeezed words stand in squeezed text, as re.finditer would give it. A hyphen
    that ends a line may be left out of the words, and a row of marks stands for any number of
    characters with no meaning. LINE_END_HYPHEN is a hyphen and has no meaning too, so a pattern
    could divide a row of them in more ways than can be tried. This keeps every place the words so
    far can end, and tries each once."""
    words = re.sub(f"{NO_MEANING}+", NO_MEANING, words)
    start = found = 0
    while words and start < len(text):
        # Words that begin with a mark, and are not found from the start of a row, are not found from inside it.
        if words[0] == NO_MEANING and start > found and UNREADABLE_SYMBOL.match(text[start - 1]):
            start += 1
            continue
        ends = {start}
        for at, letter in enumerate(words):
            if at:
                ends |= {end + 1 for end in ends if text.startswith(LINE_END_HYPHEN, end)}
            if letter == NO_MEANING:
                rows: set[int] = set()
                for end in sorted(ends):
                    if end not in rows and (row := UNREADABLE_SYMBOL.match(text, end)):
                        rows.update(range(end + 1, row.end() + 1))
                ends = rows
            else:
                either = ("-", LINE_END_HYPHEN) if letter == "-" else letter
                ends = {end + 1 for end in ends if text.startswith(either, end)}
            if not ends:
                start += 1
                break
        else:
            yield start, max(ends)
            start = found = max(ends)


def _word_places_sync(
    input_pdf: Path, page_index: int, boxes: list[dict[str, float]], words: str, others: Sequence[dict[str, float]] = ()
) -> list[WordPlace]:
    """Each place these words stand inside the boxes, in the order the page's
    text runs, as words of their own or within others. A letter just outside
    the boxes counts too, unless it is in one of the ``others``. A word broken
    at the end of a line may be given with its hyphen or without."""

    def is_in(box: CharBox, held: Sequence[dict[str, float]], room: float) -> bool:
        x, y = 0.5 * (box[0] + box[2]), 0.5 * (box[1] + box[3])
        return any(
            own["l"] - room <= x <= own["r"] + room and own["b"] - room <= y <= own["t"] + room for own in held
        )

    drawn = _drawn_characters(input_pdf, page_index)
    # Each squeezed letter with its character's box and number, and whether a word starts there.
    letters: list[tuple[str, CharBox, bool, int]] = []
    previous: CharBox | None = None
    for number, (char, box, _) in enumerate(drawn):
        if not (squeezed := _squeezed(char)):
            previous = None
            continue
        if not is_in(box, boxes, 3) or (is_in(box, others, 0) and not is_in(box, boxes, 0)):
            previous = box
            continue
        starts = previous is None or _word_break(_as_box(previous), _as_box(box))
        letters += [(letter, box, starts and at == 0, number) for at, letter in enumerate(squeezed)]
        previous = box
    text = "".join(LINE_END_HYPHEN if drawn[number][0] == LINE_END_HYPHEN else letter for letter, *_, number in letters)
    places = []
    for begin, stop in _spans(_squeezed(words), text):
        start, end = begin, stop
        while start and not letters[start][2]:
            start -= 1
        while end < len(letters) and not letters[end][2]:
            end += 1
        held = letters[start:end]
        first, last = held[0][3], held[-1][3]
        around = _shown("".join(char for char, *_ in drawn[max(first - 30, 0) : last + 30]))
        begins, ends = letters[begin][3], letters[stop - 1][3] + 1
        places.append(
            WordPlace(
                chars=list(dict.fromkeys(box for _, box, _, _ in held)),
                drawn_at=_drawn_at(drawn, {number for *_, number in held}),
                before=_shown("".join(char for char, *_ in drawn[first:begins])).strip(),
                after=_shown("".join(char for char, *_ in drawn[ends : last + 1])).strip(),
                same_case=_capitals("".join(char for char, *_ in drawn[begins:ends])) == _capitals(words),
                around=" ".join(spoken_for_review(around).split()),
            )
        )
    return places


def _in_frame(drawn_at: dict[str, list[dict[str, float]]], frame: PageFrame) -> dict[str, list[dict[str, float]]]:
    return {kind: [frame.to_docling(box) for box in boxes] for kind, boxes in drawn_at.items()}


def _line_boxes(chars: list[CharBox]) -> list[dict[str, float]]:
    """A box around each stretch of these characters that stands on one line
    in one size, as a box around a tall letter and small ones has its middle
    above or below the small ones. Text runs across the page or up or down it,
    whichever way makes fewer stretches of it."""

    def stretches(low: int, high: int) -> list[list[CharBox]]:
        found: list[list[CharBox]] = []
        for box in chars:
            if found and all(math.isclose(found[-1][-1][side], box[side], abs_tol=0.5) for side in (low, high)):
                found[-1].append(box)
            else:
                found.append([box])
        return found

    return [_around(stretch) for stretch in min(stretches(1, 3), stretches(0, 2), key=len)]


def _found_after(text: str, needle: str, at: int) -> int | None:
    """Where words start in a text, after position ``at``, matching case if
    they can."""
    if not needle:
        return None
    found = text.find(needle, at + 1)
    if found == -1:
        found = text.lower().find(needle.lower(), at + 1)
    return found if found > at else None


def _words_at(text: str) -> list[tuple[str, int]]:
    """Each word of a text, and where it starts."""
    return [(match[0], match.start()) for match in re.finditer(r"\S+", text)]


def _same_point(text: str, other: str, at: int) -> int:
    """Where in another wording of a text the word that starts at ``at`` is, or
    the one that stands in its place."""
    words, others = _words_at(text), _words_at(other)
    number = sum(start < at for _, start in words)
    same = SequenceMatcher(None, [word for word, _ in words], [word for word, _ in others], autojunk=False)
    for _, i, j, k, m in same.get_opcodes():
        if number < j:
            # Where words differ, those that are as far along stand for each other.
            along = k + round((number - i) * (m - k) / (j - i))
            return others[along][1] if along < len(others) else len(other)
    return len(other)


def _cut_at(text: str, spoken: str, needles: list[str]) -> tuple[list[int], list[int]] | str:
    """Where each part begins in an element's own words and in those spoken in
    their place, or the words that are in neither. A part may be named by
    either."""
    cuts, said = [0], [0]
    for needle in needles:
        own = _found_after(text, needle, cuts[-1])
        given = own if spoken == text else _found_after(spoken, needle, said[-1])
        if own is None and given is None:
            return needle
        if spoken == text:
            assert own is not None
            cuts.append(own)
            said.append(own)
            continue
        if own is None:
            assert given is not None
            own = _same_point(spoken, text, given)
        meant = _same_point(text, spoken, own)
        # The same words can be there more than once.
        while given is not None and (later := _found_after(spoken, needle, given)) is not None and (
            abs(later - meant) < abs(given - meant)
        ):
            given = later
        cuts.append(own)
        said.append(meant if given is None else given)
    return cuts, said


def _places_in(text: str, shown: list[Shown]) -> list[int]:
    """Where in an element's text each character shown in its boxes is. The
    boxes need not be in the order the text runs, nor a line's words, nor the
    page's letters be quite the text's: a hyphen printed at a line's end is not
    in it."""
    left, places = text, []
    for _, box in groupby(shown, key=lambda item: item[0]):
        own = "".join(char for _, char, _ in box)
        found: list[int | None] = [None] * len(own)
        # Each look finds what is in the same order in both, and the next one
        # what is still unmatched. A letter by itself could be any.
        while same := [
            match
            for match in SequenceMatcher(None, own, left, autojunk=False).get_matching_blocks()
            if match.size > 1
        ]:
            for here, there, size in same:
                found[here : here + size] = range(there, there + size)
                own = own[:here] + "\1" * size + own[here + size :]
                left = left[:there] + "\0" * size + left[there + size :]
        # What is only printed goes with what is before it, or else after it.
        near = next((place for place in found if place is not None), len(text))
        for place in found:
            near = near if place is None else place
            places.append(near)
    return places


def _split_boxes_sync(
    input_pdf: Path,
    page_index: int,
    boxes: list[dict[str, float]],
    texts: list[str],
    whole: list[list[dict[str, float]]],
) -> list[list[dict[str, float]]]:
    """Share out an element's boxes, in user space, between the parts of its
    text. A line that holds the end of one and the start of the next is divided
    where they meet. The letters in each of the ``whole`` stretches, which are
    spoken as one piece, all go to the part that has most of them; a part that
    leaves with none has no boxes."""
    shown = _characters_in_sync(input_pdf, page_index, boxes)
    ends = list(accumulate(len(_squeezed(text)) for text in texts))
    places = _places_in("".join(map(_squeezed, texts)), shown)
    ordered = sorted(zip(places, shown, strict=True), key=lambda pair: pair[0])
    owners = [min(bisect_right(ends, place), len(texts) - 1) for place, _ in ordered]
    if len(set(owners)) < len(texts):
        return _shared_by_length(boxes, [len(_squeezed(text)) for text in texts])
    for stretch in whole:
        held = [
            n
            for n, (_, (_, _, (left, bottom, right, top))) in enumerate(ordered)
            if any(
                line["l"] <= (left + right) / 2 <= line["r"] and line["b"] <= (bottom + top) / 2 <= line["t"]
                for line in stretch
            )
        ]
        if held:
            [(most, _)] = Counter(owners[n] for n in held).most_common(1)
            for n in held:
                owners[n] = most
    parts: list[list[Shown]] = [[] for _ in texts]
    for owner, (_, item) in zip(owners, ordered, strict=True):
        parts[owner].append(item)

    def on_line_of(item: Shown, start: Shown) -> bool:
        middle = 0.5 * (item[2][1] + item[2][3])
        return item[0] == start[0] and start[2][1] <= middle <= start[2][3]

    shared = []
    for number, part in enumerate(parts):
        starts = [other[0] for other in parts[max(1, number) : number + 2] if other]
        groups: dict[tuple[int, int], list[tuple[float, float, float, float]]] = defaultdict(list)
        for item in part:
            line = next((n for n, start in enumerate(starts) if on_line_of(item, start)), -1)
            groups[item[0], line].append(item[2])
        shared.append([_around(group) for group in groups.values()])
    return shared


def _shared_by_length(
    boxes: list[dict[str, float]], lengths: list[int]
) -> list[list[dict[str, float]]]:
    """Boxes shared out from the top between texts of these lengths, for words
    the file has no letters for."""
    if len(boxes) >= len(lengths) > 1:
        return [[box] for box in boxes[: len(lengths) - 1]] + [boxes[len(lengths) - 1 :]]
    around = _around([(b["l"], b["b"], b["r"], b["t"]) for b in boxes])
    height, total = around["t"] - around["b"], max(1, sum(lengths))
    tops = [round(around["t"] - height * end / total, 2) for end in accumulate(lengths, initial=0)]
    return [[{**around, "t": top, "b": bottom}] for top, bottom in pairwise(tops)]


def _as_bookmarks(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """These headings as the file's bookmarks read: each one level below the
    nearest one before it that ranks higher."""
    over: list[int] = []
    bookmarks = []
    for entry in entries:
        while over and over[-1] >= entry["level"]:
            over.pop()
        over.append(entry["level"])
        bookmarks.append(
            {
                "title": str(entry["text"]).strip(),
                "page": entry["page_index"],
                "level": min(6, len(over)),
                "broken_destination": False,
            }
        )
    return bookmarks


def _page_keys(
    structure: dict[str, Any], alts: list[dict[str, Any]], page_count: int
) -> list[str]:
    """For each page, the same as long as the plan has it read the same."""
    elements = [
        elem | {"cells": copy.deepcopy(elem["cells"])} if elem.get("cells") else dict(elem)
        for elem in structure.get("elements", [])
    ]
    # The level a heading is given depends on the headings before it.
    _normalize_heading_hierarchy([e for e in elements if not e.get("continuation")])
    described = {alt["figure_index"]: alt for alt in alts}
    pages: list[list[Any]] = [[] for _ in range(page_count)]
    for elem in elements:
        if 0 <= (page := int(elem.get("page", 0))) < page_count:
            pages[page].append([elem, described.get(elem.get("figure_index"))])
    for store in ("link_label_overrides", "form_field_overrides"):
        for item in structure.get(store) or []:
            pages[item["page"]].append([store, item])
    return [page_digest(structure.get("language"), page) for page in pages]


def _but_for_reasons(snapshot: dict[str, Any]) -> dict[str, Any]:
    """A page's snapshot without why its silent things are silent."""
    return snapshot | {
        "elements": [{key: held for key, held in e.items() if key != "silent_because"} for e in snapshot["elements"]],
        "silent": set(snapshot["silent"]),
    }


# A place where a text or a picture is printed: the page, the element it is in
# unless it is a line that stays silent, its words and its boxes.
Printed = tuple[int, dict[str, Any] | None, str, list[dict[str, float]]]

# What a fixer decides for the whole document.
_DOCUMENT_KEYS = ("title", "title_decided", "language", "bookmark_plan", "page_label_ranges")
_NOT_SET = ("not set",)


@dataclass
class Change:
    """What one reply of a fixer changed: each page and each thing about the
    document, as it was and as it became."""

    pages: dict[int, tuple[dict[str, Any], dict[str, Any]]]
    document: dict[str, tuple[Any, Any]]

    def __bool__(self) -> bool:
        return bool(self.pages or self.document)


class RemediationPlan:
    """Mutable semantic plan + deterministic tool handlers for one PDF job."""

    def __init__(
        self,
        input_pdf: Path,
        structure_json: dict[str, Any],
        original_filename: str,
        settings: Settings,
        existing_alt_texts: list[dict[str, Any]] | None = None,
    ):
        self.input_pdf = input_pdf
        self.source = SourceReading()
        # The upright lines and the characters of pages with tables.
        self._drawn_on: dict[int, tuple[list[dict[str, float]], _ByHeight]] = {}
        # The elements that a page prints a bullet before.
        self._bulleted: set[int] = set()
        # A picture printed in the same place on several pages -> the first of them.
        self._same_picture: dict[int, int] = {}
        self.original_filename = original_filename
        self.settings = settings
        self.structure: dict[str, Any] = copy.deepcopy(structure_json)
        self._use_elements()
        # Never reused, so a page restored to an earlier version can't clash.
        self._next_id = 0
        around = {
            e.get("list_group_ref"): e.get("parent_list_group_ref")
            for e in self.elements
            if e.get("type") == "list_item"
        }
        for elem in self.elements:
            elem["_id"] = self._new_id()
            if elem.get("type") == "list_item":
                depth, outer = 1, elem.get("parent_list_group_ref")
                while outer is not None and depth < 6:
                    depth, outer = depth + 1, around.get(outer)
                elem["list_level"] = depth
        # The tagger finds a figure's description by this number, whatever
        # order the figures are in or whichever of them are dropped.
        used = [e["figure_index"] for e in self.elements if isinstance(e.get("figure_index"), int)]
        self._next_figure = max(used, default=-1) + 1
        figures: dict[int, dict[str, Any]] = {}
        for elem in self.elements:
            if elem.get("type") == "figure":
                if not isinstance(elem.get("figure_index"), int) or elem["figure_index"] in figures:
                    self._number_figure(elem)
                figures[elem["figure_index"]] = elem
        # Element id -> its picture's description, or that it is decoration.
        self.figure_overrides: dict[int, dict[str, Any]] = {}
        for alt in existing_alt_texts or []:
            fi = alt.get("figure_index")
            if isinstance(fi, int) and fi in figures:
                self.figure_overrides[figures[fi]["_id"]] = {
                    "text": str(alt.get("text") or ""),
                    "decorative": bool(alt.get("decorative")) or alt.get("status") == "rejected",
                }
        self.last_verify: dict[str, Any] | None = None
        # Counts changes, to know which of them the file was last made with.
        self.revision = 0
        self._read_revision = self._checked_revision = -1
        # Counts the times that what the file says was taken in.
        self._makes = 0
        # What is printed more than once, and the outline, and when each was so.
        self._printed_then: tuple[tuple[int, int], list[list[Printed]]] | None = None
        self._outline_then: tuple[list[str], list[dict[str, Any]]] | None = None
        # The headings each page was last made with.
        self._headings: dict[int, list[dict[str, Any]]] = {}
        # What decided each page the last time it was made.
        self._page_keys: list[str] = []
        self._making = asyncio.Lock()
        self.edits_count = 0
        self.edited_pages: set[int] = set()
        # What the last compiled file says, page by page (zero-based).
        self.readings: list[str] = []
        self.silent: list[list[UnspokenLine]] = []
        # How many pages have each of those lines, its number and all.
        self._silent_on: Counter[str] = Counter()
        # The same before repeating lines are marked, which takes every page.
        self._unspoken: list[list[UnspokenLine]] = []
        self.annotations: list[dict[str, list[dict[str, Any]]]] = []
        self.bookmarks: list[dict[str, Any]] = []
        self.lines_by_id: dict[str, UnspokenLine] = {}
        # Lines spoken with a picture because its box is around them.
        self.lines_in_pictures: dict[int, dict[str, UnspokenLine]] = {}
        # Lines in a picture's box that are not spoken: its description is
        # heard instead, or it has none yet.
        self.lines_behind_pictures: dict[int, dict[str, UnspokenLine]] = {}
        # Text the fixer decided stays silent, and why, by page, words and line id:
        # another line on the page can have the same words.
        self.kept_silent: dict[tuple[int, str, str], str] = {}
        # What the layout step guessed, until someone who looks at the page has
        # been asked: elements that are each one line it missed, with nothing to
        # say what they belong with, and those it joined from pieces that stand
        # apart, such as two columns, or two labels side by side.
        self.missed_lines: set[int] = set()
        self.joined_pieces: set[int] = set()
        # The letters of every word the file has on each page, and whether
        # those of a line on a page are on no other (see _only_here).
        self._page_letters: list[str] = []
        self._on_one_page: dict[tuple[int, str], bool] = {}
        self._letters_of: dict[str, tuple[str, str]] = {}
        # Silent lines given an element since the last compile.
        self._claimed: set[str] = set()
        # Pictures that are real text in a plain box: the text is spoken, and
        # the description is not used.
        self.read_as_text: set[int] = set()
        # Replacements that leave out words of the author's, and were
        # questioned once: sent again, they are meant.
        self._questioned: set[tuple[str, str]] = set()
        # Pages with a picture nobody has described.
        self.undescribed_on: set[int] = set()
        # Elements with no text of the file's own inside.
        self.wordless: set[int] = set()
        # Elements the last file made has no tag for, so that the words given
        # them are never heard.
        self._untagged: set[int] = set()
        # What the last file says for each element, and in each cell by its
        # table, row and column.
        self.heard: dict[int, str] = {}
        self.heard_in_cells: dict[tuple[int, int, int], str] = {}
        # The replaced words of each element that the last file does not speak.
        self._unsaid: dict[int, list[tuple[Any, dict[str, str]]]] = {}
        # What the last file says in each cell, by its table, row and column,
        # that has the words a model wrote there in another order.
        self._out_of_order: dict[tuple[int, int, int], str] = {}
        # Line -> id, so a line keeps its id however often the file is remade.
        self._line_ids: dict[tuple[object, ...], str] = {}
        self._lines_numbered: Counter[int] = Counter()
        self._images: dict[int, str] = {}
        # See raised_letters, by page.
        self._raised: dict[int, list[tuple[str, str]]] = {}
        # See _recognized_sync, by page.
        self._recognized: dict[int, list[tuple[CharBox, bool]]] = {}
        # Tables whose recognized words a fixer has been asked to compare, and
        # other elements whose own words a fixer has said are right.
        self._compared: set[int] = set()
        self._as_printed: set[int] = set()
        self._together: dict[tuple[int, ...], str] = {}

    def _use_elements(self) -> None:
        self.elements = PlanElements(self.structure.get("elements") or [])
        self.structure["elements"] = self.elements

    def _new_id(self) -> int:
        self._next_id += 1
        return self._next_id - 1

    def _number_figure(self, elem: dict[str, Any]) -> None:
        elem["figure_index"] = self._next_figure
        self._next_figure += 1

    def _set_type(self, elem: dict[str, Any], new_type: str) -> None:
        elem["type"] = new_type
        if new_type != "heading":
            elem.pop("level", None)
        elif not elem.get("level"):
            elem["level"] = 2
        if new_type != "list_item":
            elem.pop("begins_list", None)
        if new_type not in HAVE_LIST_LEVELS:
            elem.pop("list_level", None)
        else:
            elem.setdefault("list_level", 1)
        if new_type != "artifact":
            elem.pop("artifact_type", None)
        if new_type == "figure" and not isinstance(elem.get("figure_index"), int):
            self._number_figure(elem)

    def _set_level(self, elem: dict[str, Any], level: int | None) -> bool:
        """Set how deep a heading, a list item or a contents entry is, or which list
        item a paragraph, picture or formula belongs inside. Others have no level."""
        if not isinstance(level, int) or not 1 <= level <= 6:
            return False
        if elem.get("type") == "heading":
            elem["level"] = level
            elem.pop("author_heading_level", None)
        elif elem.get("type") in HAVE_LIST_LEVELS or elem.get("type") in GO_IN_LIST_ITEMS:
            elem["list_level"] = level
        else:
            return False
        return True

    def _recognized_on(self, page: int) -> list[tuple[CharBox, bool]]:
        if page not in self._recognized:
            self._recognized[page] = _recognized_sync(self.input_pdf, page)
        return self._recognized[page]

    def _was_recognized(self, elem: dict[str, Any]) -> bool:
        """Whether most of an element's letters were read from a picture."""
        page = elem.get("page")
        if page is None or not (letters := self._recognized_on(int(page))):
            return False
        boxes = [self.frames()[int(page)].to_user_space(box) for box in _boxes_of(elem)]
        held = [
            read
            for (left, bottom, right, top), read in letters
            if any(b["l"] <= (left + right) / 2 <= b["r"] and b["b"] <= (bottom + top) / 2 <= b["t"] for b in boxes)
        ]
        return 2 * sum(held) > len(held)

    def _recognized_elements(self, page: int) -> list[tuple[int, dict[str, Any]]]:
        return [
            (eid, elem)
            for eid, elem in self.page_elements(page)
            if elem.get("type") not in {"figure", "artifact", "formula"}
            and not self._is_hidden(elem)
            and self._was_recognized(elem)
        ]

    async def recognized_to_check(self, page: int) -> tuple[list[int], list[int]]:
        """The elements of a page whose words text recognition read and no fixer
        has given yet, and the tables among them, to ask about once."""
        await to_thread(self._recognized_on, page)
        found = self._recognized_elements(page)
        tables = [eid for eid, elem in found if elem.get("type") == "table" and eid not in self._compared]
        self._compared.update(tables)
        return [
            eid
            for eid, elem in found
            if elem.get("type") != "table"
            and not str(elem.get("actual_text") or "").strip()
            and eid not in self._as_printed
        ], tables

    async def raised_note(self, page: int) -> str:
        """What the page prints small and raised that is still heard as if it
        stood on the line, with ^ before it."""
        if page not in self._raised:
            self._raised[page] = await to_thread(raised_letters, self.input_pdf, page)
        heard = _squeezed(self.reading(page))
        return ", ".join(
            dict.fromkeys(
                f"{before}^{raised}" for before, raised in self._raised[page] if _squeezed(before + raised) in heard
            )
        )

    async def has_recognized_words(self, page: int) -> bool:
        await to_thread(self._recognized_on, page)
        return bool(self._recognized_elements(page))

    def _question(self, where: str, elem: dict[str, Any], owner: dict[str, Any], spoken: str) -> str | None:
        """Why a replacement of ``owner``'s words, an element or a part of it,
        may be wrong, the first time it is sent. Words that text recognition
        read are not the author's typing, and other words may well take their
        place, but not nothing."""
        if self._was_recognized(elem):
            dropped = _dropped(said_for(owner), spoken)
            if not dropped or (where, spoken) in self._questioned:
                return None
            self._questioned.add((where, spoken))
            quoted = ", ".join(f'"{_some(words.split())}"' for words in dropped[:8])
            return (
                f"Not applied yet: {where} says {quoted} now, and nothing you gave stands in its place, so a "
                "listener would no longer hear it. Give all the words of it that the picture shows. If it "
                "shows none, send this again and it will be applied."
            )
        left_out = _left_out(str(owner.get("text") or ""), spoken)
        if not left_out or owner.get("type") == "formula" or (where, spoken) in self._questioned:
            return None
        self._questioned.add((where, spoken))
        words = ", ".join(f'"{word}"' for word in left_out[:8])
        return (
            f"Not applied yet: {where} would no longer say {words}, or say it fewer times. If the "
            "page prints exactly the words you gave, because the file's text is garbled, send this "
            "again and it will be applied. If the page prints it as the file has it, leave it: the "
            "author's words are never corrected or left out, misspellings included."
        )

    def _cannot_be(self, elem: dict[str, Any], new_type: str, spoken: str) -> str | None:
        """Why a change of type would leave an element with nothing to speak,
        when it is also given ``spoken`` to say."""
        eid, now = elem["_id"], elem.get("type")
        if new_type in {now, "artifact", "figure"}:
            return None
        if now == "figure" and eid in self.wordless:
            if new_type == "table":
                return (
                    f"Element {eid} is a picture that holds no text in the file, so it can't be a "
                    "table: put every row in its alt_text."
                )
            if not spoken:
                return (
                    f"Element {eid} is a picture that holds no text in the file. To make it a "
                    f"{new_type}, give the words it shows as its actual_text in the same edit."
                )
        if new_type == "table" and not elem.get("cells"):
            return f"Element {eid} has no cells. Use write_table to make it a table."
        return None

    def _touched(self, page: int) -> None:
        self.edits_count += 1
        self.edited_pages.add(page)
        self.revision += 1

    @property
    def unchecked(self) -> bool:
        return self._checked_revision != self.revision

    @property
    def page_count(self) -> int:
        return len(self.frames())

    def frames(self) -> list[PageFrame]:
        if not self.source.frames:
            with PDFIUM_LOCK:
                doc = pdfium.PdfDocument(str(self.input_pdf))
                try:
                    self.source.frames = [PageFrame.of(page) for page in doc]
                finally:
                    doc.close()
        return self.source.frames

    async def clean_image(self, page: int) -> str:
        """The page as anyone sees it. The input never changes, so draw it once."""
        if page not in self._images:
            self._images[page] = await to_thread(_render_page_image_sync, self.input_pdf, page)
        return self._images[page]

    async def pages_together(self, pages: Sequence[int]) -> list[tuple[Sequence[int], str]]:
        """Pictures of many pages, small, each with the pages it shows."""
        shown = []
        for at in range(0, len(pages), TOGETHER_PAGES):
            some = tuple(pages[at : at + TOGETHER_PAGES])
            if some not in self._together:
                self._together[some] = await to_thread(_render_pages_together_sync, self.input_pdf, some)
            shown.append((some, self._together[some]))
        return shown

    def page_snapshot(self, page: int) -> dict[str, Any]:
        """Everything that decides how one page is read."""
        ids = {eid for eid, _ in self.page_elements(page)}
        return copy.deepcopy(
            {
                "elements": self.elements.on(page),
                "figures": {i: ov for i, ov in self.figure_overrides.items() if i in ids},
                "silent": {k: why for k, why in self.kept_silent.items() if k[0] == page},
                **{
                    key: [item for item in self.structure.get(key, []) if item.get("page") == page]
                    for key in ("link_label_overrides", "form_field_overrides")
                },
            }
        )

    def differs(self, page: int, was: dict[str, Any]) -> bool:
        """Whether a page is not as it was in an earlier snapshot. Why something
        is silent is for a reviewer: another reason alone changes nothing."""
        return _but_for_reasons(self.page_snapshot(page)) != _but_for_reasons(was)

    def what_changed(self, page: int, was: dict[str, Any], said: str) -> dict[str, Any]:
        """What is different on a page since an earlier snapshot and reading:
        its elements, as they are now, and what is spoken."""
        before, after = (
            {e["_id"]: (e, shot["figures"].get(e["_id"])) for e in shot["elements"]}
            for shot in (_but_for_reasons(was), _but_for_reasons(self.page_snapshot(page)))
        )
        lines, spoken = said.splitlines(), self.reading(page).splitlines()
        moves = [m for m in SequenceMatcher(None, lines, spoken, autojunk=False).get_opcodes() if m[0] != "equal"]
        different = {
            "elements": [e for e in self.serialize_page_elements(page) if after.get(e["id"]) != before.get(e["id"])],
            "elements_gone": sorted(before.keys() - after.keys()),
            "no_longer_spoken": [line for _, i, j, _, _ in moves for line in lines[i:j] if line],
            "now_spoken": [line for _, _, _, i, j in moves for line in spoken[i:j] if line],
        }
        return {key: value for key, value in different.items() if value}

    def restore_page(self, page: int, snapshot: dict[str, Any]) -> None:
        snapshot = copy.deepcopy(snapshot)
        current = {eid for eid, _ in self.page_elements(page)}
        start = next(
            (i for i, e in enumerate(self.elements) if int(e.get("page", 0)) >= page),
            len(self.elements),
        )
        others = [e for e in self.elements if int(e.get("page", 0)) != page]
        self.elements[:] = [*others[:start], *snapshot["elements"], *others[start:]]
        for eid in current:
            self.figure_overrides.pop(eid, None)
        self.figure_overrides.update(snapshot["figures"])
        for key in [k for k in self.kept_silent if k[0] == page]:
            del self.kept_silent[key]
        self.kept_silent.update(snapshot["silent"])
        for key in ("link_label_overrides", "form_field_overrides"):
            if key in self.structure:
                self.structure[key] = [
                    *(item for item in self.structure[key] if item.get("page") != page),
                    *snapshot[key],
                ]
        self._part_what_lost_its_beginning()
        self.revision += 1

    def _part_what_lost_its_beginning(self) -> None:
        """Make a text what it was before it was joined to one on an earlier
        page, where a page that goes back takes the join with it."""
        for elem in self.elements:
            if "before_joining" in elem and self._parts_around(elem)[0] is None:
                self._part_from_here(elem)
                if self._parts(elem["continued_ref"]) == [elem]:
                    del elem["continued_ref"]

    def document_snapshot(self) -> dict[str, Any]:
        """What is decided for the document and not for a page of it."""
        return copy.deepcopy({key: self.structure.get(key, _NOT_SET) for key in _DOCUMENT_KEYS})

    def restore_document(self, snapshot: dict[str, Any]) -> None:
        for key, was in snapshot.items():
            if was == _NOT_SET:
                self.structure.pop(key, None)
            else:
                self.structure[key] = copy.deepcopy(was)
        self.revision += 1

    def change_since(self, pages: dict[int, dict[str, Any]], document: dict[str, Any]) -> Change:
        """All that has changed since these snapshots, a reason alone too: what
        isn't in it can't be taken back."""
        now = self.document_snapshot()
        shots = {page: self.page_snapshot(page) for page in pages}
        return Change(
            {page: (was, shots[page]) for page, was in pages.items() if was != shots[page]},
            {key: (was, now[key]) for key, was in document.items() if was != now[key]},
        )

    def take_back(self, change: Change) -> list[int]:
        """Put everything back as it was before a change. On pages that others
        have worked on since keep what they did: there, only the elements that
        are still as the change left them go back, and where it merged or
        split some, only if all are, as half of that loses or doubles words.
        Returns those pages."""
        shared = []
        for page, (was, became) in change.pages.items():
            if self.page_snapshot(page) == became:
                self.restore_page(page, was)
                continue
            shared.append(page)
            before, after = ({e["_id"]: e for e in shot["elements"]} for shot in (was, became))
            now = dict(self.page_elements(page))
            changed = {eid for eid in before.keys() | after.keys() if before.get(eid) != after.get(eid)}
            made = {eid for eid in changed if now.get(eid) == after.get(eid)}
            if before.keys() != after.keys() and made != changed:
                continue
            back = self.page_snapshot(page)
            elements = [
                before.get(e["_id"]) if e["_id"] in made else e for e in back["elements"]
            ]
            elements = [elem for elem in elements if elem is not None]
            ids = list(before)
            for at, eid in enumerate(ids):
                if eid in made and eid not in now:
                    # After what it came after, if that is still here.
                    ahead = (i for i, elem in enumerate(elements) if elem["_id"] in ids[:at])
                    elements.insert(max(ahead, default=-1) + 1, before[eid])
            back["elements"] = elements
            back["figures"] = {
                **{eid: ov for eid, ov in back["figures"].items() if eid not in made},
                **{eid: ov for eid, ov in was["figures"].items() if eid in made},
            }
            self.restore_page(page, back)
        self.restore_document(
            {key: was for key, (was, now) in change.document.items() if self.structure.get(key, _NOT_SET) == now}
        )
        return shared

    def plan_digest(self, pages: Iterable[int] | None = None) -> str:
        """The same for the same plan, to notice a fixer going in circles."""
        if pages is None:
            return page_digest(
                self.structure, self.figure_overrides, sorted(self.kept_silent.items())
            )
        snapshots = [self.page_snapshot(page) for page in sorted(pages)]
        return page_digest([{**s, "silent": sorted(s["silent"].items())} for s in snapshots])

    def page_review_digest(self, page: int, *, levels: bool) -> str:
        """Changes when what a reviewer would judge on the page changes, its
        heading ``levels`` among it or not."""
        spoken = self.reading(page)
        if not levels:
            spoken = re.sub(r"^#{1,6} ", "# ", spoken, flags=re.MULTILINE)
        return page_digest(levels, spoken, self.silent_note(page), self.annotation_note(page))

    def reading(self, page: int) -> str:
        return with_empties_counted(spoken_for_review(self.readings[page])) if page < len(self.readings) else ""

    def end_of_reading(self, page: int) -> str:
        """The last few things spoken on a page, for what the next begins with."""
        last = self.reading(page).split("\n\n")[-3:] if page >= 0 else []
        return "\n\n".join(text if len(text) <= 300 else f"…{text[-300:]}" for text in last)

    def start_of_reading(self, page: int) -> str:
        """The first few things spoken on a page, for what the one before ends with."""
        first = self.reading(page).split("\n\n")[:3]
        return "\n\n".join(text if len(text) <= 300 else f"{text[:300]}…" for text in first)

    def undecided_lines(self, page: int | None = None) -> dict[str, UnspokenLine]:
        """Text a listener never hears and nobody has accounted for."""
        return {
            key: line
            for key, line in self.lines_by_id.items()
            if (page is None or line.page == page)
            and key not in self._claimed
            and not self._why_silent(line)
        }

    def _hidden_over(self, line: UnspokenLine) -> dict[str, Any] | None:
        """The smallest silent element that holds this line, if one does."""
        box = self.frames()[line.page].to_docling(line.bbox)
        return min(
            (
                e
                for _, e in self.page_elements(line.page)
                if isinstance(e.get("bbox"), dict)
                and self._is_hidden(e)
                and _share_of(box, e["bbox"]) >= 0.5
            ),
            key=lambda e: _area(e["bbox"]),
            default=None,
        )

    def _why_silent(self, line: UnspokenLine) -> str:
        """The reason given for leaving a line silent, for itself or for the
        element that holds it."""
        given = self.kept_silent.get((line.page, line.text, self._line_ids.get(_drawn_where(line), "")))
        return given or str((self._hidden_over(line) or {}).get("silent_because") or "")

    def _only_here(self, line: UnspokenLine) -> bool:
        """Whether the file has a line's words on no other page, so that it is
        no running header or footer, whatever a layout step or a model took it for."""
        _, letters = self._words_and_letters(line.text)
        at = line.page, letters
        if at not in self._on_one_page:
            self._on_one_page[at] = bool(letters) and not any(
                letters in there for page, there in enumerate(self._page_letters) if page != line.page
            )
        return self._on_one_page[at]

    def _all_lines(self) -> dict[str, UnspokenLine]:
        """The lines of the document that have no element of their own."""
        pictures = (*self.lines_in_pictures.values(), *self.lines_behind_pictures.values())
        return {key: line for lines in (*pictures, self.lines_by_id) for key, line in lines.items()}

    def _lines_inside(self, eid: int) -> dict[str, UnspokenLine]:
        """The text in a picture that has no element of its own."""
        inside = self.lines_in_pictures.get(eid, {}) | self.lines_behind_pictures.get(eid, {})
        return {key: line for key, line in inside.items() if key not in self._claimed}

    def lines_named(self, line_ids: Iterable[Any]) -> list[str]:
        """The id of each line a model names. "3:4-3:9" is every line from the
        first to the last, in the order the model was shown them."""
        named: list[str] = []
        for given in map(str, line_ids):
            if not (run := _RUN_OF_LINES.fullmatch(given)):
                named.append(given)
                continue
            page, first, last = int(run["page"]) - 1, f"{run['page']}:{run['first']}", f"{run['page']}:{run['last']}"
            pictures = self.lines_in_pictures.keys() | self.lines_behind_pictures.keys()
            lists = [
                *self._never_spoken(page).values(),
                self.undecided_lines(page),
                *map(self._lines_inside, sorted(pictures)),
            ]
            listed = next((list(lines) for lines in lists if first in lines and last in lines), [])
            named += listed[listed.index(first) : listed.index(last) + 1] if listed else [given]
        return list(dict.fromkeys(named))

    def line(self, line_id: str) -> UnspokenLine | None:
        """A line of the page that has no element of its own."""
        return self._all_lines().get(line_id)

    def _left_out_of_description(self, elem: dict[str, Any]) -> str:
        """What the file has in a picture that is not in the description heard
        in its place: each printed row with a word the description lacks, whole,
        as a number says nothing without the rest of its row."""
        eid = elem["_id"]
        described = str(self.figure_overrides.get(eid, {}).get("text") or "")
        said = Counter(_word_key(word) for word in described.split())
        left_out = []
        for row in _by_row(self._lines_inside(eid)).values():
            words = Counter(key for word in row.split() if (key := _word_key(word)))
            if words - said:
                left_out.append(row)
            said -= words
        if not left_out:
            return ""
        rows = "\", \"".join(left_out)
        return (
            f'The description "{described[:60]}…" leaves out words that the file\'s own text has in that '
            f'picture, in these printed rows: "{rows}". A machine may have read that text off the '
            "picture, and wrongly. What the picture shows decides whether a listener misses any."
        )

    def _still_heard(self, elem: dict[str, Any]) -> str:
        """What is spoken from a picture that has no description to stand for it."""
        rows = "\", \"".join(_by_row(self._lines_inside(elem["_id"])).values())
        return (
            f"Figure {elem['_id']} is decorative, so no description is heard in place of the text in it, and "
            f'that text is spoken: "{rows}". Give what a listener should hear an element with add_element, and '
            "the rest a reason to stay silent with keep_silent."
        ) if rows else ""

    def silent_note(self, page: int) -> str:
        """What the page shows that is not spoken, and why, for a reviewer."""
        said: dict[str, list[UnspokenLine]] = defaultdict(list)
        for line in self.silent[page] if page < len(self.silent) else []:
            reason = self._why_silent(line)
            why = (
                "a number in the margin, as page numbers are"
                if line.kind == "page_number"
                else "repeats on other pages, each with a number of its own"
                if line.kind == "running" and self._silent_on[line.text] == 1
                else "repeats on other pages"
                if line.kind == "running"
                else "the header row of the table it continues, printed again: its headers "
                "were given where the table began"
                if line.kind == "repeated_header"
                else f"left silent on purpose: {reason}"
                if reason
                else "nobody has decided this should be silent"
            )
            alone = "; printed on no other page" if line.kind == "unexplained" and self._only_here(line) else ""
            said[f"{why}{alone}"].append(line)
        notes = [f"- {_quoted_by_row(lines)} ({why})" for why, lines in said.items()]
        notes += [
            f"- {unsaid}"
            for _, elem in self.page_elements(page)
            if elem.get("text_in_description")
            and not self._is_hidden(elem)
            and (unsaid := self._left_out_of_description(elem))
        ]
        same_on_pages = self._same_on_pages(page)
        notes += [
            "- [Picture] (the same picture is printed in the same place on other pages)"
            for eid, elem in self.page_elements(page)
            if elem.get("type") == "figure" and eid in same_on_pages and self._is_hidden(elem)
        ]
        # Words that are drawn, or in a picture, are in none of those lines.
        listed = _squeezed(" ".join(line.text for line in (self.silent[page] if page < len(self.silent) else [])))
        for _, elem in self.page_elements(page):
            words = " ".join(str(elem.get("text") or "").split())
            if elem.get("type") == "artifact" and words and _squeezed(words) not in listed:
                reason = elem.get("silent_because")
                notes.append(f'- "{words}" ({f"left silent on purpose: {reason}" if reason else "not spoken"})')
        return "\n".join(notes)

    def _words_and_letters(self, text: str) -> tuple[str, str]:
        """A text on one line, and its letters. The same texts are asked about
        for every page, and few of them change."""
        if text not in self._letters_of:
            words = " ".join(text.split())
            self._letters_of[text] = words, _letters(words)
        return self._letters_of[text]

    def _printed(self) -> list[list[Printed]]:
        """Each text and each picture that is printed more than once, by all
        the places it is in. Its hyphens are left out, because only what is
        spoken has them as the file does. It takes the whole document, and is
        asked for every page, so it is kept until something changes."""
        now = self.revision, self._makes
        if self._printed_then is None or self._printed_then[0] != now:
            self._printed_then = now, [places for places in self._find_printed().values() if len(places) > 1]
        return self._printed_then[1]

    def _find_printed(self) -> dict[str, list[Printed]]:
        printed: dict[str, list[Printed]] = defaultdict(list)
        for elem in self.elements:
            words, letters = self._words_and_letters(str(elem.get("text") or ""))
            if elem.get("type") not in {"figure", "table"} and letters:
                printed[letters].append((int(elem.get("page", 0)), elem, words, _boxes_of(elem)))
            elif elem.get("type") == "figure" and (first := self._same_picture.get(elem["_id"])) is not None:
                described = str(self.figure_overrides.get(elem["_id"], {}).get("text") or "")
                printed[f"picture {first}"].append(
                    (int(elem["page"]), elem, f"[Picture: {described}]" if described else "[Picture]", _boxes_of(elem))
                )
        for line in (line for lines in self.silent for line in lines):
            if letters := self._words_and_letters(line.text)[1]:
                box = self.frames()[line.page].to_docling(line.bbox)
                printed[letters].append((line.page, None, line.text, [box]))
        return printed

    def spoken_again(self) -> dict[str, tuple[list[int], list[int]]]:
        """Text or a picture printed in one place on several pages and silent on
        some of them, by its words: the pages where it is spoken after it was first
        printed, and those where it is silent."""
        found = {}
        for places in self._printed():
            first = min(page for page, *_ in places)
            silent = [(page, boxes) for page, elem, _, boxes in places if elem is None or self._is_hidden(elem)]
            again = {
                page: {other for other, there in silent if other != page and _same_place(boxes, there)}
                for page, elem, _, boxes in places
                if elem is not None and not self._is_hidden(elem) and page != first
            }
            if on := sorted(page for page, others in again.items() if others):
                found[next(words for page, _, words, _ in places if page == on[0])] = on, sorted(set().union(*(again[page] for page in on)))
        return found

    def _same_on_pages(self, page: int) -> dict[int, list[int]]:
        """The other pages with the same words, or picture, in the same place, by element."""
        return {
            elem["_id"]: others
            for places in self._printed()
            for here, elem, _, boxes in places
            if elem is not None and here == page
            and (others := sorted({p for p, _, _, there in places if p != page and _same_place(boxes, there)}))
        }

    def printed_before(self, page: int) -> list[int]:
        """What is spoken on this page and printed in the same place on an earlier one."""
        same_on_pages = self._same_on_pages(page)
        return [
            eid
            for eid, elem in self.page_elements(page)
            if min(same_on_pages.get(eid, [page])) < page and not self._is_hidden(elem)
        ]

    def picture_note(self, page: int) -> str:
        """The pictures whose words, if any, only a description can speak."""
        return "\n".join(
            f'- "{str(self.figure_overrides.get(eid, {}).get("text") or "")[:80]}"'
            for eid, elem in self.page_elements(page)
            if eid in self.wordless and elem.get("type") == "figure" and not self._is_hidden(elem)
        )

    def pictures_with_words(self, page: int) -> list[int]:
        """The pictures whose words the file has, where no fixer has decided how
        those are heard."""
        return [
            eid
            for eid, elem in self.page_elements(page)
            if elem.get("type") == "figure"
            and not elem.get("text_in_description")
            and not self._is_hidden(elem)
            and self._lines_inside(eid)
        ]

    def described_note(self, page: int) -> str:
        """The pictures whose words the file has, where a description is heard
        in place of them."""
        return "\n".join(
            f'- "{str(self.figure_overrides.get(eid, {}).get("text") or "")[:80]}"'
            for eid, elem in self.page_elements(page)
            if elem.get("type") == "figure"
            and elem.get("text_in_description")
            and not self._is_hidden(elem)
            and self._lines_inside(eid)
        )

    def replaced_note(self, page: int) -> str:
        """Where something other than the file's own text is spoken."""
        owners = [
            owner
            for _, elem in self.page_elements(page)
            # The reader is asked to compare all of those (has_recognized_words).
            if not self._is_hidden(elem) and not self._was_recognized(elem)
            for owner in [elem, *(elem.get("cells") or [])]
        ]
        whole = [
            (own, spoken)
            for owner in owners
            if (own := str(owner.get("text") or "").strip())
            and (spoken := str(owner.get("actual_text") or "").strip())
            and _squeezed(own) != _squeezed(spoken)
        ]
        parts = [(p["words"], p["spoken"]) for owner in owners for p in _replaced_words(owner)]
        return "\n".join(
            f'- the file has "{spoken_for_review(own[:300])}", '
            + (f'spoken as "{spoken[:300]}"' if spoken else "made silent")
            for own, spoken in [*whole, *parts]
        )

    def _find_wordless(self, pages: Collection[int]) -> set[int]:
        with PdfiumText(self.input_pdf) as words:
            return {
                eid
                for eid, elem in self._by_id().items()
                if elem.get("type") not in {"table", "artifact"}
                and int(elem.get("page", 0)) in pages
                and (boxes := _boxes_of(elem))
                and not words.in_boxes(
                    page := int(elem.get("page", 0)),
                    [self.frames()[page].to_user_space(box) for box in boxes],
                ).strip()
            }

    def _lies_on(self, page: int, rect: list[float]) -> str:
        """The element a box on the page covers most of its area with."""
        box = dict(zip("lbrt", rect, strict=True))
        frame = self.frames()[page]

        def overlap(elem: dict[str, Any]) -> float:
            return sum(
                _area(
                    {
                        "l": max(box["l"], b["l"]), "b": max(box["b"], b["b"]),
                        "r": min(box["r"], b["r"]), "t": min(box["t"], b["t"]),
                    }
                )
                for b in (frame.to_user_space(own) for own in _boxes_of(elem))
            )

        best = max(
            self.elements.on(page),
            key=overlap,
            default=None,
        )
        if best is None or overlap(best) <= 0:
            return ", on nothing the page has as an element"
        return f", on element {best['_id']} ({best.get('type')})"

    def annotation_note(self, page: int) -> str:
        found = self.annotations[page] if page < len(self.annotations) else {}

        def name(field: dict[str, Any]) -> str:
            return " ".join(str(field["label"]).split()).lower()

        def namesakes(field: dict[str, Any]) -> str:
            others = [other for other in found["fields"] if other is not field and name(other) == name(field)]
            return ", ".join(str(other["index"]) for other in others)

        return "\n".join(
            [
                *(
                    f'- link {item["index"]}: '
                    + (
                        f'speaks the page\'s own words "{item.get("words") or item["label"]}"'
                        if item["own_words"]
                        else f'has no words of its own, spoken as "{item["label"]}"'
                        + self._lies_on(page, item["rect"])
                    )
                    + f", goes to {item['target']}"
                    for item in [
                        i for i in found.get("links", []) if not i["hidden"] and i["rest_of"] is None
                    ][:80]
                ),
                *(
                    f'- form field {item["index"]}, a {item["field_type"]}: its name is "{item["label"]}"'
                    + (f", the same as field {others}" if (others := namesakes(item)) else "")
                    + (f', and in it is "{item["value"][:200]}"' if item["value"] else "")
                    for item in found.get("fields", [])[:80]
                ),
            ]
        )

    def makeup_note(self) -> str:
        """How each page is put together: how many there are of each kind of
        thing a listener meets, and the most letters heard without a break."""
        return "\n".join(
            f"- page {page + 1}: {', '.join(self._makeup(page)) or 'nothing is spoken'}"
            for page in range(self.page_count)
        )

    def _makeup(self, page: int) -> list[str]:
        kinds: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for _, elem in self.page_elements(page):
            if not self._is_hidden(elem):
                kinds[str(elem["type"])].append(elem)
        parts = []
        for kind, elems in kinds.items():
            many = f"{len(elems)} {kind.replace('_', ' ')}{'s' if len(elems) > 1 else ''}"
            if kind == "table":
                sizes = [f"{elem.get('num_rows') or 0} rows by {elem.get('num_cols') or 0} columns" for elem in elems]
                many += f" ({', '.join(sizes)})"
            elif kind not in {"figure", "formula"}:
                longest = max(len(line) for elem in elems for line in [*said_for(elem).splitlines(), ""])
                many += f" ({longest})"
            parts.append(many)
        return parts

    def _boxes_of_fields(self, page: int) -> list[tuple[int, dict[str, float]]]:
        """The number of each form field a listener meets on a page, and where it is."""
        found = self.annotations[page]["fields"] if page < len(self.annotations) else []
        frame = self.frames()[page]
        return [
            (item["index"], frame.to_docling(dict(zip("lbrt", item["rect"], strict=True))))
            for item in found
            if not item["hidden"] and len(item["rect"]) == 4
        ]

    async def fields_image(self, page: int) -> str | None:
        """The page with its form fields boxed and numbered, if it has any."""
        if not (fields := self._boxes_of_fields(page)):
            return None
        return await to_thread(_render_page_image_sync, self.input_pdf, page, (), fields)

    def fields_to_name(self, page: int) -> list[int]:
        """The form fields of a page that no fixer has named yet, by number."""
        named = {(k["page"], k["index"]) for k in self.structure.get("form_field_overrides") or []}
        found = self.annotations[page]["fields"] if page < len(self.annotations) else []
        return [item["index"] for item in found if not item["hidden"] and (page, item["index"]) not in named]

    def tables_without_row_headers(self, page: int) -> list[int]:
        """The tables of a page where no column is a header and no fixer has
        said that none is."""
        return [
            eid
            for eid, elem in self.page_elements(page)
            if elem.get("type") == "table"
            and (cells := elem.get("cells"))
            and not is_layout(elem)
            and not any(heads_row(cell) or cell.get("header_given") for cell in cells)
        ]

    def formulas_not_in_words(self, page: int) -> list[int]:
        """The formulas of a page that no fixer has written out to be read aloud."""
        return [
            eid
            for eid, elem in self.page_elements(page)
            if elem.get("type") == "formula" and not str(elem.get("actual_text") or "").strip()
        ]

    def outline(self) -> list[dict[str, Any]]:
        """The compiled file's headings, in the order spoken (zero-based pages)."""
        if self._outline_then is None or self._outline_then[0] is not self.readings:
            self._outline_then = self.readings, [
                {
                    "page": page,
                    "level": len(match[1]) if match[1] else int(match[3]),
                    "text": without_marks(match[2] or unescape(match[4])).strip(),
                }
                for page, reading in enumerate(self.readings)
                for match in _HEADING.finditer(spoken_for_review(reading))
            ]
        return list(self._outline_then[1])

    def bookmarks_are_the_headings(self) -> bool:
        headings = _as_bookmarks([h | {"page_index": h["page"]} for h in self.outline()])

        def listed(entries: list[dict[str, Any]]) -> list[tuple[str, int | None, int]]:
            return [
                (" ".join(spoken_for_review(str(b["title"])).split()), b["page"], b["level"])
                for b in entries
            ]

        return listed(headings) == listed(self.bookmarks)

    def _levels_the_file_changes(self) -> list[tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None, str]]:
        """The headings that come out at another level than the plan gives them,
        each with the element it is, or is in, its cell, and that level and why.
        The standard has no heading before the first level 1, and no skipped
        levels."""
        headings = placed_headings(
            e for e in sorted(self.elements, key=lambda e: int(e.get("page", 0)))
            if not e.get("continuation") and not self._is_hidden(e)
        )
        written = [dict(heading) for heading, _, _ in headings]
        _normalize_heading_hierarchy(written)
        above = {1: "no level 1 heading is read before it"}
        return [
            (
                heading, elem, cell,
                f"{out['level']}, because "
                + above.get(out["level"], f"the heading it comes under is level {out['level'] - 1}"),
            )
            for (heading, elem, cell), out in zip(headings, written, strict=True)
            if heading.get("level") != out["level"]
        ]

    def _held_among(self, edited: Sequence[dict[str, Any]]) -> list[str]:
        """The same for a fixer who has just given these elements or cells their levels."""
        return [
            (f"The heading at row {cell.get('row', 0)}, column {cell.get('col', 0)} of" if cell else "Element")
            + f" {elem['_id']} is level {why}. {TO_GO_DEEPER}"
            for _, elem, cell, why in (self._levels_the_file_changes() if edited else [])
            if any(one is (cell or elem) for one in edited)
        ]

    def other_languages_note(self) -> str:
        """How much of each page is marked as being in another language than the
        document's, for who has only small pictures of the pages."""
        found: dict[str, list[str]] = {}
        for page, reading in enumerate(self.readings):
            words = words_by_language(reading)
            total = sum(words.values())
            for language in sorted(filter(None, words)):
                of = "all" if words[language] == total else words[language]
                found.setdefault(language, []).append(f"page {page + 1} ({of} of its {total} words)")
        return "\n".join(f"- {language}: {', '.join(pages)}" for language, pages in found.items())

    def held_levels_note(self) -> str:
        """The headings that can be no deeper where they are heard, and why, for a reviewer."""
        return "\n".join(
            f'- "{said_for(heading)}" (page {int(elem.get("page", 0)) + 1}): level {why}'
            for heading, elem, _, why in self._levels_the_file_changes()
        )

    def _adopt_author_tags(self) -> None:
        """Start from what the author already tagged: header cells, heading
        levels and descriptions. A fixer can change any of it."""
        evidence = self.source.author_structure(self.input_pdf)
        if not evidence:
            return
        self.structure = apply_author_structure(self.structure, evidence)
        self._use_elements()
        for elem in self.elements:
            text = elem.get("author_alt") or elem.get("author_actual_text")
            if elem.get("type") == "figure" and text and not _is_weak_figure_alt_text(text):
                self.figure_overrides[elem["_id"]] = {"text": text, "decorative": False}

    def _adopt_table_headers(self, found: dict[int, list[dict[str, Any]]]) -> None:
        """Start from the headers the tagger's own draft gave each table. From
        here a table has the headers the plan says, or none."""
        by_id = self._by_id()
        for eid, headers in found.items():
            at = {(int(c.get("row", 0)), int(c.get("col", 0))): c for c in by_id[eid].get("cells") or []}
            for header in headers:
                if cell := at.get((header["row"], header["col"])):
                    cell |= header

    def _adopt_beyond_cells(self, found: dict[int, list[tuple[int, int, dict[str, float]]]]) -> None:
        """Know which words outside a cell's boxes are spoken as its, or they
        could be heard in it but not changed there."""
        by_id = self._by_id()
        for eid, letters in found.items():
            frame = self.frames()[int(by_id[eid].get("page", 0))]
            at = {(int(c.get("row", 0)), int(c.get("col", 0))): c for c in by_id[eid].get("cells") or []}
            for row, col, box in letters:
                if cell := at.get((row, col)):
                    cell.setdefault("beyond", []).append(frame.to_docling(box))

    def adopt_page_plans(self, plans: dict[int, list[int | dict[str, float]]]) -> None:
        """Start from the tagger's own draft: its reading order, and a paragraph
        for each line of text the layout step missed. From here the plan's order
        is the order spoken, so an edit is never overruled by the tagger."""
        with PdfiumText(self.input_pdf) as words:
            for elem in self.elements:
                # A table with no cells and no text in the file is a picture of one.
                if (
                    elem.get("type") == "table"
                    and not elem.get("cells")
                    and isinstance(elem.get("bbox"), dict)
                ):
                    page = int(elem.get("page", 0))
                    box = self.frames()[page].to_user_space(elem["bbox"])
                    if not words.in_boxes(page, [box]).strip():
                        self._set_type(elem, "figure")
                # Docling gives each part of a paragraph that runs over pages
                # the whole paragraph's text.
                elif elem.get("continued_ref"):
                    page = int(elem.get("page", 0))
                    own = words.in_boxes(
                        page, [self.frames()[page].to_user_space(box) for box in _boxes_of(elem)]
                    )
                    elem["text"] = own.strip() or elem.get("text")
                if elem.get("extra_bboxes") and elem.get("type") not in {"table", "figure", "artifact"}:
                    self.joined_pieces.add(elem["_id"])
            self._adopt_order(plans, words)
        self.revision += 1
        self.structure["plan_decided"] = True

    def _adopt_order(self, plans: dict[int, list[int | dict[str, float]]], words: PdfiumText) -> None:
        """Take on the order the tagger used on these pages, with an element
        for each paragraph it added for text no element held."""
        for page, plan in plans.items():
            current = dict(self.page_elements(page))
            ordered: list[dict[str, Any]] = []
            for entry in plan:
                if isinstance(entry, dict):
                    elem = {
                        "_id": self._new_id(),
                        "type": "paragraph",
                        "text": words.in_boxes(page, [entry]),
                        "page": page,
                        "bbox": self.frames()[page].to_docling(
                            {side: round(float(entry[side]), 2) for side in "lbrt"}
                        ),
                    }
                    self.missed_lines.add(elem["_id"])
                    ordered.append(elem)
                elif entry in current:
                    ordered.append(current.pop(entry))
            now = iter([*ordered, *current.values()])
            places = [i for i, e in enumerate(self.elements) if int(e.get("page", 0)) == page]
            start = places[0] if places else next(
                (i for i, e in enumerate(self.elements) if int(e.get("page", 0)) > page), len(self.elements)
            )
            others = [e for e in self.elements[start:] if int(e.get("page", 0)) != page]
            self.elements[start:] = [*now, *others]

    def _adopt_lines_left_over(
        self, plans: dict[int, list[int | dict[str, float]]], made: list[dict[str, Any]], made_from: dict[int, str]
    ) -> None:
        """An edit can leave words of the page in no element, and they are read
        as a paragraph of their own. Give each an element, for a fixer to see,
        on the pages that have not been edited since ``made``."""
        left_over = {page: plan for page, plan in plans.items() if any(isinstance(entry, dict) for entry in plan)}
        for page in list(left_over):
            then = [e["plan_id"] for e in made if int(e.get("page", 0)) == page]
            now = self.page_elements(page)
            if then != [eid for eid, _ in now] or any(made_from[eid] != _held_by(elem) for eid, elem in now):
                del left_over[page]
        if left_over:
            with PdfiumText(self.input_pdf) as words:
                self._adopt_order(left_over, words)

    def _by_id(self) -> dict[int, dict[str, Any]]:
        return {e["_id"]: e for e in self.elements}

    def page_elements(self, page: int) -> list[tuple[int, dict[str, Any]]]:
        return [(e["_id"], e) for e in self.elements.on(page)]

    def handle_get_document_map(self) -> dict[str, Any]:
        pc = self.page_count
        headings, figures, tables = [], [], []
        text_pages: dict[str, set[int]] = {}
        held = {id(heading): why for heading, _, _, why in self._levels_the_file_changes()}

        for e in self.elements:
            p = int(e.get("page", 0))
            t = str(e.get("type", ""))
            txt = str(e.get("text") or "").strip()
            for heading, _, cell in placed_headings([e]):
                headings.append(
                    {"id": e["_id"]}
                    | ({"row": cell.get("row", 0), "col": cell.get("col", 0)} if cell else {})
                    | {"page": p, "level": heading.get("level"), "text": said_for(heading)}
                    | ({"level_in_the_file": held[id(heading)]} if id(heading) in held else {})
                )
            if t == "figure":
                ov = self.figure_overrides.get(e["_id"], {})
                figures.append(
                    {
                        "id": e["_id"],
                        "page": p,
                        "alt_text": ov.get("text"),
                        "decorative": ov.get("decorative"),
                    }
                )
            elif t == "table":
                tables.append(
                    {"id": e["_id"], "page": p, "rows": e.get("num_rows"), "cols": e.get("num_cols")}
                )
            if txt and len(txt) <= 100:
                text_pages.setdefault(txt, set()).add(p)

        repeated = [
            {"text": txt, "page_count": len(pages), "sample_pages": sorted(pages)[:6]}
            for txt, pages in text_pages.items()
            if len(pages) >= 3
        ]
        repeated.sort(key=lambda r: -r["page_count"])

        return {
            "page_count": pc,
            "title": self.structure.get("title"),
            "language": self.structure.get("language"),
            "headings_count": len(headings),
            "headings": headings[:MAX_MAP_ITEMS],
            "figures_count": len(figures),
            "figures": figures[:MAX_MAP_ITEMS],
            "tables_count": len(tables),
            "tables": tables[:MAX_MAP_ITEMS],
            "repeated_texts_across_3plus_pages": repeated[:40],
        }

    def _page_size(self, page: int) -> tuple[float, float]:
        frame = self.frames()[page]
        width, height = frame.right - frame.left, frame.top - frame.bottom
        return (height, width) if frame.rotation % 180 else (width, height)

    def _box_shown(self, page: int, box: dict[str, float]) -> list[int]:
        """[left, top, right, bottom] from 0 to 1000, as a model sees the page."""
        width, height = self._page_size(page)
        return [
            round(1000 * box["l"] / width),
            round(1000 * (height - box["t"]) / height),
            round(1000 * box["r"] / width),
            round(1000 * (height - box["b"]) / height),
        ]

    def _parts(self, ref: Any) -> list[dict[str, Any]]:
        """The parts of text that runs over pages, in order."""
        parts = [e for e in self.elements if e.get("continued_ref") == ref]
        return sorted(parts, key=lambda e: int(e.get("page", 0)))

    def _join_overleaf(self, merged: dict[str, Any], elem: dict[str, Any]) -> None:
        """Give an element what another one joined to it has on other pages."""
        ref = elem.get("continued_ref")
        if not ref or ref == merged.get("continued_ref"):
            return
        if mine := merged.get("continued_ref"):
            for part in self._parts(ref):
                part["continued_ref"] = mine
            return
        merged["continued_ref"] = ref
        merged.update({key: True for key in ("starts_here", "ends_here") if elem.get(key)})

    def _join_to_page_before(self, elem: dict[str, Any], join: bool) -> str | None:
        """Make text the rest of the last text before its page, or no longer
        that, or say why it can't be."""
        eid, before = elem["_id"], self._parts_around(elem)[0]
        if not join:
            if before is None and not elem.get("page"):
                return f"element {eid} does not continue from the page before"
            self._as_before_joining(before, elem)
            elem["starts_here"] = True
            return None
        if error := self._no_text_to_join(elem):
            return error
        if before is not None and _are_one_text(before, elem):
            return None
        if (before := self._text_it_can_join(elem, -1)) is None:
            return f"The page before has no text for element {eid} to go on from."
        return self._join_text(before, elem)

    def _join_to_next_page(self, elem: dict[str, Any], join: bool) -> str | None:
        """Make the first text after its page the rest of this text, or no
        longer that, or say why it can't be."""
        eid, rest = elem["_id"], self._parts_around(elem)[1]
        page = int(elem.get("page", 0))
        if page == self.page_count - 1:
            return f"Page {page + 1} is the last page, so element {eid} ends where the file does."
        if not join:
            self._as_before_joining(elem, rest)
            elem["ends_here"] = True
            return None
        if error := self._no_text_to_join(elem):
            return error
        if rest is not None and _are_one_text(elem, rest):
            return None
        if (rest := self._text_it_can_join(elem, 1)) is None:
            return f"The next page has no text for element {eid} to go on to."
        return self._join_text(elem, rest)

    def _text_it_can_join(self, elem: dict[str, Any], step: int) -> dict[str, Any] | None:
        """The first text after an element's page (``step`` 1), or the last
        before it (-1), but for any said to begin, or end, where it is. A
        page with nothing else is passed over, as text can go on after a
        picture that fills a page."""
        parted = "starts_here" if step > 0 else "ends_here"
        page = int(elem.get("page", 0)) + step
        while 0 <= page < self.page_count:
            texts = [e for e in self._texts(page, LINK_TEXT_ELEMENT_TYPES - {"formula"}) if not e.get(parted)]
            if texts:
                kinds = self._joined_with(elem)
                return next((e for e in texts[::step] if e["type"] in kinds), None)
            page += step
        return None

    def _no_text_to_join(self, elem: dict[str, Any]) -> str | None:
        if elem.get("type") in LINK_TEXT_ELEMENT_TYPES - {"formula"}:
            return None
        return f"element {elem['_id']} is not text. Tables are joined over pages with update_table."

    def _joined_with(self, elem: dict[str, Any]) -> frozenset[str]:
        """The types text can be joined to over a page. Notes and captions are
        apart from the rest of a page, so each goes on from its own kind."""
        apart = {"note", "caption"}
        return frozenset({elem["type"]} if elem["type"] in apart else LINK_TEXT_ELEMENT_TYPES - {"formula"} - apart)

    def _texts(self, page: int, kinds: frozenset[str]) -> list[dict[str, Any]]:
        return [e for _, e in self.page_elements(page) if e.get("type") in kinds]

    def _parts_around(self, elem: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """The parts of the same text on the pages before and after, joined or not."""
        parts = self._parts(elem["continued_ref"]) if elem.get("continued_ref") else [elem]
        at = next(i for i, part in enumerate(parts) if part is elem)
        return parts[at - 1] if at else None, parts[at + 1] if at + 1 < len(parts) else None

    def _join_text(self, first: dict[str, Any], rest: dict[str, Any]) -> str | None:
        """Make one text of two on different pages, of the first one's type."""
        ref = first.get("continued_ref") or f"joined-{first['_id']}"
        parts = self._parts(rest["continued_ref"]) if rest.get("continued_ref") else [rest]
        parts = parts[next(i for i, part in enumerate(parts) if part is rest) :]
        own = self._parts(ref) or [first]
        after = own[next(i for i, part in enumerate(own) if part is first) + 1 :]
        if after and after[0] is not rest and _are_one_text(first, after[0]):
            return (
                f"Element {after[0]['_id']} is already the rest of that text. If it is not, set its "
                f"continued_from_page_before to false and join element {rest['_id']} in the same call."
            )
        for part in after:
            part["continued_ref"] = f"apart-{after[0]['_id']}"
        first["continued_ref"] = ref
        for part in parts:
            part.setdefault("before_joining", {key: part[key] for key in WHAT_IT_IS if key in part})
            part["continued_ref"] = ref
            self._set_type(part, first["type"])
            self._set_level(part, first.get("level") or first.get("list_level"))
        first.pop("ends_here", None)
        rest.pop("starts_here", None)
        return None

    def _as_before_joining(self, first: dict[str, Any] | None, rest: dict[str, Any] | None) -> None:
        """Make what was joined to a text what it was, as the two are parted."""
        if first is None or rest is None or not _are_one_text(first, rest):
            return
        parts = self._parts(rest["continued_ref"]) if rest.get("continued_ref") else [rest]
        for part in parts[next(i for i, part in enumerate(parts) if part is rest) :]:
            self._part_from_here(part)

    @staticmethod
    def _part_from_here(part: dict[str, Any]) -> None:
        if was := part.pop("before_joining", None):
            for key in WHAT_IT_IS:
                part.pop(key, None)
            part.update(was)

    def _joins(self, elem: dict[str, Any]) -> dict[str, bool]:
        """Which neighboring pages hold more of this element."""
        page = int(elem.get("page", 0))
        if elem.get("type") == "table":
            frames = self.frames()
            before, after = (
                any(table is elem for table in self._tables_over_break(number, frames))
                for number in (page, page + 1)
            )
        else:
            first, rest = self._parts_around(elem)
            before = first is not None and _are_one_text(first, elem)
            after = rest is not None and _are_one_text(elem, rest)
        return {
            key: True
            for key, joined in (("continued_from_page_before", before), ("continues_on_next_page", after))
            if joined
        }

    def _tables_over_break(self, page: int, frames: list[PageFrame]) -> tuple[dict[str, Any], ...]:
        """The two parts of a table that goes on from the page before this one."""
        if not 0 < page < self.page_count:
            return ()
        before, here = ([e for _, e in self.page_elements(n)] for n in (page - 1, page))
        return tables_in_line(before, here, (frames[page - 1], frames[page])) or ()

    def _tables(self, page: int) -> list[dict[str, Any]]:
        return [e for _, e in self.page_elements(page) if e.get("type") == "table"]

    def _table_after(self, table: dict[str, Any]) -> dict[str, Any] | None:
        """The table on the next page that this one can go on in: the first in as many columns, or the first."""
        after = self._tables(int(table.get("page", 0)) + 1)
        return next((e for e in after if e.get("num_cols") == table.get("num_cols")), after[0] if after else None)

    def _in_lists(self, page: int) -> list[dict[str, Any]]:
        """What is heard on a page and the one before it, with the lists the tagger will make of it."""
        around = [dict(e) for near in (page - 1, page) for _, e in self.page_elements(near)]
        silent = {
            e["figure_index"]
            for e in around
            if e.get("type") == "figure" and self.figure_overrides.get(e["_id"], {}).get("decorative")
        }
        group_lists_in_order(around, silent)
        return [e for e in around if not (e.get("type") == "artifact" or e.get("figure_index", -1) in silent)]

    def _begin_lists(self, page: int) -> set[int]:
        """The items on a page that a list begins with, as the tagger will have it."""
        return {
            e["_id"]
            for e in self._in_lists(page)
            if int(e.get("page", 0)) == page and e.get("type") == "list_item" and e.get("begins_list")
        }

    def _list_levels_the_file_changes(self, page: int) -> dict[int, str]:
        """The list items on a page that come out less deep than the plan has
        them, and what was given a level to go in an item and is in none, each
        with why."""
        found: dict[int, str] = {}
        inside: dict[str, str | None] = {}
        # What each list begins with and after, and the last item above that.
        opened: dict[str, tuple[int, dict[str, Any] | None, dict[str, Any] | None]] = {}
        before = above = None
        for elem in self._in_lists(page):
            level = int(elem.get("list_level") or 0)
            if elem.get("type") == "list_item":
                name = elem["list_group_ref"]
                inside[name] = elem["parent_list_group_ref"]
                first, ended_by, last = opened.setdefault(name, (elem["_id"], before, above))
                depth, around = 1, inside[name]
                while around is not None:
                    depth, around = depth + 1, inside.get(around)
                if depth < level:
                    why = "no item it could be inside is heard before it"
                    if first != elem["_id"]:
                        why = f"its list, which begins with element {first}, is"
                    elif depth > 1:
                        why = f"the item it is inside is level {depth - 1}"
                    elif last is not None and ended_by is not None and ended_by["type"] != "list_item":
                        why = f"element {ended_by['_id']}, a {ended_by['type']} that is part of no list item, ends the list above it"
                        if ended_by["type"] in GO_IN_LIST_ITEMS:
                            why += (
                                f". Set to level {last.get('list_level') or 1}, element {ended_by['_id']} goes in the "
                                "item above it, and the list goes on"
                            )
                    found[elem["_id"]] = f"{depth}, because {why}"
                above = elem
            elif level and elem.get("type") in GO_IN_LIST_ITEMS and not elem.get("in_list_item_of"):
                found[elem["_id"]] = f"part of no list item, because no list of level {level} is open there" + (
                    f". The item above it is level {above.get('list_level') or 1}" if above is not None else ""
                )
            before = elem if not elem.get("in_list_item_of") else before
        return {eid: why for eid, why in found.items() if eid in {i for i, _ in self.page_elements(page)}}

    def _heard_before(self, elem: dict[str, Any]) -> dict[str, Any] | None:
        """What is heard just before an element, on its page or the one before."""
        page, before = int(elem.get("page", 0)), None
        for near in (page - 1, page):
            for _, other in self.page_elements(near):
                if other is elem:
                    return before
                before = before if self._is_hidden(other) else other
        return before

    def layout_guesses(self, page: int) -> tuple[list[int], list[int]]:
        """The lines a page's layout missed and the pieces it joined, by
        element, to ask about once."""
        ids = [eid for eid, _ in self.page_elements(page)]
        missed, joined = ([i for i in ids if i in guessed] for guessed in (self.missed_lines, self.joined_pieces))
        self.missed_lines.difference_update(missed)
        self.joined_pieces.difference_update(joined)
        return missed, joined

    def serialize_page_elements(self, page: int) -> list[dict[str, Any]]:
        items = []
        same_on_pages = self._same_on_pages(page)
        begin_lists = self._begin_lists(page)
        held: dict[int, list[dict[str, Any]]] = defaultdict(list)
        for heading, elem, cell, why in self._levels_the_file_changes():
            at = {"row": cell.get("row", 0), "col": cell.get("col", 0), "level": heading.get("level")} if cell else {}
            held[elem["_id"]].append(at | {"level_in_the_file": why})
        for eid, why in self._list_levels_the_file_changes(page).items():
            held[eid].append({"level_in_the_file": why})
        for eid, elem in self.page_elements(page):
            ov = self.figure_overrides.get(eid, {})
            entry: dict[str, Any] = {"id": eid, "type": elem.get("type")}
            if level := elem.get("level") or elem.get("list_level"):
                entry["level"] = level
            if eid in begin_lists:
                entry["begins_list"] = True
            entry["text"] = spoken_for_review(str(elem.get("text") or "")[:400])
            if isinstance(elem.get("bbox"), dict):
                entry["box"] = self._box_shown(page, elem["bbox"])
            if elem.get("extra_bboxes"):
                entry["more_boxes"] = [self._box_shown(page, b) for b in elem["extra_bboxes"]]
            if eid in same_on_pages:
                entry["same_on_pages"] = same_on_pages[eid]
            for key in ("actual_text", "lang", "caption"):
                if elem.get(key):
                    entry[key] = elem[key]
            if replaced := _replaced_words(elem):
                entry["replaced_words"] = replaced
            entry |= self._joins(elem)
            if elem.get("type") == "figure":
                entry["alt_text"] = ov.get("text")
                entry["decorative"] = ov.get("decorative")
                if elem.get("text_in_description"):
                    entry["text_in_description"] = True
                if inside := self._lines_inside(eid):
                    entry["text_inside"] = _by_row(inside)
                if eid in self.read_as_text:
                    entry["note"] = (
                        "This is real text in a plain box, so its text is spoken and its "
                        "description is not used. Keep the text in it spoken, give its lines their "
                        "own elements with add_element, or set text_in_description if the "
                        "description should be heard instead."
                    )
            if elem.get("type") == "table":
                entry["num_rows"] = elem.get("num_rows")
                entry["num_cols"] = elem.get("num_cols")
                if eid in held:
                    entry["headings_in_cells"] = held[eid]
            elif eid in held:
                entry |= held[eid][0]
            items.append(entry)
        return items

    async def divided_cells(self, page: int) -> dict[int, list[dict[str, Any]]]:
        """The cells of each table on a page that the page draws an upright line
        through, with the words on each side of it."""
        tables = [elem for _, elem in self.page_elements(page) if elem.get("type") == "table"]
        if not tables:
            return {}
        frame = self.frames()[page]
        if page not in self._drawn_on:
            self._drawn_on[page] = (
                await to_thread(_upright_lines_sync, self.input_pdf, page, frame),
                _ByHeight(await to_thread(_glyphs_sync, self.input_pdf, page, frame)),
            )
        lines, letters = self._drawn_on[page]
        divided = {
            table["_id"]: [
                {"row": cell.get("row", 0), "col": cell.get("col", 0), "words": [part[:60] for part in parts]}
                for cell in table.get("cells") or []
                for parts in divided_by_lines(letters.in_cell(cell), lines)
            ]
            for table in tables
        }
        return {eid: cells for eid, cells in divided.items() if cells}

    async def divided_note(self, page: int) -> str:
        """The same, for a reviewer."""
        return "\n".join(
            "- " + " | ".join(f'"{part}"' for part in cell["words"])
            for cells in (await self.divided_cells(page)).values()
            for cell in cells
        )

    def second_header_note(self, page: int) -> str:
        """The header row of a table that goes on here, for a reviewer, when
        it isn't the one the table began with."""
        found = [self._read_twice(e) for _, e in self.page_elements(page) if e.get("type") == "table"]
        return "\n".join(
            f"- {' | '.join(rows['after_the_break'])}\n  The table began with: {' | '.join(rows['where_the_table_begins'])}"
            for rows in (item.get("header_rows") for item in found)
            if rows
        )

    async def page_view(self, page: int) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """A page's elements, and its picture with each one, and each form field, boxed and numbered."""
        elements = self.serialize_page_elements(page)
        by_id = self._by_id()
        divided = await self.divided_cells(page)
        for item in elements:
            if item["id"] in divided:
                item["line_drawn_between"] = divided[item["id"]]
            if item["type"] == "table":
                item |= self._read_twice(by_id[item["id"]])
            box = by_id[item["id"]].get("bbox")
            if item["type"] == "figure" and isinstance(box, dict):
                urls = await to_thread(_decode_figure_qr_urls_sync, self.input_pdf, page, box)
                if urls:
                    item["qr_urls"] = urls
        uri = await to_thread(
            _render_page_image_sync, self.input_pdf, page, self.page_elements(page), self._boxes_of_fields(page)
        )
        return elements, {"type": "image_url", "image_url": {"url": uri}}

    async def handle_inspect_pages(
        self, pages: list[int]
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        shown, images = [], []
        for page in [p for p in pages if isinstance(p, int) and 0 <= p < self.page_count][:4]:
            elements, image = await self.page_view(page)
            shown.append({"page": page, "elements": elements})
            images += [{"type": "text", "text": f"Page {page + 1}:"}, image]
        return {"pages": shown}, images

    async def handle_look_across_pages(
        self, first: int, last: int
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        pages = [p for p in range(first, last + 1) if 0 <= p < self.page_count][:MAX_PAGES_ACROSS]
        if not pages:
            return {"ok": False, "error": f"The pages are 1 to {self.page_count}."}, []
        images = [
            {"type": "image_url", "image_url": {"url": picture}}
            for _, picture in await self.pages_together(pages)
        ]
        return {"ok": True, "pages_shown": [pages[0], pages[-1]]}, images

    async def handle_zoom(
        self, elem_id: int | None, page: int | None, box: list[float] | None
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """An element, or any part of a page, drawn large."""
        if elem_id is not None:
            elem = self._by_id().get(elem_id)
            if not elem or not isinstance(elem.get("bbox"), dict):
                return {"ok": False, "error": f"Element {elem_id} not found or has no box"}, []
            page, part, name = int(elem.get("page", 0)), elem["bbox"], f"Element {elem_id}"
        elif page is None:
            return {"ok": False, "error": "`page` is missing."}, []
        else:
            found = self._part_of_page(page, box or [0, 0, 1000, 1000])
            if isinstance(found, str):
                return {"ok": False, "error": found}, []
            part, name = found, f"Part {[round(side) for side in box]}" if box else "All"
        padding = 24 if elem_id is not None else 0
        uri = await to_thread(_render_part_sync, self.input_pdf, page, part, padding)
        return {"ok": True, "page": page}, [
            {"type": "text", "text": f"{name} of page {page + 1}, enlarged:"},
            {"type": "image_url", "image_url": {"url": uri}},
        ]

    async def close_up(self, page: int, quote: str) -> list[dict[str, Any]]:
        """The quoted words enlarged, and the letters the file has there."""
        found = await to_thread(letters_at, self.input_pdf, page, without_marks(quote))
        if found is None:
            return []
        uri = await to_thread(
            _render_part_sync, self.input_pdf, page, self.frames()[page].to_docling(found.box)
        )
        letters = spoken_for_review(found.text)
        if found.hidden:
            note = (
                "The file has these letters there, hidden behind a picture. They may be a computer's "
                f"reading of the picture, so go by the close-up, letter by letter:\n{letters}"
            )
        else:
            note = (
                "The letters the file itself has there, which are what the author typed, misspelled "
                f"or not, even if the picture seems to say something else:\n{letters}\n"
                "What can still be spoken wrong is a symbol the file garbles, and a hyphen or a space."
            )
        return [
            {"type": "text", "text": "Those words, close up:"},
            {"type": "image_url", "image_url": {"url": uri}},
            {"type": "text", "text": note},
        ]

    def handle_set_metadata(self, title: str | None, language: str | None) -> dict[str, Any]:
        if title is not None and title.strip():
            self.structure["title"] = title.strip()
            self.structure["title_decided"] = title.strip()
            self.edits_count += 1
            self.revision += 1
        if language is not None and language.strip():
            self.structure["language"] = language.strip()
            self.edits_count += 1
            self.revision += 1
        return {
            "ok": True,
            "title": self.structure.get("title"),
            "language": self.structure.get("language"),
        }

    def handle_reorder_page(self, page: int, element_ids: list[int]) -> dict[str, Any]:
        """Put a page's elements in this order. An element left out stays after
        the one it already follows, so a forgotten artifact loses nothing."""
        current = dict(self.page_elements(page))
        wanted = list(dict.fromkeys(i for i in element_ids if i in current))
        if not wanted:
            return {"ok": False, "error": f"None of those ids are on page {page + 1}"}
        missing = [i for i in current if i not in wanted]
        before = list(current)
        for eid in missing:
            index = before.index(eid)
            at = wanted.index(before[index - 1]) + 1 if index and before[index - 1] in wanted else 0
            wanted.insert(at, eid)
        it = iter([current[eid] for eid in wanted])
        self.elements[:] = [next(it) if int(e.get("page", 0)) == page else e for e in self.elements]
        self._touched(page)
        result = {"ok": True, "page": page, "order": wanted, "kept_in_place": missing}
        if begun := [i for i in wanted if "continued_from_page_before" in self._joins(current[i])]:
            result["heard_with_the_page_before"] = begun
        return result

    def handle_update_elements(self, edits: list[dict[str, Any]]) -> dict[str, Any]:
        id_map = self._by_id()
        applied = 0
        errors = []
        joined: list[dict[str, Any]] = []
        leveled: list[int] = []
        go_on: list[dict[str, Any]] = []
        items: list[dict[str, Any]] = []
        described: list[dict[str, Any]] = []
        its_own: list[int] = []
        reread: dict[str, Any] = {}
        # What is parted from a text makes room for what is joined to it.
        joins = ("continued_from_page_before", "continues_on_next_page")
        for ed in sorted(edits, key=lambda ed: all(ed.get(key) is not False for key in joins)):
            eid = ed.get("id")
            if eid not in id_map:
                errors.append(f"unknown id {eid}")
                continue
            elem = id_map[eid]
            self.edited_pages.add(int(elem.get("page", 0)))
            if silent := str(ed.get("silent_because") or "").strip():
                if ed.get("type") not in (None, "artifact"):
                    errors.append(
                        f"element {eid} can't be a {ed['type']}, which is spoken, and silent too: give its type, or "
                        "silent_because"
                    )
                    continue
                ed = ed | {"type": "artifact"}
            if "type" in ed and ed["type"] in VALID_TYPES:
                if error := self._cannot_be(elem, ed["type"], str(ed.get("actual_text") or "").strip()):
                    errors.append(error)
                    continue
                elem.pop("before_joining", None)
                self._set_type(elem, ed["type"])
                items += [elem] if ed["type"] == "list_item" else []
                applied += 1
            if elem.get("type") != "artifact":
                elem.pop("silent_because", None)
            elif silent:
                elem["silent_because"] = silent
            if "level" in ed and isinstance(ed["level"], int) and 1 <= ed["level"] <= 6:
                if not self._set_level(elem, ed["level"]):
                    errors.append(f"element {eid} can have no level")
                    continue
                leveled.append(eid)
                applied += 1
            if ed.get("begins_list") is not None:
                if elem.get("type") != "list_item":
                    errors.append(f"element {eid} is not a list item, so no list can begin with it")
                else:
                    elem["begins_list"] = bool(ed["begins_list"])
                    items.append(elem)
                    go_on += [] if ed["begins_list"] else [elem]
                    applied += 1
            failed = False
            for key, join in (
                ("continued_from_page_before", self._join_to_page_before),
                ("continues_on_next_page", self._join_to_next_page),
            ):
                if ed.get(key) is None:
                    continue
                if error := join(elem, bool(ed[key])):
                    errors.append(error)
                    failed = True
                    continue
                if ed[key]:
                    before, after = self._parts_around(elem)
                    first, rest = (before, elem) if key == "continued_from_page_before" else (elem, after)
                    made = {
                        "id": eid, "joined_to": (rest if first is elem else first)["_id"],
                        "page_ends": _words_of(first)[-80:], "next_page_begins": _words_of(rest)[:80],
                    }
                    begun, goes_on = (int(part.get("page", 0)) for part in (first, rest))
                    if goes_on - begun > 1:
                        made["passed_over_pages"] = [page + 1 for page in range(begun + 1, goes_on)]
                    if rest["_id"] in self._bulleted or _begins_with_a_mark(_words_of(rest)):
                        made["is_a_new_item"] = NEW_ITEM.format(id=rest["_id"])
                    joined.append(made)
                applied += 1
            if failed:
                continue
            if ("alt_text" in ed or "decorative" in ed) and elem.get("type") != "figure":
                errors.append(f"element {eid} is not a figure")
            elif "alt_text" in ed or "decorative" in ed:
                ov = self.figure_overrides.setdefault(eid, {})
                elem.pop("author_alt", None)
                elem.pop("author_actual_text", None)
                if "alt_text" in ed:
                    ov["text"] = str(ed["alt_text"] or "").strip()
                    ov["decorative"] = False
                if ed.get("decorative") is True:
                    ov["decorative"] = True
                    ov["text"] = ""
                elif ed.get("decorative") is False:
                    ov["decorative"] = False
                applied += 1
            if "text_in_description" in ed:
                if elem.get("type") != "figure":
                    errors.append(f"element {eid} is not a figure")
                else:
                    elem["text_in_description"] = bool(ed["text_in_description"])
                    described += [elem] if ed["text_in_description"] and not self._is_hidden(elem) else []
                    applied += 1
            if "actual_text" in ed and elem.get("type") == "figure":
                errors.append(
                    f"element {eid} is a figure: what it says is its alt_text. To stop the text "
                    "inside it being spoken as well, set text_in_description."
                )
            elif (own := str(ed.get("actual_text") or "").strip()) and self._are_its_own(elem, own):
                self._say_instead(elem, own)
                its_own += [] if self._was_recognized(elem) else [eid]
                applied += 1
            elif "actual_text" in ed:
                txt = str(ed["actual_text"] or "").strip()
                if txt and (held := self._links_cut_off_by_replacing(elem)):
                    # An element's /ActualText stands for everything inside it,
                    # so its links would be left with no words of their own.
                    errors.append(
                        f"Element {eid} holds links {', '.join(map(str, held))} on page "
                        f"{int(elem.get('page', 0)) + 1}, which speak its words, and actual_text would "
                        "leave them none, so this was not applied. To change only the words that "
                        "are wrong, use replace_words."
                    )
                    continue
                if txt and (cut := _marks_cut_off(elem)):
                    errors.append(f"Element {eid} {cut}")
                    continue
                if txt and (question := self._question(f"Element {eid}", elem, elem, txt)):
                    errors.append(question)
                    continue
                if txt and (among := _fields_among(self.heard.get(eid, ""))):
                    errors.append(f"Element {eid} {FIELDS_CUT_OFF.format(fields=', '.join(among))}")
                    continue
                if txt:
                    if self._was_recognized(elem) and (
                        changes := _changed_words(str(elem.get("actual_text") or elem.get("text") or ""), txt)
                    ):
                        reread[str(eid)] = changes[:60]
                    elem["actual_text"] = txt
                    if eid in self.wordless:
                        # What is drawn there is then what holds the words.
                        elem |= {"drawn_words": True, "text": txt}
                else:
                    elem.pop("actual_text", None)
                applied += 1
            if "lang" in ed:
                lg = str(ed["lang"] or "").strip()
                if lg:
                    elem["lang"] = lg
                else:
                    elem.pop("lang", None)
                applied += 1
        # Judged last, as another of these edits may have changed what is before it.
        for elem in {elem["_id"]: elem for elem in items}.values():
            first = self._parts_around(elem)[0] if "continued_from_page_before" in self._joins(elem) else None
            if first is not None and first["type"] != "list_item":
                self._set_type(elem, first["type"])
                errors.append(
                    f"element {elem['_id']} is heard as the rest of element {first['_id']}, a {first['type']} on "
                    "the page before, so it can't be a list item of its own. If it is not the rest of that, "
                    "set continued_from_page_before to false"
                )
        for elem in go_on:
            if elem["_id"] in self._begin_lists(int(elem.get("page", 0))):
                before = self._heard_before(elem)
                errors.append(
                    f"a list begins with element {elem['_id']} whatever this says: "
                    + (
                        f"element {before['_id']}, heard just before it on page {int(before.get('page', 0)) + 1}, is a "
                        f"{before['type']} that is part of no list item, and that ends a list"
                        if before is not None and before.get("type") != "list_item"
                        else "what is heard just before it is in no "
                        f"list of level {elem.get('list_level')} that it could go on in"
                    )
                )
        if applied:
            self.edits_count += applied
            self.revision += 1
        unheard = [told for elem in described if (told := self._left_out_of_description(elem))]
        hushed = {ed["id"] for ed in edits if ed.get("decorative") or ed.get("text_in_description")} & set(id_map)
        heard = [
            told
            for elem in (id_map[eid] for eid in sorted(hushed))
            if elem.get("type") == "figure" and self._is_hidden(elem) and (told := self._still_heard(elem))
        ]
        held = self._held_among([id_map[eid] for eid in leveled])
        held += [
            f"Element {eid} is {'level ' if why[0].isdigit() else ''}{why}."
            for page in sorted({int(id_map[eid].get("page", 0)) for eid in leveled})
            for eid, why in self._list_levels_the_file_changes(page).items()
            if eid in leveled
        ]
        return {"ok": not errors, "applied": applied, "errors": errors} | (
            {"joined": joined} if joined else {}
        ) | ({"no_longer_heard": unheard} if unheard else {}) | ({"still_heard": heard} if heard else {}) | ({"level_in_the_file": held} if held else {}) | (
            {"changed_words": reread | {"check": "Each should be what the picture shows, misspellings included."}}
            if reread
            else {}
        ) | ({"nothing_replaced": {"elements": its_own, "why": ITS_OWN_WORDS}} if its_own else {})

    def _why_not_replaced(self, table: dict[str, Any], cell: dict[str, Any], words: str) -> str | None:
        """Why these words can't be spoken in place of all a cell's, or not yet."""
        row, col = cell.get("row", 0), cell.get("col", 0)
        at = f"The cell at row {row}, column {col} of {table['_id']}"
        if cut := _marks_cut_off(cell):
            return f"{at} {cut}"
        if question := self._question(at, table, cell, words):
            return question
        if among := _fields_among(self.heard_in_cells.get((table["_id"], row, col), "")):
            return f"{at} {FIELDS_CUT_OFF.format(fields=', '.join(among))}"
        return None

    def _say_as_written(self, table: dict[str, Any], cell: dict[str, Any], written: Cell) -> str | None:
        """Have a cell whose words were read from a picture say what a model that
        sees the picture wrote for it, or say why it doesn't, or not yet."""
        if not written.is_recognized or not written.text:
            return None
        if not (corrections := written.corrections):
            cell.pop("actual_text", None)
            return None
        at = f"The cell at row {cell.get('row', 0)}, column {cell.get('col', 0)} of {table['_id']}"
        if any(written.items):
            return self._say_pieces_as_written(at, table, cell, written)
        words = corrections[None].written
        if written.fields:
            return f"{at} {FIELDS_CUT_OFF.format(fields=', '.join(f'field {number}' for number in written.fields))}"
        if cut := _marks_cut_off(cell):
            return f"{at} {cut}"
        if question := self._question(at, cell | {"page": table.get("page", 0)}, cell, words):
            return question
        cell["actual_text"] = words
        return None

    def _say_pieces_as_written(
        self, at: str, table: dict[str, Any], cell: dict[str, Any], written: Cell
    ) -> str | None:
        """The same for a cell of several paragraphs, list items or headings: each
        says its own words, as replace_words has a part of a cell do."""
        if cut := _marks_cut_off(cell):
            return f"{at} {cut}"
        given = []
        for made in written.corrections.values():
            piece = f'"{_clipped(made.read, 80)}" in {at[0].lower()}{at[1:]}'
            if question := self._question(piece, cell | {"page": table.get("page", 0)}, {"text": made.read}, made.written):
                return question
            own = [glyph for line in made.lines for glyph in line]
            others = (glyph for glyph in written.glyphs if not any(glyph is one for one in own))
            given.append(
                {"words": made.read, "spoken": made.written, "silent": False, "boxes": made.boxes}
                | letters_apart(own, made.boxes, others)
            )
        cell["passages"] = [
            passage
            for passage in cell.get("passages") or []
            if not (is_replaced(passage) and any(mostly_in(passage, new) for new in given))
        ] + given
        return None

    def _say_all_as_written(self, made: list[tuple[dict[str, Any], dict[str, Any], Cell]]) -> dict[str, Any]:
        """The same for every cell of the tables just made, each given with its
        table and what was written, and what to tell the model about it."""
        changed: list[dict[str, Any]] = []
        not_yet: list[str] = []
        for table, cell, written in made:
            if why_not := self._say_as_written(table, cell, written):
                not_yet.append(why_not)
            elif changes := [
                change
                for made in written.corrections.values()
                if _squeezed(made.written) != _squeezed(made.read)
                for change in _changed_words(made.read, made.written)
            ]:
                changed.append({"id": table["_id"], "row": cell["row"], "col": cell["col"], "changes": changes})
        said: dict[str, Any] = {}
        if changed:
            said["changed_words"] = {
                "cells": changed[:60],
                "check": "Text recognition read these otherwise. Each should be what the picture shows, misspellings "
                "included.",
            }
        if not_yet:
            said["not_said_yet"] = {
                "cells": not_yet[:60],
                "why": "The table is made, and these cells say the words they had. Answer for each with update_cells "
                "and its actual_text, or its html if it has several paragraphs or items; the table needs no writing again.",
            }
        return said

    def _say_unread(self, page: int, place: dict[str, float] | None, cell: dict[str, Any], words: str) -> bool:
        """Have a cell of a scanned table say words that text recognition did
        not find, for what the picture shows in its place. Returns whether it does."""
        box = place and self._drawn_around(page, place)
        if not isinstance(box, dict):
            return False
        cell["text"], cell["drawn"] = words, [{"text": words, "bbox": box, "unread": True}]
        _set_boxes(cell, [box])
        return True

    def _are_its_own(self, owner: dict[str, Any], words: str) -> bool:
        """Whether an element or a cell says these words by itself. In their own
        place they would change nothing but be spoken as one piece. The file's
        own text is heard without its line ends, so words given with some are
        not the same."""
        return (
            "\n" not in words.strip()
            and " ".join(words.split()) == " ".join(_words_of(owner).split())
            and owner.get("_id") not in self.wordless
            and not owner.get("drawn_words")
            and not owner.get("drawn")
            and owner.get("type") != "formula"
            and not any(map(is_replaced, owner.get("passages") or []))
        )

    def _say_instead(self, elem: dict[str, Any], words: str) -> None:
        """Have these words spoken in place of all an element's own, unless they are its own."""
        if self._are_its_own(elem, words):
            self._as_printed.add(elem["_id"])
            elem.pop("actual_text", None)
        else:
            elem["actual_text"] = words

    def _link_holding(self, page: int, char: CharBox) -> int | None:
        """The link, by index, that holds the middle of a character in user
        space, as a link holds the words whose middles it holds (see
        tagger_ownership._give_links_their_words)."""
        x, y = (char[0] + char[2]) / 2, (char[1] + char[3]) / 2
        for link in self.annotations[page].get("links", []) if page < len(self.annotations) else []:
            rect = link.get("rect") or []
            if len(rect) == 4 and not link.get("hidden"):
                left, bottom, right, top = min(rect[0], rect[2]), min(rect[1], rect[3]), max(rect[0], rect[2]), max(rect[1], rect[3])
                if left <= x <= right and bottom <= y <= top:
                    return int(link["index"])
        return None

    def _links_cut_off_by_replacing(self, elem: dict[str, Any]) -> list[int]:
        """The links that replacing all of an element's words would leave with
        none of their own. A link that is the whole element speaks the
        replacement itself (tagger_structure.add_link_annotation)."""
        held = self._links_speaking_in(elem)
        if len(held) == 1:
            page = int(elem.get("page", 0))
            [link] = [entry for entry in self.annotations[page]["links"] if entry["index"] == held[0]]
            own = _squeezed(str(elem.get("text") or ""))
            if len(_squeezed(str(link.get("words") or ""))) >= WHOLE_LINK_SHARE * len(own):
                return []
        return held

    def _links_speaking_in(self, elem: dict[str, Any]) -> list[int]:
        """The links on an element's page, by index, that the file as last made
        speaks inside it."""
        page = int(elem.get("page", 0))
        if page >= len(self.annotations):
            return []
        return [
            link["index"]
            for link in self.annotations[page].get("links", [])
            if link.get("own_words") and not link.get("hidden") and link.get("in_element") == elem["_id"]
        ]

    def handle_bulk_update(self, flt: dict[str, Any], updates: dict[str, Any]) -> dict[str, Any]:
        if not any(str(flt.get(key) or "").strip() for key in ("type", "text_exact", "text_contains")):
            return {
                "ok": False,
                "error": "Nothing was changed, because that filter takes in everything on its pages. Say which "
                "elements you mean by their type, their words, or both.",
            }
        matched_ids = []
        for e in self.elements:
            p = int(e.get("page", 0))
            if "min_page" in flt and p < int(flt["min_page"]):
                continue
            if "max_page" in flt and p > int(flt["max_page"]):
                continue
            if "type" in flt and e.get("type") != flt["type"]:
                continue
            txt = str(e.get("text") or "").strip()
            if "text_exact" in flt and txt != str(flt["text_exact"]).strip():
                continue
            if "text_contains" in flt and str(flt["text_contains"]).lower() not in txt.lower():
                continue
            matched_ids.append(e["_id"])
        res = self.handle_update_elements([{"id": eid, **updates} for eid in matched_ids])
        res["matched_count"] = len(matched_ids)
        return res

    def handle_update_table(
        self,
        elem_id: int,
        header_rows: int | None = None,
        header_cols: int | None = None,
        is_layout_table: bool | None = None,
        continued_from_page_before: bool | None = None,
        row_continued_from_page_before: bool | None = None,
        continues_on_next_page: bool | None = None,
        row_continues_on_next_page: bool | None = None,
    ) -> dict[str, Any]:
        elem = self._by_id().get(elem_id)
        if not elem or elem.get("type") != "table":
            return {"ok": False, "error": f"Element {elem_id} is not a table"}
        breaks = [
            (side, rest, True if row else table, row)
            for side, rest, table, row in (
                ("page_before", elem, continued_from_page_before, row_continued_from_page_before),
                ("next_page", self._table_after(elem), continues_on_next_page, row_continues_on_next_page),
            )
            # A table that is said not to go on needs none to go on to.
            if (table or row if rest is None else not table is row is None)
        ]
        for side, rest, _, _ in breaks:
            if rest is None:
                return {"ok": False, "error": "The next page has no table for it to go on to."}
            last = table_continued_in(rest, self._tables(int(elem.get("page", 0)))) if side == "next_page" else None
            if last not in (None, elem):
                return {
                    "ok": False,
                    "error": f"Table {last['_id']} on this page has as many columns as table {rest['_id']} on "
                    f"the next, so that is the one that can go on there. {IN_THE_SAME_COLUMNS}",
                }
        if continued_from_page_before and not elem.get("page"):
            return {"ok": False, "error": "This is the first page, so there is no table before it."}
        for _, rest, table, row in breaks:
            if table is not None:
                rest["continues"] = table
            if row is not None or not rest.get("continues"):
                rest["row_continues"] = bool(row)
        updated = 0
        if not (header_rows is header_cols is is_layout_table is None):
            elem["table_decided"] = True
            _fill_grid(elem)
        for cell in elem.get("cells") or []:
            if header_rows is not None or header_cols is not None or is_layout_table:
                cell.pop("author_header", None)
                cell.pop("author_scope", None)
        if is_layout_table is True:
            for cell in elem.get("cells") or []:
                cell["column_header"] = False
                cell["row_header"] = False
                cell["is_header"] = False
                updated += 1
            elem["table_llm_decisions"] = [{"resolved_kind": "layout_grid"}]
        else:
            if is_layout_table is False:
                elem.pop("table_llm_decisions", None)
            for cell in elem.get("cells") or []:
                r = int(cell.get("row", 0))
                c = int(cell.get("col", 0))
                if header_rows is not None:
                    cell["column_header"] = r < header_rows
                    updated += 1
                if header_cols is not None:
                    cell["row_header"] = c < header_cols
                    cell["header_given"] = self.revision + 1
                    updated += 1
                if header_rows is not None or header_cols is not None:
                    cell["is_header"] = bool(cell.get("column_header") or cell.get("row_header"))
        self.edits_count += 1
        self.edited_pages.add(int(elem.get("page", 0)))
        self.revision += 1
        done = {"ok": True, "id": elem_id, "cells_updated": updated, "is_layout_table": bool(is_layout_table)}
        for side, rest, table, _ in breaks:
            if not table or rest is None:
                continue
            page = int(rest.get("page", 0))
            if not (begun := table_continued_in(rest, before := self._tables(page - 1))):
                # It does as soon as that page allows it, since another fixer may be changing it.
                table_there = elem if side == "next_page" else before[-1] if before else None
                done |= {
                    "ok": False,
                    "error": f"Not joined yet. Table {table_there['_id']} on page {page} has "
                    f"{table_there.get('num_cols')} columns and table {rest['_id']} on page {page + 1} has "
                    f"{rest.get('num_cols')}. {IN_THE_SAME_COLUMNS}"
                    if table_there
                    else f"Page {page} has no table.",
                }
                continue
            # So that whoever sees one of the two pages can tell whether a row was cut.
            last, first = _row_texts(begun, -1), _row_texts(rest, 0)
            done[f"joined_to_{side}"] = (
                {"cells_heard_as_one": [
                    f"{last.get(col, '')[-60:]} + {first.get(col, '')[:60]}" for col in sorted({*last, *first})
                ]}
                if rest.get("row_continues")
                else {
                    "last_row_before_break": [text[-60:] for text in last.values()],
                    "first_row_after_break": [text[:60] for text in first.values()],
                }
            ) | self._read_twice(rest)
            if between := self._printed_between(begun, rest):
                done[f"joined_to_{side}"] |= {
                    "printed_between": [
                        {
                            "id": e["_id"],
                            "type": e["type"],
                            "text": (_words_of(e) or " ".join(filter(None, _row_texts(e, 0).values())))[:80],
                        }
                        for e in between
                    ],
                    "note": "The words printed between the two parts are heard after the whole table now. If a "
                    "listener needs them before it, move them there. What is printed again on every page is "
                    "heard once if the others are artifacts. If the first row after the break is only the rest "
                    "of those words, take the row out with take_apart_table and join it to them as text.",
                }
        return done

    def _printed_between(self, begun: dict[str, Any], rest: dict[str, Any]) -> list[dict[str, Any]]:
        """The text and tables between a table's part on one page and that on the next."""
        page = int(rest.get("page", 0))
        both = [e for number in (page - 1, page) for _, e in self.page_elements(number)]
        first, last = (next(at for at, e in enumerate(both) if e is part) for part in (begun, rest))
        return [e for e in both[first + 1 : last] if e.get("type") in LINK_TEXT_ELEMENT_TYPES | {"table"}]

    def _read_twice(self, table: dict[str, Any]) -> dict[str, Any]:
        """The header row of a table's later page, if it isn't the one the table began with."""
        begun, page = table, int(table.get("page", 0))
        while begun.get("continues") and page:
            page -= 1
            if not (before := table_continued_in(begun, self._tables(page))):
                break
            begun = before
        if not (headers := other_header(begun, table)):
            return {}
        return {
            "header_rows": {
                "where_the_table_begins": headers[0],
                "after_the_break": headers[1],
                "why": "They are not the same words, so both are read as headers. The row after the break "
                "may be no header, or the header of another table.",
            }
        }

    def handle_update_cells(self, elem_id: int, edits: list[dict[str, Any]]) -> dict[str, Any]:
        elem = self._by_id().get(elem_id)
        if not elem or elem.get("type") != "table" or not elem.get("cells"):
            return {"ok": False, "error": f"Element {elem_id} is not a table with cells"}
        as_it_was = elem["cells"]
        _fill_grid(elem)
        changed: list[dict[str, Any]] = []
        emptied: list[dict[str, Any]] = []
        its_own: list[dict[str, Any]] = []
        errors: list[str] = []
        for ed in edits:
            row, col = (None if ed.get(key) == EVERY else ed.get(key) for key in ("row", "col"))
            if row is None and col is None:
                errors.append("Give a row, a column or both.")
                continue
            where = f"row {'any' if row is None else row}, column {'any' if col is None else col}"
            if ed.get("row_span") or ed.get("col_span"):
                if row is None or col is None:
                    errors.append("A cell that spans others needs its row and its column.")
                    continue
                if error := _span_cell(elem, row, col, ed.get("row_span"), ed.get("col_span")):
                    errors.append(error)
                    continue
            hit = [c for c in elem["cells"] if _cell_is_at(c, row, col)]
            if not hit:
                errors.append(
                    f"No cell at {where}. Rows and columns count from 0, and this part of the table "
                    f"has {elem.get('num_rows')} rows and {elem.get('num_cols')} columns."
                )
            for cell in hit:
                if header := ed.get("header"):
                    elem["table_decided"] = True
                    for key in ("author_header", "author_scope"):
                        cell.pop(key, None)
                    cell["header_given"] = self.revision + 1
                    cell["column_header"] = header in {"column", "both"}
                    cell["row_header"] = header in {"row", "both"}
                    cell["is_header"] = header != "none"
                    if header == "both":
                        cell["author_scope"] = "Both"
                if ed.get("heading") is not None and (
                    error := _head_cell(cell, int(ed["heading"]), int(elem.get("page", 0)))
                ):
                    errors.append(error)
                    continue
                if "lang" in ed:
                    if lang := str(ed["lang"] or "").strip():
                        cell["lang"] = lang
                    else:
                        cell.pop("lang", None)
                if "actual_text" in ed:
                    words = str(ed["actual_text"] or "").strip()
                    if not words:
                        cell.pop("actual_text", None)
                    elif self._are_its_own(cell, words):
                        cell.pop("actual_text", None)
                        its_own.append(cell)
                    elif error := self._why_not_replaced(elem, cell, words):
                        errors.append(error)
                        if not ed.keys() - {"row", "col", "actual_text"}:
                            continue
                    else:
                        cell["actual_text"] = words
                if cell not in changed:
                    changed.append(cell)
                if ed.get("actual_text") == "" and not any(ed[key] for key in ed.keys() - {"row", "col"}):
                    emptied.append(cell)
        if changed:
            self._touched(int(elem.get("page", 0)))
        else:
            elem["cells"] = as_it_was
        result: dict[str, Any] = {
            "ok": not errors,
            "changed": [
                {"row": c.get("row"), "col": c.get("col"), "text": str(c.get("text") or "")[:60]}
                for c in changed[:60]
            ],
        }
        if held := self._held_among([cell for cell in changed if cell.get("items")]):
            result["level_in_the_file"] = held
        if its_own:
            result["nothing_replaced"] = {"cells": _places(its_own), "why": ITS_OWN_WORDS}
        if own := [cell for cell in emptied if str(cell.get("text") or "").strip()]:
            result["still_spoken"] = {
                "cells": [{"row": c.get("row"), "col": c.get("col"), "says": str(c["text"])[:60]} for c in own[:60]],
                "why": "Without an actual_text a cell says its own words. To silence a row, such as one that is "
                "printed again, use take_apart_table with the type artifact. To silence words in a cell, use "
                "replace_words with an empty spoken.",
            }
        if errors:
            result["error"] = " ".join(errors)
        return result

    async def handle_write_cells(self, elem_id: int, edits: list[dict[str, Any]]) -> dict[str, Any]:
        """Change single cells, and set out what they hold as a model wrote it."""
        others = [{k: v for k, v in ed.items() if k != "html"} for ed in edits if ed.keys() - {"row", "col", "html"}]
        written = [ed for ed in edits if "html" in ed]
        result = self.handle_update_cells(elem_id, others) if others or not written else {"ok": True, "changed": []}
        as_it_was = list((self._by_id().get(elem_id) or {}).get("cells") or [])
        before = await self._share_words(elem_id, written)
        refused = False
        for ed in written:
            found = await self._write_cell(elem_id, int(ed["row"]), int(ed["col"]), str(ed["html"]))
            if isinstance(found, str):
                refused = True
                result |= {"ok": False, "error": " ".join(filter(None, (result.get("error"), found)))}
            else:
                result["changed"].append(
                    {"row": ed["row"], "col": ed["col"], "written": True} | _heard_otherwise(found)
                )
        if refused and before:
            # Words that were to go from one cell to another go with all of it or not at all.
            for cell, was in before:
                cell.clear()
                cell.update(was)
            self._by_id()[elem_id]["cells"] = as_it_was
            result["changed"] = [made for made in result["changed"] if "written" not in made]
        if unsaid := self._nothing_to_say(elem_id, edits):
            result |= {"ok": False, "error": " ".join(filter(None, (result.get("error"), unsaid)))}
        return result

    def _nothing_to_say(self, elem_id: int, edits: list[dict[str, Any]]) -> str:
        """Take words back from cells that hold nothing to say them for, and say so."""
        cells = [
            cell
            for ed in edits
            if str(ed.get("actual_text") or "").strip()
            for cell in (self._by_id().get(elem_id) or {}).get("cells") or []
            if (cell.get("row"), cell.get("col")) == (ed.get("row"), ed.get("col"))
            and cell.get("actual_text")
            and not _boxes_of(cell)
        ]
        for cell in cells:
            del cell["actual_text"]
        where = ", ".join(f"row {cell['row']}, column {cell['col']}" for cell in cells)
        return where and (
            f"The file has no words in the cell at {where}, so actual_text would not be heard there. If "
            f"another cell holds them, write both with html in one call. {GIVE_ELEMENT}"
        )

    async def _share_words(
        self, elem_id: int, written: list[dict[str, Any]]
    ) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        """When one of several cells written at once lacks a word that another
        has and was written without, or a word is in the boxes of two of them,
        give each the words written in it. Returns those cells, each with what
        it was before."""
        if (elem := self._by_id().get(elem_id)) is None:
            return []
        page = int(elem.get("page", 0))
        glyphs = await to_thread(_glyphs_sync, self.input_pdf, page, self.frames()[page])
        # Another page's fixer may have changed the table meanwhile.
        elem = self._by_id().get(elem_id) or {}
        with_blanks = elem | {}
        _fill_grid(with_blanks)
        at = {(c.get("row", 0), c.get("col", 0)): c for c in with_blanks.get("cells") or []}
        places = list(dict.fromkeys((int(ed["row"]), int(ed["col"])) for ed in written))
        if len(places) < 2 or len(places) < len(written) or any(place not in at for place in places):
            return []
        cells = [at[place] for place in places]
        if any(cell.get("drawn") for cell in cells):
            return []
        rows, cols = (sorted({place[way] for place in places}) for way in (0, 1))
        together = Table([], len(rows), len(cols))
        drawn: dict[int, Glyph] = {}
        lacking: set[str] = set()
        spare: set[str] = set()
        in_two = False
        for ed, place, cell in zip(written, places, cells, strict=True):
            alone = parse_table(f"<table><tr><td>{ed['html']}</td></tr></table>")
            if len(alone.cells) != 1:
                return []
            own, _ = self._letters_in(elem, cell, page, glyphs)
            in_two = in_two or any(id(glyph) in drawn for glyph in own)
            drawn |= {id(glyph): glyph for glyph in own}
            [as_written] = alone.cells
            together.cells.append(
                replace(as_written, row=rows.index(place[0]), col=cols.index(place[1]), lines=[], listed={}, said={})
            )
            found = place_words(alone, own, all_its_own=True)
            words = as_written.text.split()
            lacking |= set(map(_squeezed, [*found.missing, *found.instead] if own else words))
            spare |= set(
                map(_squeezed, [*found.kept, *found.unwritten, *found.misread] if words else _words_of(cell).split())
            )
        if not in_two and not lacking & spare:
            return []
        elem["cells"] = with_blanks["cells"]
        place_words(together, [glyph for glyph in glyphs if id(glyph) in drawn], all_its_own=True)
        before = [(cell, copy.deepcopy(cell)) for cell in cells]
        filled = [cell for cell in together.cells if cell.lines]
        boxes = dict(zip(map(id, filled), cell_boxes(filled), strict=True))
        theirs = [
            glyph
            for glyph in glyphs
            if id(glyph) in drawn
            or any(_is_in_cell(c, glyph) for c in elem["cells"] if not any(c is cell for cell in cells))
        ]
        for cell, made in zip(cells, together.cells, strict=True):
            cell.pop("bbox", None)
            for key in ("items", "tables", "actual_text", "beyond"):
                cell.pop(key, None)
            own = boxes.get(id(made), [])
            held = set(map(id, made.glyphs))
            _set_boxes(cell, own, letters_apart(made.glyphs, own, (g for g in theirs if id(g) not in held)))
            cell["text"] = made.spoken
        _share_passages([passage for _, was in before for passage in was.get("passages") or []], cells)
        return before

    def _letters_in(
        self, elem: dict[str, Any], cell: dict[str, Any], page: int, glyphs: list[Glyph]
    ) -> tuple[list[Glyph], list[dict[str, float]] | None]:
        """The letters of the page that are a cell's, and its boxes with room
        for all of them when one stops short of some."""
        own = _boxes_of(cell)
        if not own:
            return [], None
        around = max(map(_area, own))
        others = [
            box
            for _, e in self.page_elements(page)
            for owner in (e, *(e.get("cells") or []))
            if owner is not cell and owner is not elem and e.get("type") not in {"figure", "artifact"}
            for box in _boxes_of(owner)
        ]
        closer = [box for box in others if _area(box) < around]
        only_drawn = cell.get("drawn") or []
        beyond_it = cell.get("beyond") or []

        def held(g: Glyph) -> bool:
            if any(_holds(piece["bbox"], g) for piece in only_drawn) or not is_in_passage(cell, g.at):
                return False
            if any(_holds(box, g) for box in beyond_it):
                return True
            if any(_holds(box, g) for box in own):
                return not any(_holds(box, g) for box in closer)
            # Words can stick out of a box that was drawn around them.
            return any(_holds(box, g, 3.0) for box in own) and not any(_holds(box, g) for box in others)

        sticks_out = False
        # Boxes are rounded, so a letter can be a hair outside one made for it.
        while beyond := [g for g in words_held(glyphs, held) if not any(_holds(box, g, 0.01) for box in own)]:
            sticks_out = True
            for g in beyond:
                at = min(
                    range(len(own)),
                    key=lambda i: max(own[i]["l"] - g.x, g.x - own[i]["r"], own[i]["b"] - g.y, g.y - own[i]["t"]),
                )
                own[at] = own[at] | _around([(b["l"], b["b"], b["r"], b["t"]) for b in (own[at], g.box)])
        drawn = words_held(glyphs, held)
        _mark_replaced(drawn, [cell])
        for number, piece in enumerate(only_drawn):
            drawn += letters_of(piece["text"], piece["bbox"], number)
        return drawn, own if sticks_out else None

    def _announce(
        self, page: int, fields_in: Iterable[tuple[dict[str, Any], Iterable[int]]], where: str = ANNOUNCES
    ) -> dict[str, Any]:
        """Have form fields of a page, by number, announced in the element or
        the cell given with them, or after it, and nowhere else. Says which
        there are none of."""
        known = self.annotations[page]["fields"] if 0 <= page < len(self.annotations) else []
        unknown = []
        for owner, numbers in fields_in:
            for number in numbers:
                if not 0 <= number < len(known):
                    unknown.append(number)
                    continue
                box = known[number]["rect"]
                for _, elem in self.page_elements(page):
                    for other in (elem, *(elem.get("cells") or [])):
                        for key in (ANNOUNCES, ANNOUNCED_AFTER):
                            if box in (other.get(key) or []):
                                other[key] = [held for held in other[key] if held != box]
                owner.setdefault(where, []).append(box)
        return {"no_such_fields": f"Page {page + 1} has no form fields {unknown}."} if unknown else {}

    @staticmethod
    def _is_scanned(table: dict[str, Any], glyphs: list[Glyph]) -> bool:
        """Whether all the letters of a table's cells were read from a picture."""
        boxes = [box for cell in table.get("cells") or [] for box in _boxes_of(cell)]
        held = [glyph for glyph in glyphs if any(_holds(box, glyph) for box in boxes)]
        return bool(held) and all(glyph.recognized for glyph in held)

    async def _write_cell(self, elem_id: int, row: int, col: int, html: str) -> str | Found:
        """Set out a cell's words in the lists, headings and paragraphs a model
        wrote, or say why not. They stay the file's own, and the cell's."""
        elem = self._by_id().get(elem_id) or {}
        where = f"the cell at row {row}, column {col} of {elem_id}"
        _fill_grid(elem)
        cell = next((c for c in elem.get("cells") or [] if (c.get("row", 0), c.get("col", 0)) == (row, col)), None)
        if cell is None:
            return f"There is no {where.removeprefix('the ')}."
        table = parse_table(f"<table><tr><td>{html}</td></tr></table>")
        if len(table.cells) != 1:
            return "`html` is what one cell holds, without <td> or <tr>. For more of the table, use write_table."
        page = int(elem.get("page", 0))
        glyphs = await to_thread(_glyphs_sync, self.input_pdf, page, self.frames()[page])
        if not any(e is elem for e in self.elements) or not any(c is cell for c in elem["cells"]):
            return f"Element {elem_id} was changed meanwhile."
        if not _boxes_of(cell) or any(piece.get("unread") for piece in cell.get("drawn") or []):
            [written] = table.cells
            words = set(written.text.split())
            beside = [
                c["col"]
                for c in elem["cells"]
                if words and c is not cell and c.get("row", 0) == row
                and words <= set(str(c.get("actual_text") or _words_of(c)).split())
            ]
            if beside and (where, written.text) not in self._questioned:
                self._questioned.add((where, written.text))
                return (
                    f"Nothing was changed in {where}, because the one at column {beside[0]} says those words. If they "
                    "belong here, write both in one call. If both hold them, send the same again."
                )
            was = dict(cell)
            for key in ("bbox", "drawn", "actual_text"):
                cell.pop(key, None)
            cell["text"] = ""
            if written.text.strip() and (
                any(written.items) or not self._is_scanned(elem, glyphs)
                or not self._say_unread(page, place_in_table(elem, cell, glyphs), cell, written.text)
            ):
                cell.update(was)
                if was.get("drawn"):
                    return (
                        f"Nothing was changed: text recognition read nothing in {where}, so what is written there is "
                        "spoken as plain words, without lists, headings or paragraphs."
                    )
                return f"There are no words in {where}. If another cell holds them, write both in one call."
            self._announce(page, [(cell, written.fields)])
            self._touched(page)
            return Found()
        drawn, roomier = self._letters_in(elem, cell, page, glyphs)
        found = place_words(table, drawn, all_its_own=True)
        # What the page prints stays in the cell. Words that were only given to it can leave.
        blank = not table.cells[0].text.strip()
        given = cell.get("drawn") or []
        leave = [piece for number, piece in enumerate(given) if number not in found.drawn]
        if leave and (blank or (found.share >= 0.5 and not found.missing)):
            table = parse_table(f"<table><tr><td>{html}</td></tr></table>")
            drawn = [g for g in drawn if g.drawn is None or g.drawn in found.drawn]
            found = place_words(table, drawn, all_its_own=True)
        else:
            leave = []
        [written] = table.cells
        if found.share < 0.5 and (drawn or not blank) and not (written.is_recognized and written.text):
            return f"Nothing was changed: most of those words are not in {where}, which holds: {_words_of(cell)[:300]}"
        question = (where, " ".join((*found.unwritten, "/", *found.missing)))
        if (found.unwritten or found.missing) and question not in self._questioned:
            self._questioned.add(question)
            unlike = [
                f"{said}: {_some(words)}."
                for said, words in (
                    ("It also holds words you did not write", found.unwritten),
                    ("It does not hold", found.missing),
                )
                if words
            ]
            return (
                f"Nothing was changed in {where}. {' '.join(unlike)} Write all it holds. Words that belong "
                "in another cell move to it when you write both in one call. If you mean it as it is, send the same again: what is printed stays."
            )
        # Another page's fixer may have changed the table while words were found.
        if not any(e is elem for e in self.elements) or not any(c is cell for c in elem["cells"]):
            return f"Element {elem_id} was changed meanwhile."
        if why_not := self._say_as_written(elem, cell, written):
            return why_not
        if roomier:
            _set_boxes(cell, roomier, {key: cell[key] for key in LETTERS if key in cell})
            cell.pop("beyond", None)
        if pieces := pieces_of(table.cells[0]):
            cell["items"] = [piece | {"page": page} for piece in pieces]
            cell["tables"] = table.cells[0].tables
            # Words spoken as one piece could not be a list.
            cell.pop("actual_text", None)
            _share_in_pieces(cell)
        else:
            cell.pop("items", None)
        cell["as_written"] = table.cells[0].text
        if leave:
            found.apart = [self._drawn_element(page, piece) for piece in leave]
            after = next(i for i, e in enumerate(self.elements) if e is elem) + 1
            self.elements[after:after] = found.apart
            cell["text"], cell["drawn"] = table.cells[0].spoken, [piece for piece in given if piece not in leave]
            for key in ("bbox", "beyond"):
                cell.pop(key, None)
            _set_boxes(
                cell, cell_boxes(table.cells)[0] if table.cells[0].lines else [],
                {key: cell[key] for key in LETTERS if key in cell},
            )
        self._announce(page, [(cell, table.cells[0].fields)])
        self._touched(page)
        return found

    async def handle_write_table(self, ids: list[int], html: str) -> dict[str, Any]:
        """Make one table of elements, with its cells as a model wrote them
        out and its words as the file has them."""
        by_id = self._by_id()
        if not ids or any(i not in by_id for i in ids):
            return {"ok": False, "error": f"Unknown ids: {[i for i in ids if i not in by_id]}"}
        members = [by_id[i] for i in dict.fromkeys(ids)]
        pages = {int(e.get("page", 0)) for e in members}
        if len(pages) != 1:
            return {"ok": False, "error": f"Different pages: {sorted(pages)}. Write each page's part."}
        [page] = pages
        table = parse_table(html)
        glyphs = await to_thread(_glyphs_sync, self.input_pdf, page, self.frames()[page])

        boxes = [
            box
            for e in members
            for owner in (e, *(e.get("cells") or []))
            for box in _boxes_of(owner)
        ]
        held_in = boxes
        # Words the file has no text for: elements made of them, and those a
        # cell already holds.
        only_drawn: list[dict[str, Any]] = [
            piece
            for e in members
            for piece in (
                [{"text": str(e.get("actual_text") or e.get("text") or ""), "bbox": e["bbox"]}]
                if e.get("drawn_words")
                else [piece for cell in e.get("cells") or [] for piece in cell.get("drawn") or []]
            )
            if not piece.get("unread")
        ]
        # Text in another element's smaller box is that element's, not the table's.
        around = max(map(_area, boxes), default=0.0)
        others = [
            (e["_id"], box)
            for _, e in self.page_elements(page)
            if e not in members and e.get("type") not in {"figure", "artifact"}
            for owner in (e, *(e.get("cells") or []))
            for box in _boxes_of(owner)
            if _area(box) < around
        ]
        drawn = words_held(
            glyphs,
            lambda g: any(_holds(box, g, 3.0) for box in boxes)
            and not any(_holds(box, g) for _, box in others)
            and not any(_holds(piece["bbox"], g) for piece in only_drawn),
        )
        _mark_replaced(drawn, [owner for e in members for owner in (e, *(e.get("cells") or []))])
        for number, piece in enumerate(only_drawn):
            drawn += letters_of(piece["text"], piece["bbox"], number)
        if not drawn:
            return {
                "ok": False,
                "error": "The file has no text there: what it shows is part of an image. Describe it "
                "in a figure's alt_text, with every row, or give the words of each cell an element "
                "with add_drawn_element and write the table with those ids.",
            }
        # What a scanned table was read as does not tell what is printed in it, or where it ends.
        scanned = all(e.get("type") == "table" or e.get("drawn_words") for e in members) and all(
            g.recognized for g in drawn if g.drawn is None
        )
        found = place_words(table, drawn)
        if scanned and 0 < found.share < 0.5:
            table = parse_table(html)
            found = place_words(table, drawn, all_its_own=True)
        if found.share >= 0.5 and not found.missing and len(found.drawn) < len(only_drawn):
            # What the page prints stays in the table. Words that were only given to it can leave.
            table = parse_table(html)
            drawn = [g for g in drawn if g.drawn is None or g.drawn in found.drawn]
            found = place_words(table, drawn)
        elsewhere_too = [*found.missing, *found.instead]
        spare = Counter(map(_squeezed, elsewhere_too))
        holding = [
            e["_id"]
            for _, e in self.page_elements(page)
            if e not in members
            and (own := Counter(map(_squeezed, str(e.get("text") or "").split())))
            and own <= spare
        ]
        if found.share < 0.5 and not (scanned and found.share):
            elsewhere = sorted(
                {i for i, box in others for g in glyphs if _holds(box, g)}
            ) if len(members) < len(self.page_elements(page)) else []
            return {
                "ok": False,
                "error": "Most of the words you wrote are not in those elements, so nothing was "
                f"changed. Copy them exactly as printed, and give every element that holds some of "
                f"them. Other elements near there: {elsewhere[:12]}",
            }
        question = (str(sorted(ids)), " ".join(found.unwritten))
        if found.unwritten and question not in self._questioned:
            self._questioned.add(question)
            return {
                "ok": False,
                "error": "Nothing was changed, because the page has words inside this table that you "
                f"did not write: {_some(found.unwritten)}. Write the whole table again with each of "
                "them in its cell. If you mean it as it is, send the same again: what is printed stays.",
            }

        placed: dict[int, list[Cell]] = defaultdict(list)
        for cell in table.cells:
            for number in {g.drawn for g in cell.glyphs if g.drawn is not None}:
                placed[number].append(cell)
        if apart := [only_drawn[number]["text"] for number, into in placed.items() if len(into) > 1]:
            return {
                "ok": False,
                "error": f"Nothing was changed, because these words are drawn as one piece and you "
                f"wrote them in more than one cell: {_some(apart)}. Make an element of the words of "
                "each cell with add_drawn_element, and write the table again with their ids.",
            }

        question = (str(sorted(ids)), " ".join(elsewhere_too))
        if holding and question not in self._questioned:
            self._questioned.add(question)
            return {
                "ok": False,
                "error": f"Nothing was changed, because elements {holding} hold words you wrote: "
                f"{_some(elsewhere_too)}. Write the table again with those ids as well. If they are "
                "other words that only read the same, send the same again.",
            }

        # Another page's fixer may have edited the list while words were found.
        if any(not any(e is m for e in self.elements) for m in members):
            return {"ok": False, "error": "Those elements were changed meanwhile"}
        # Their places in the picture are free for the cells that are made now.
        for own in (cell for e in members for cell in e.get("cells") or [] if cell.get("drawn")):
            own["drawn"] = [piece for piece in own["drawn"] if not piece.get("unread")]
        tables = [e for e in members if e.get("type") == "table"]
        kept = (tables or members)[0]
        before = [c for t in tables for c in t.get("cells") or []]
        marked = any(cell.header for cell in table.cells)
        filled = [cell for cell in table.cells if cell.lines]
        boxes = {(c.row, c.col): own for c, own in zip(filled, cell_boxes(filled), strict=True)}
        cells: list[dict[str, Any]] = []
        for cell in table.cells:
            own = boxes.get((cell.row, cell.col), [])
            same = _same_cell(before, cell.spoken, own)
            made: dict[str, Any] = {
                key: same[key] for key in ("lang", "actual_text") if same.get(key)
            }
            made |= {"row": cell.row, "col": cell.col, "row_span": cell.row_span, "col_span": cell.col_span}
            made["text"], made["as_written"] = cell.spoken, cell.text
            if pieces := pieces_of(cell):
                # Words spoken as one piece could not be a list.
                made["items"] = [piece | {"page": kept["page"]} for piece in pieces]
                made["tables"] = cell.tables
                made.pop("actual_text", None)
            if marked:
                made["column_header"] = cell.header == "column"
                made["row_header"] = cell.header == "row"
                made["is_header"] = cell.header is not None
            else:
                made |= {key: same[key] for key in CELL_HEADERS if key in same}
            if inside := [only_drawn[number] for number, into in placed.items() if cell in into]:
                made["drawn"] = inside
            _set_boxes(made, own, letters_apart(cell.glyphs, own, (g for c in filled if c is not cell for g in c.glyphs)))
            cells.append(made)
        no_field = self._announce(page, zip(cells, (cell.fields for cell in table.cells), strict=True))
        passages = [
            passage
            for member in members
            for owner in (member, *(member.get("cells") or []))
            if not str(owner.get("actual_text") or "").strip()
            for passage in owner.get("passages") or []
        ]
        _share_passages(passages, cells)
        for made in cells:
            _share_in_pieces(made)
        written: list[dict[str, Any]] = []
        in_tables: list[tuple[dict[str, Any], dict[str, Any], Cell]] = []
        for start, end in zip(table.starts, [*table.starts[1:], table.num_rows], strict=True):
            # A cell with nothing in it, such as one a page break cut, says nothing about headers.
            own_cells = [
                c | {"row": c["row"] - start}
                | ({"header_given": self.revision + 1} if c["text"] or c.get("is_header") else {})
                for c in cells
                if start <= c["row"] < end
            ]
            if not any(_boxes_of(c) for c in own_cells):
                continue
            theirs = [cell for cell in table.cells if start <= cell.row < end]
            for own_cell, cell in zip(own_cells, theirs, strict=True):
                if (
                    scanned and cell.text and not cell.lines and not any(cell.items)
                    and self._say_unread(page, cell.place, own_cell, cell.text)
                ):
                    for word in cell.text.split():
                        if word in found.missing:
                            found.missing.remove(word)
            keep = ("page", "_docling_order", "lang")
            if not written:
                keep += ("_id", *(("caption", "continues", "row_continues") if tables else ()))
            columns = max(c.col + c.col_span for c in table.cells if start <= c.row < end)
            around = [(b["l"], b["b"], b["r"], b["t"]) for c in own_cells for b in _boxes_of(c)]
            written.append(
                {"_id": self._new_id() if written else kept["_id"]}
                | {key: kept[key] for key in keep if key in kept}
                | {
                    "type": "table",
                    "bbox": _around(around),
                    "num_rows": end - start,
                    "num_cols": columns,
                    "cells": own_cells,
                    "cells_written": True,
                }
            )
            in_tables += [(written[-1], made, cell) for made, cell in zip(own_cells, theirs, strict=True)]
        given = self._say_all_as_written(in_tables)
        # Words that were these elements' and are not in the table keep an
        # element: one for each box they shared, before the tables, between
        # them or after them.
        theirs = [
            box
            for _, e in self.page_elements(page)
            if not any(e is m for m in members)
            for owner in (e, *(e.get("cells") or []))
            for box in _boxes_of(owner)
        ]
        left: dict[tuple[int, int], list[list[Glyph]]] = defaultdict(list)
        for word in found.outside:
            if word[0].drawn is not None:
                continue
            holding_it = [i for i, box in enumerate(held_in) if _holds(box, word[0])]
            if not holding_it:
                continue
            own = min(holding_it, key=lambda i: _area(held_in[i]))
            if not any(_holds(box, word[0]) and _area(box) <= _area(held_in[own]) for box in theirs):
                left[sum(word[0].y < made["bbox"]["t"] for made in written), own].append(word)
        outside: dict[int, list[dict[str, Any]]] = defaultdict(list)
        for (after, _), words in left.items():
            outside[after].append(
                {key: kept[key] for key in ("page", "_docling_order", "lang") if key in kept}
                | {
                    "_id": self._new_id(),
                    "type": "paragraph",
                    "text": " ".join("".join(g.text for g in word) for word in words),
                    "bbox": _around(
                        [(g.box["l"], g.box["b"], g.box["r"], g.box["t"]) for w in words for g in w]
                    ),
                }
            )
        # What was corrected or marked in them stays so, but for what is in the table now.
        of_table = [box for made in cells for box in _boxes_of(made)]
        _share_passages(
            [p for p in passages if not any(_parts_in(p["boxes"], of_table))],
            [elem for number in sorted(outside) for elem in outside[number]],
        )
        outside[len(written)] += [
            self._drawn_element(page, piece)
            for number, piece in enumerate(only_drawn)
            if number not in placed
        ]
        place = min(i for i, e in enumerate(self.elements) if any(e is m for m in members))
        self.elements[place : place + 1] = [
            *outside[0], *(e for n, made in enumerate(written, 1) for e in (made, *outside[n]))
        ]
        self.elements[:] = [e for e in self.elements if not any(e is m for m in members)]
        self._touched(page)
        made_now = [{"id": e["_id"], "rows": e["num_rows"], "columns": e["num_cols"]} for e in written]
        result: dict[str, Any] = {"ok": True} | (
            made_now[0] if len(made_now) == 1 else {"tables": made_now}
        ) | _heard_otherwise(found) | given | no_field
        if table.goes_on:
            # Written as the rest of the page before's, as a page that begins inside a table is read.
            joined = self.handle_update_table(
                written[0]["_id"], continued_from_page_before=True,
                row_continued_from_page_before=table.row_goes_on or None,
            )
            result |= {key: value for key, value in joined.items() if key.startswith("joined_to")}
            if not joined["ok"]:
                result["not_joined"] = joined["error"]
        if found.missing:
            result["not_in_the_file"] = (
                f"The file has no such words there, so they are not spoken: {_some(found.missing)}. "
                "If the page shows them, they are drawn or part of an image: give each cell's an "
                "element with add_drawn_element, and write the table again with those ids as well."
            )
        if pictures := [e["_id"] for e in members if e.get("type") == "figure"]:
            result["was_a_picture"] = (
                f"Figure {pictures} is this table now. If it also shows something that is not text, "
                "such as a logo, give that an element with add_drawn_element."
            )
        if apart := [e for n in range(len(written) + 1) for e in outside[n]]:
            result |= _apart_from_it(apart)
        return result

    def _why_no_words(self, elem_id: int, elem: dict[str, Any] | None) -> str:
        """Why an element has no words of its own to change, and what does."""
        if elem is None:
            return f"unknown id {elem_id}"
        if elem.get("type") == "artifact":
            return f"Element {elem_id} is an artifact, so none of its words are spoken."
        inside = self.lines_in_pictures.get(elem_id, {}) | self.lines_behind_pictures.get(elem_id, {})
        lines = {key: line.text for key, line in inside.items() if key not in self._claimed}
        if not lines or elem.get("text_in_description"):
            return f"Element {elem_id} is a picture: what is spoken for it is its alt_text."
        return (
            f"Element {elem_id} is a picture. The lines in it, spoken after its description, are no element yet: "
            f"{json.dumps(lines, ensure_ascii=False)}. Make one of those lines with add_element, and change the "
            "words of that."
        )

    async def handle_mark_language(
        self, elem_id: int, words: str, lang: str, row: int | None = None, col: int | None = None
    ) -> dict[str, Any]:
        """Mark some words of an element, or of one table cell, as another language."""
        elem = self._by_id().get(elem_id)
        if not elem or elem.get("type") in {"figure", "artifact"}:
            return {"ok": False, "error": self._why_no_words(elem_id, elem)}
        if elem["type"] == "formula":
            return {"ok": False, "error": "A formula is spoken as one piece. Give all its words with actual_text."}
        owner = elem
        if elem.get("type") == "table" and elem.get("cells"):
            meant = self._cell_meant(elem, row, col, words)
            if isinstance(meant, str):
                return {"ok": False, "error": meant}
            owner = meant
        if str(owner.get("actual_text") or "").strip():
            return {
                "ok": False,
                "error": "All its words are replaced by actual_text, which is spoken as one piece, in one "
                "language. Set actual_text to an empty string, give the words that are wrong in the file "
                "with replace_words, and mark these. What actual_text changes now: "
                f"{'; '.join(_changed_words(str(owner.get('text') or ''), str(owner['actual_text']))[:20]) or 'nothing'}.",
            }
        page = int(elem.get("page", 0))
        marked = [
            p for p in owner.get("passages") or [] if p.get("lang") and _squeezed(p["words"]) == _squeezed(words)
        ]
        if marked and not lang.strip():
            owner["passages"] = [p for p in owner["passages"] if p not in marked]
            self._touched(page)
            return {"ok": True, "id": elem_id, "marked": _marked_words(owner)}
        found, _ = await self._places_of(elem, owner, words)
        if not found:
            return {"ok": False, "error": f'"{words[:80]}" is not in its text as the file has it.'}
        frame = self.frames()[page]
        as_one = [_said_as_one(owner, _in_frame(place.drawn_at, frame)) for place in found]
        if lang.strip() and all(as_one):
            return {"ok": False, "error": f'"{words[:80]}" is {as_one[0]}. {SAID_AS_ONE}'}
        passages = [
            p
            for p in owner.get("passages") or []
            if not (p.get("lang") and _squeezed(p["words"]) == _squeezed(words))
        ]
        if lang.strip():
            passages += [{"lang": lang.strip(), "words": words} | _in_frame(place.drawn_at, frame) for place in found]
        owner["passages"] = passages
        self._touched(page)
        return {"ok": True, "id": elem_id, "marked": _marked_words(owner)}

    async def _places_of(
        self, elem: dict[str, Any], owner: dict[str, Any], words: str
    ) -> tuple[list[WordPlace], str]:
        """Where an element, or one of its cells, has these words: as the file
        has them, or else as they are spoken now, where some are replaced. With
        the words the file has there."""
        page = int(elem.get("page", 0))
        frame = self.frames()[page]
        boxes = [*(_boxes_of(owner) or _boxes_of(elem)), *(owner.get("beyond") or [])]
        within = [frame.to_user_space(box) for box in boxes]
        others = [
            frame.to_user_space(box)
            for _, e in self.page_elements(page)
            for other in (e, *(e.get("cells") or []))
            if other is not owner and other is not elem and e.get("type") not in {"figure", "artifact"}
            for box in _boxes_of(other)
        ]
        # Printed words are replaced whole, with the punctuation beside them,
        # which may be what was changed.
        bare = whole = words
        for passage in owner.get("passages") or []:
            now, file_has = (str(passage.get(key) or "").strip() for key in ("spoken", "words"))
            whole = _put_back(whole, now, file_has)
            bare = _put_back(bare, *(re.sub(r"^\W+|\W+$", "", said) for said in (now, file_has)))
        for theirs in (others, ()):
            for wanted in dict.fromkeys((words, bare, whole)):
                if found := await to_thread(_word_places_sync, self.input_pdf, page, within, wanted, theirs):
                    return found, wanted
        return [], words

    def _cells_with(self, table: dict[str, Any], words: str) -> list[dict[str, Any]]:
        """The cells of a table that have these words, or are heard to."""
        wanted = _squeezed(words)
        return [
            cell
            for cell in table.get("cells") or []
            if wanted in _squeezed(_words_of(cell)) or wanted in _squeezed(self._heard_in(table, cell))
        ]

    def _cell_meant(self, table: dict[str, Any], row: int | None, col: int | None, words: str) -> dict[str, Any] | str:
        """The cell at a row and column, or else the only one with these
        words, or why it can't be told."""
        if row is not None and col is not None and (
            at := next((cell for cell in table["cells"] if _cell_is_at(cell, row, col)), None)
        ):
            return at
        having = [cell for cell in self._cells_with(table, words) if _cell_is_at(cell, row, col)]
        if not having:
            return f'No cell {"there" if row is not None or col is not None else "of this table"} has "{words[:80]}".'
        if len(having) > 1:
            return f'Give the row and column of the cell you mean. "{words[:80]}" is in {_places(having)}.'
        return having[0]

    def _heard_in(self, elem: dict[str, Any], cell: dict[str, Any] | None = None) -> str:
        """What the last file says for an element or a cell, without the marks
        a reading adds."""
        said = (
            self.heard.get(elem["_id"], "")
            if cell is None
            else self.heard_in_cells.get((elem["_id"], cell.get("row", 0), cell.get("col", 0)), "")
        )
        return " ".join(unescape(without_marks(said)).split())

    def is_read(self) -> bool:
        """Whether what was last read back is what the plan makes now."""
        return self._read_revision == self.revision

    def spoken_there(self, args: dict[str, Any]) -> dict[str, str]:
        """What the last file says where a call's arguments point: for each
        element, or each cell of a table."""
        spoken: dict[str, str] = {}
        ids = [args.get("id"), *(edit.get("id") for edit in args.get("edits") or [])]
        places = [place for place in (args, *(args.get("cells") or [])) if "row" in place]
        for elem in filter(None, map(self._by_id().get, ids)):
            if elem.get("type") != "table":
                spoken[f"element {elem['_id']}"] = self._heard_in(elem)
            for cell in elem.get("cells") or []:
                if any(_cell_is_at(cell, place["row"], place.get("col")) for place in places):
                    spoken[f"element {elem['_id']}, {_places([cell])}"] = self._heard_in(elem, cell)
        return {at: _clipped(said) for at, said in list(spoken.items())[:20]}

    async def handle_replace_words(
        self,
        elem_id: int,
        words: str,
        spoken: str,
        row: int | None = None,
        col: int | None = None,
        occurrence: int | None = None,
    ) -> dict[str, Any]:
        """Speak other words for one stretch of an element's text, or of one
        table cell's, leaving the rest of it and its links as they are: the
        stretch becomes a Span with its own /ActualText (ISO 32000-1, 14.9.4),
        or, to be silent, an artifact. Its own words again undo that."""
        elem = self._by_id().get(elem_id)
        if not elem or elem.get("type") in {"figure", "artifact"}:
            return {"ok": False, "error": self._why_no_words(elem_id, elem)}
        if elem["type"] == "formula":
            return {"ok": False, "error": "A formula is spoken as one piece. Give all its words with actual_text."}
        owner = elem
        if elem.get("type") == "table" and elem.get("cells"):
            meant = self._cell_meant(elem, row, col, words)
            if isinstance(meant, str):
                return {"ok": False, "error": meant}
            owner = meant
        if str(owner.get("actual_text") or "").strip():
            return {
                "ok": False,
                "error": "All its words are replaced by actual_text. To change only some of them, "
                "first remove that by setting actual_text to an empty string.",
            }
        page = int(elem.get("page", 0))
        taken_back = [
            p
            for p in owner.get("passages") or []
            if is_replaced(p) and _squeezed(spoken_for_review(p["words"])) == _squeezed(words) == _squeezed(spoken)
        ]
        if len(taken_back) == 1 or (taken_back and occurrence == EVERY):
            owner["passages"] = [p for p in owner["passages"] if not any(p is again for again in taken_back)]
            self._touched(page)
            return {"ok": True, "id": elem_id, "replaced": _replaced_words(owner)}
        frame = self.frames()[page]
        found, file_has = await self._places_of(elem, owner, words)
        if found and file_has != words and _squeezed(words) == _squeezed(spoken):
            return {"ok": True, "id": elem_id, "replaced": _replaced_words(owner)}
        if not found and _squeezed(words) in _squeezed(" ".join(p["text"] for p in owner.get("drawn") or [])):
            return {
                "ok": False,
                "error": f'"{words[:80]}" is not text in the file there, but was given to that cell with '
                "add_drawn_element. Write what the cell says with update_cells, as html, and what you leave out "
                "is an element of its own again.",
            }
        if not found and owner is not elem and (
            having := [cell for cell in self._cells_with(elem, words) if cell is not owner]
        ):
            return {
                "ok": False,
                "error": f'"{words[:80]}" is not in that cell. It is in {_places(having)}. To move words to the cell '
                "they are printed in, write both cells in one update_cells call, each with the words printed in it.",
            }
        if not found and _squeezed(words) in _squeezed(self._heard_in(elem, None if owner is elem else owner)):
            return {
                "ok": False,
                "error": f'"{words[:80]}" is heard there, but the file has other words or signs between those, or has '
                "them in another order, so they can't be replaced as one. Replace each piece that is wrong by itself, "
                f"or give all the words of the {'element' if owner is elem else 'cell'} at once with actual_text."
                + ("" if owner is elem else " If a word printed between them is heard in another cell, write both "
                "cells in one update_cells call, each with the words printed in it."),
            }
        # As a word of its own, where it is one: "o" as a bullet, not every o.
        # A sign is one wherever it stands. Within longer words, only as it is
        # written: "F" is not the f of "of".
        own = [place for place in found if not any(char.isalnum() for char in place.before + place.after)]
        found = [place for place in found if place in own or place.same_case]
        if not found:
            says = self._heard_in(elem, None if owner is elem else owner)
            return {
                "ok": False,
                "error": f'"{words[:80]}" is not in its text as the file has it.'
                + (f' What is heard there is: "{_clipped(says)}"' if says else ""),
            }
        inside = 0
        if own and any(char.isalnum() for char in words):
            found, inside = own, len(found) - len(own)
        if occurrence not in (None, EVERY) and not 1 <= occurrence <= len(found):
            return {"ok": False, "error": f'"{words[:80]}" is in its text {len(found)} times, not {occurrence}.'}
        if occurrence is None and len(found) > 1:
            listed = "; ".join(f'{n}: "…{place.around}…"' for n, place in enumerate(found, 1))
            return {
                "ok": False,
                "error": f'"{words[:80]}" is in its text {len(found)} times. Give `occurrence` to say '
                f"which, or {EVERY} for all of them: {listed}",
            }
        places = found if occurrence == EVERY else [found[(occurrence or 1) - 1]]
        for holders in ({self._link_holding(page, char) for char in place.chars} for place in places):
            if len(holders) < 2:
                continue
            links = ", ".join(str(link) for link in sorted(h for h in holders if h is not None))
            return {
                "ok": False,
                "error": f'"{words[:80]}" is partly the words of link {links} and partly not, so '
                "this was not applied: the link would be left with none of its own words. Replace "
                "words wholly inside the link, or wholly outside it. Where whole printed words "
                "can't be split that way, these tools can't change them.",
            }
        passages = list(owner.get("passages") or [])
        for place in places:
            # Printed words are tagged whole.
            now, then, printed = (
                f"{place.before}{' '.join(text.split())}{place.after}" for text in (words, spoken, file_has)
            )
            if place is places[0] and (
                question := self._question(f'"{now[:80]}" in element {elem_id}', elem, {"text": now}, then)
            ):
                return {"ok": False, "error": question}
            drawn_at = _in_frame(place.drawn_at, frame)
            if one := _said_as_one(owner, drawn_at):
                return {"ok": False, "error": f'"{words[:80]}" is {one}. {SAID_AS_ONE}'}
            # What was said for some of these words before, this is said for now.
            passages = [p for p in passages if not (is_replaced(p) and mostly_in(p, drawn_at))]
            if then != printed:
                passages.append({"words": printed, "spoken": then, "silent": not then} | drawn_at)
        owner["passages"] = passages
        _share_in_pieces(owner)
        self._touched(page)
        done = {"ok": True, "id": elem_id, "replaced": _replaced_words(owner)}
        if inside:
            done["left"] = f'"{words[:80]}" is also part of {inside} longer words here, which stay as they are.'
        return done

    def _set_labels(
        self, store: str, kind: str, field: str, updates: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """Labels are kept with the link's or field's own box, so they stay with
        it if a later step removes another one from the page."""
        kept = self.structure.setdefault(store, [])
        updated, errors = 0, []
        for item in updates:
            page, index = int(item.get("page", -1)), item.get("index")
            label = str(item.get(field) or "").strip()
            known = (
                self.annotations[page][kind]
                if 0 <= page < len(self.annotations)
                else []
            )
            if not isinstance(index, int) or not 0 <= index < len(known):
                errors.append(f"no {kind[:-1]} {index} on page {page + 1}")
                continue
            # The rest of a link is announced with it.
            if (first := known[index].get("rest_of")) is not None:
                index = first
            if not any(character.isalnum() for character in label):
                errors.append(f"{kind[:-1]} {index} on page {page + 1} needs words: say where it goes or what it is for")
                continue
            if known[index].get("own_words"):
                errors.append(
                    f"link {index} on page {page + 1} already speaks the page's own words, "
                    f'"{known[index].get("words") or known[index]["label"]}", so a label would not be '
                    "heard. To change what "
                    "is spoken, change the element the words are in."
                )
                continue
            kept[:] = [k for k in kept if (k["page"], k["index"]) != (page, index)]
            kept.append({"page": page, "index": index, "rect": known[index]["rect"], field: label})
            self._touched(page)
            updated += 1
        return {"ok": updated > 0, "updated": updated, "errors": errors}

    def handle_set_link_labels(self, updates: list[dict[str, Any]]) -> dict[str, Any]:
        return self._set_labels("link_label_overrides", "links", "label", updates)

    def handle_update_form_fields(self, updates: list[dict[str, Any]]) -> dict[str, Any]:
        """Name form fields, and say which element or cell each is announced in."""
        named = self._set_labels(
            "form_field_overrides", "fields", "tooltip", [item for item in updates if "tooltip" in item]
        )
        updated, errors = named["updated"], named["errors"]
        for item in updates:
            after = "after_id" in item
            if not after and "id" not in item:
                if "tooltip" not in item:
                    errors.append(f"nothing to change was given for field {item.get('index')}")
                continue
            eid = item["after_id"] if after else item["id"]
            page, elem = int(item.get("page", -1)), self._by_id().get(eid)
            if elem is None or int(elem.get("page", 0)) != page:
                errors.append(f"no element {eid} on page {page + 1}")
                continue
            owner = elem
            if after or elem.get("type") == "heading":
                after = True
            elif elem.get("type") == "table":
                _fill_grid(elem)
                row, col = item.get("row"), item.get("col")
                owner = next((c for c in elem.get("cells") or [] if None not in (row, col) and _cell_is_at(c, row, col)), None)
                if owner is None:
                    errors.append(f"element {eid} is a table: give the row and column of one of its cells")
                    continue
            elif elem.get("type") not in LINK_TEXT_ELEMENT_TYPES:
                errors.append(f"element {eid}, a {elem.get('type')}, holds no text a field could be among")
                continue
            index = [int(item.get("index", -1))]
            if refused := self._announce(page, [(owner, index)], ANNOUNCED_AFTER if after else ANNOUNCES):
                errors.append(refused["no_such_fields"])
                continue
            self._touched(page)
            updated += 1
        return {"ok": updated > 0, "updated": updated, "errors": errors}

    def handle_set_page_labels(self, ranges: list[dict[str, Any]]) -> dict[str, Any]:
        pc = self.page_count
        cleaned = []
        for item in ranges:
            sp = item.get("start_page")
            style = str(item.get("style") or "").lower()
            if not isinstance(sp, int) or sp < 0 or (pc > 0 and sp >= pc):
                continue
            entry: dict[str, Any] = {"start_page": sp, "style": style}
            if item.get("prefix"):
                entry["prefix"] = str(item["prefix"])
            if isinstance(item.get("start_num"), int) and item["start_num"] >= 1:
                entry["start_num"] = int(item["start_num"])
            cleaned.append(entry)
        self.structure["page_label_ranges"] = cleaned
        self.edits_count += 1
        self.revision += 1
        return {"ok": True, "ranges_count": len(cleaned)}

    def handle_inspect_bookmarks(self) -> dict[str, Any]:
        entries = _read_bookmarks_sync(self.input_pdf)
        return {"ok": True, "count": len(entries), "entries": entries[:MAX_MAP_ITEMS]}

    def handle_preview_page_reading(self, page: int) -> dict[str, Any]:
        """What the last compiled file says on this page."""
        if not 0 <= page < len(self.readings):
            return {"ok": False, "error": f"Page {page + 1} out of range"}
        return {
            "ok": True,
            "page": page,
            "spoken": self.reading(page),
            "silent": self.silent_note(page),
        }

    def _undescribed(self, page: int) -> list[int]:
        return [
            eid
            for eid, elem in self.page_elements(page)
            if elem.get("type") == "figure"
            and eid not in self.read_as_text
            and not self._is_hidden(elem)
            and not str(self.figure_overrides.get(eid, {}).get("text") or "").strip()
        ]

    def _unheard(self, page: int) -> list[tuple[int, dict[str, Any]]]:
        """Elements given words, or a description, that the file as last made
        never speaks."""
        return [
            (eid, elem)
            for eid, elem in self.page_elements(page)
            if eid in self._untagged
            and eid not in self.read_as_text
            and not self._is_hidden(elem)
            and self._given_words(elem)
        ]

    def _replaced_but_unsaid(
        self, elem: dict[str, Any], read_back: ReadBack, headers_repeated: dict[int, list[dict[str, float]]]
    ) -> list[tuple[Any, dict[str, str]]]:
        """The words this element or its cells were given that the file does not
        say, each with the cell it is for: in the element or the cell itself, or
        on its page where it is not read alone. A header printed again where its
        table goes on is silent on purpose (see _take_in)."""
        eid, page = elem["_id"], self.readings[int(elem.get("page", 0))]
        said = [(elem, read_back.held.get(eid, page))]
        said += [
            (cell, read_back.cells.get((eid, cell["row"], cell["col"]), page))
            for cell in elem.get("cells") or []
            if not _in_boxes(cell.get("bbox"), headers_repeated.get(int(elem.get("page", 0)), []))
        ]
        return [
            (_place_in_table(owner), given)
            for owner, heard in said
            for given in _given_in(owner)
            # What is in a cell is written out as HTML.
            if _squeezed(given["spoken"]) not in _squeezed(unescape(without_marks(heard)))
        ]

    def _read_in_another_order(self, elem: dict[str, Any], read_back: ReadBack) -> dict[tuple[int, int, int], str]:
        """Each cell of a table whose words the file has in another order than a
        model wrote them in, and how it is read."""
        found = {}
        for cell in elem.get("cells") or []:
            at = (elem["_id"], cell["row"], cell["col"])
            if not cell.get("as_written") or str(cell.get("actual_text") or "").strip() or at not in read_back.cells:
                continue
            heard = without_marks(read_back.cells[at])
            said = " ".join(c.text for c in parse_table(f"<table><tr><td>{heard}</td></tr></table>").cells)
            if in_another_order(cell["as_written"], said):
                found[at] = said
        return found

    def out_of_order(self, page: int, was: dict[str, Any]) -> list[dict[str, Any]]:
        """The cells of the tables changed since an earlier snapshot of a page
        that are read in another order than they were written in."""
        before, now = {e["_id"]: e for e in was["elements"]}, dict(self.page_elements(page))
        return [
            {"id": eid, "row": row, "col": col, "is_read_as": said}
            for (eid, row, col), said in self._out_of_order.items()
            if eid in now and now[eid] != before.get(eid)
        ]

    def _unsaid_on(self, page: int) -> list[tuple[str, dict[str, str]]]:
        """Each replacement on this page that is not heard, and where it is."""
        now = {eid: elem for eid, elem in self.page_elements(page) if not self._is_hidden(elem)}
        return [
            (f"Element {eid}" + (f", row {owner['row']}, column {owner['col']}," if "row" in owner else ""), given)
            for eid, unsaid in self._unsaid.items()
            if eid in now
            for owner in (now[eid], *(now[eid].get("cells") or []))
            for given in _given_in(owner)
            if (_place_in_table(owner), given) in unsaid
        ]

    def _given_words(self, elem: dict[str, Any]) -> str:
        """What the plan says an element should be heard as, in place of what
        it holds."""
        described = elem.get("type") == "figure"
        given = self.figure_overrides.get(elem["_id"], {}).get("text") if described else elem.get("actual_text")
        return str(given or "").strip()

    def unfinished(self, pages: Iterable[int]) -> list[str]:
        """What a fixer still has to decide on these pages, as the plan stands."""
        left = []
        for page in pages:
            left += [
                f'Still never spoken: {_these_lines(holder, lines)}, "{_some(_text_of(lines).split())}". '
                f"{_what_to_do(holder)}"
                for holder, lines in self._unaccounted(page)
            ]
            left += [
                f"Picture {eid} has no description. Describe it, or mark it decorative."
                for eid in self._undescribed(page)
            ]
            left += self.given_but_unheard(page)
        return left

    def given_but_unheard(self, page: int) -> list[str]:
        """What a fixer gave this page to say that the file as last made never
        says, and what to do about it."""
        return [f"Element {eid} is never heard: {UNHEARD}" for eid, _ in self._unheard(page)] + [
            f'{where} does not say "{replaced["spoken"]}" for "{replaced["words"]}": {replaced["fix"]}'
            for where, replaced in self._unsaid_on(page)
        ]

    def _insert(self, page: int, elem: dict[str, Any], after_id: int | None) -> None:
        on_page = [i for i, e in enumerate(self.elements) if int(e.get("page", 0)) == page]
        after = next(
            (i for i in on_page if after_id is not None and self.elements[i]["_id"] == after_id), None
        )
        if after is not None:
            at = after + 1
        elif after_id is not None and after_id < 0 and on_page:
            at = on_page[0]
        else:
            spoken = [
                (i, box)
                for i in on_page
                if not self._is_hidden(self.elements[i])
                for box in _boxes_of(self.elements[i])
            ]
            place = place_by_position(elem["bbox"], spoken)
            if place is None:
                place = on_page[-1] + 0.5 if on_page else len(self.elements)
            at = math.ceil(place)
        self.elements.insert(at, elem)

    def handle_speak_text(
        self,
        line_ids: list[str],
        new_type: str,
        level: int | None = None,
        after_id: int | None = None,
    ) -> dict[str, Any]:
        """Give lines that have no element one of their own."""
        lines = [line for i in map(str, line_ids) if (line := self.line(i))]
        if not lines or len(lines) != len(line_ids):
            return {"ok": False, "error": self._unknown_lines(line_ids)}
        if len({line.page for line in lines}) != 1:
            return {"ok": False, "error": "Those lines are on different pages"}
        if new_type not in VALID_TYPES - {"artifact", "figure", "table"}:
            return {"ok": False, "error": f"Text can't be a {new_type}"}
        page = lines[0].page
        given = set(map(str, line_ids))
        others = {i: line for i, line in self._all_lines().items() if line.page == page and i not in given}
        # One box for lines that follow one another, and another where lines
        # that are not among these are printed between them.
        together: list[dict[str, float]] = []
        between: set[str] = set()
        for line in lines:
            joined = {
                side: (min if side in "lb" else max)(line.bbox[side], (together[-1] if together else line.bbox)[side])
                for side in "lbrt"
            }
            inside = {i for i, other in others.items() if _share_of(other.bbox, joined) > 0.5}
            if together and not inside:
                together[-1] = joined
            else:
                together.append(dict(line.bbox))
                between |= inside
        boxes = [
            self.frames()[page].to_docling(
                {side: value + (0.5 if side in "rt" else -0.5) for side, value in box.items()}
            )
            for box in together
        ]
        words = set(" ".join(line.text for line in lines).casefold().split())
        # What hid them would go on hiding them: text belongs to the smallest box.
        hiding = [
            e
            for _, e in self.page_elements(page)
            if isinstance(e.get("bbox"), dict)
            and self._is_hidden(e)
            and any(_share_of(e["bbox"], box) >= 0.8 for box in boxes)
        ]
        for elem in hiding:
            other = set(str(elem.get("text") or "").casefold().split()) - words
            if elem.get("type") == "artifact" and len(other) > 2:
                return {
                    "ok": False,
                    "error": (
                        f"Element {elem['_id']} hides these lines together with others. Include "
                        "all its lines, or change that element's type with update_elements."
                    ),
                }
        elem = {
            "_id": self._new_id(),
            "text": " ".join(line.text for line in lines),
            "page": page,
        }
        _set_boxes(elem, [{side: round(value, 2) for side, value in box.items()} for box in boxes])
        self._set_type(elem, new_type)
        self._set_level(elem, level)
        self._insert(page, elem, after_id)
        self._claimed.update(map(str, line_ids))
        drop = {e["_id"] for e in hiding if e.get("type") == "artifact"}
        self.elements[:] = [e for e in self.elements if e["_id"] not in drop]
        self._touched(page)
        return {"ok": True, "id": elem["_id"], "page": page, "type": new_type} | (
            {
                "read_as_one": f"These {len(lines)} lines are now one {new_type}, though others are printed "
                f"between them: {', '.join(sorted(between, key=lambda i: int(i.split(':')[1]))[:8])}. If each "
                "is a text of its own, split it with split_element."
            }
            if between
            else {}
        )

    def _unknown_lines(self, line_ids: list[str]) -> str:
        unknown = [i for i in map(str, line_ids) if self.line(i) is None]
        elements = [i for i in unknown if i.isdigit() and int(i) in self._by_id()]
        if elements:
            return (
                f"{elements} are element ids, for words that have an element. To leave an element "
                "silent, make it an artifact with update_elements and give the reason there."
            )
        return (
            f"{unknown} are not line ids from a never-spoken list. If those words are in no such "
            "list and in no element, the file holds no text for them: they are drawn as shapes, "
            "or part of an image. Use add_drawn_element with a box around them."
        )

    def _is_hidden(self, elem: dict[str, Any]) -> bool:
        return elem.get("type") == "artifact" or (
            elem.get("type") == "figure"
            and bool(self.figure_overrides.get(elem["_id"], {}).get("decorative"))
        )

    def handle_keep_silent(self, line_ids: list[str], reason: str) -> dict[str, Any]:
        """Record why visible text should not be spoken. A reviewer reads the reason."""
        given = list(map(str, line_ids))
        # A decorative picture has no description to speak of its text, so its lines are the page's own.
        loose = {
            i for eid, elem in self._by_id().items() if elem.get("type") == "figure" and self._is_hidden(elem)
            for i in self._lines_inside(eid)
        }
        if mine := [i for i in given if i in loose]:
            if len(reason.split()) < 3:
                return {"ok": False, "error": "Say why a listener loses nothing"}
            if not (made := self.handle_speak_text(mine, "paragraph"))["ok"]:
                return made
            self.handle_update_elements([{"id": made["id"], "silent_because": reason}])
            rest = [i for i in given if i not in loose]
            return self.handle_keep_silent(rest, reason) if rest else {"ok": True, "silent": len(mine)}
        if spoken := [
            eid for eid, inside in self.lines_in_pictures.items() if set(map(str, line_ids)) & set(inside)
        ]:
            return {
                "ok": False,
                "error": f"Figure {spoken[0]} speaks those lines, after its description. To stop all "
                "its text being spoken, set its text_in_description. To stop some of it, give those "
                "lines an element with add_element and make that an artifact.",
            }
        if silent := [
            eid for eid, behind in self.lines_behind_pictures.items() if set(map(str, line_ids)) & set(behind)
        ]:
            return {
                "ok": False,
                "error": f"Those lines are in figure {silent[0]}, and are spoken after its description "
                "unless its text_in_description is set.",
            }
        lines = [self.lines_by_id[i] for i in map(str, line_ids) if i in self.lines_by_id]
        if not lines or len(lines) != len(line_ids):
            return {"ok": False, "error": self._unknown_lines(line_ids)}
        if len(reason.split()) < 3:
            return {"ok": False, "error": "Say why a listener loses nothing"}
        for line in lines:
            self.kept_silent[line.page, line.text, self._line_id(line)] = reason.strip()
            self.edited_pages.add(line.page)
        self.edits_count += 1
        alone = {self._line_id(line): line for line in lines if self._only_here(line)}
        return {"ok": True, "silent": len(lines)} | (
            {"printed_on_no_other_page": list(_by_row(alone).values())} if alone else {}
        )

    def _part_of_page(self, page: int, box: list[float]) -> dict[str, float] | str:
        """The part of a page a model gave as [left, top, right, bottom] from
        0 to 1000 (see _box_shown), or why it is none."""
        if not 0 <= page < self.page_count:
            return f"Page {page + 1} out of range"
        if len(box) != 4:
            return "Give box as [left, top, right, bottom]"
        left, top, right, bottom = (max(0.0, min(1000.0, float(v))) for v in box)
        width, height = self._page_size(page)
        part = {
            "l": left * width / 1000,
            "r": right * width / 1000,
            "t": height - top * height / 1000,
            "b": height - bottom * height / 1000,
        }
        if part["r"] <= part["l"] or part["t"] <= part["b"]:
            return "That box is empty"
        return part

    def _drawn_in(self, page: int, box: list[float]) -> dict[str, float] | str:
        """The box around what is drawn in this part of a page and has no
        element of its own yet, or why there is none."""
        asked = self._part_of_page(page, box)
        return asked if isinstance(asked, str) else self._drawn_around(page, asked)

    def _drawn_around(self, page: int, asked: dict[str, float]) -> dict[str, float] | str:
        """The same, for a part of a page as a box in the plan's frame."""
        frame = self.frames()[page]
        taken = {
            eid: e["bbox"]
            for eid, e in self.page_elements(page)
            if isinstance(e.get("bbox"), dict)
            and (e.get("type") == "figure" or e.get("drawn_words"))
        }
        in_cells = [
            piece["bbox"]
            for _, e in self.page_elements(page)
            for cell in e.get("cells") or []
            for piece in cell.get("drawn") or []
        ]
        if any(_share_of(asked, other) >= 0.8 and _share_of(other, asked) >= 0.5 for other in in_cells):
            return "A table's cell already says what is drawn there."
        for eid, other in taken.items():
            if _share_of(asked, other) >= 0.8 and _share_of(other, asked) >= 0.5:
                return f"Element {eid} already covers that. Change it with update_elements."
        drawn = [
            found
            for found in (
                frame.to_docling(b)
                for b in _drawn_boxes_sync(self.input_pdf, page)
            )
            if _share_of(found, asked) >= 0.6
            and not any(_share_of(found, other) >= 0.9 for other in (*taken.values(), *in_cells))
        ]
        if not drawn:
            # A part of a scan, or of another larger image, is tagged by
            # itself (see tagger_content._image_region_targets). A see-through
            # one, such as another's shadow, is only spoken whole.
            for images in (_opaque_images_sync(self.input_pdf, page), _images_sync(self.input_pdf, page)):
                shown = [frame.to_docling(image) for image in images]
                image = max(shown, key=lambda box: _share_of(asked, box), default=None)
                if image is None or not _share_of(asked, image):
                    continue
                # A box drawn by eye may run past the image's edge.
                inside = {side: max(asked[side], image[side]) for side in ("l", "b")}
                inside |= {side: min(asked[side], image[side]) for side in ("r", "t")}
                return {side: round(value, 2) for side, value in inside.items()}
            return "Nothing without an element is drawn inside that box"
        return {
            "l": round(min(b["l"] for b in drawn) - 0.5, 2),
            "b": round(min(b["b"] for b in drawn) - 0.5, 2),
            "r": round(max(b["r"] for b in drawn) + 0.5, 2),
            "t": round(max(b["t"] for b in drawn) + 0.5, 2),
        }

    def handle_add_picture(
        self, page: int, box: list[float], alt_text: str, after_id: int | None = None
    ) -> dict[str, Any]:
        """Tag a picture on the page that has no element yet."""
        if not alt_text.strip():
            return {"ok": False, "error": "Give its description"}
        found = self._drawn_in(page, box)
        if isinstance(found, str):
            return {"ok": False, "error": found}
        elem: dict[str, Any] = {
            "_id": self._new_id(),
            "type": "figure",
            "text": "",
            "page": page,
            "bbox": found,
            "added_by_model": True,
        }
        self._number_figure(elem)
        self._insert(page, elem, after_id)
        self.figure_overrides[elem["_id"]] = {"text": alt_text.strip(), "decorative": False}
        self._touched(page)
        return {"ok": True, "id": elem["_id"], "page": page}

    def _drawn_element(self, page: int, piece: dict[str, Any]) -> dict[str, Any]:
        """An element for words the file holds no text for."""
        return {
            "_id": self._new_id(),
            "type": "paragraph",
            "text": piece["text"],
            "actual_text": piece["text"],
            "page": page,
            "bbox": piece["bbox"],
            "drawn_words": True,
            "added_by_model": True,
        }

    def handle_speak_drawn_words(
        self,
        page: int,
        box: list[float],
        words: str,
        new_type: str,
        level: int | None = None,
        after_id: int | None = None,
    ) -> dict[str, Any]:
        """Give words drawn as shapes, or part of an image, which the file
        holds no text for, an element that says them."""
        if not words.strip():
            return {"ok": False, "error": "Give the words exactly as drawn"}
        if new_type not in VALID_TYPES - {"artifact", "figure", "table"}:
            return {"ok": False, "error": f"Words can't be a {new_type}"}
        found = self._drawn_in(page, box)
        if isinstance(found, str):
            return {"ok": False, "error": found}
        elem = self._drawn_element(page, {"text": words.strip(), "bbox": found})
        self._set_type(elem, new_type)
        self._set_level(elem, level)
        self._insert(page, elem, after_id)
        self._touched(page)
        return {"ok": True, "id": elem["_id"], "page": page, "type": new_type}

    def handle_set_bookmark_plan(self, entries: list[dict[str, Any]]) -> dict[str, Any]:
        cleaned = []
        pc = self.page_count
        for item in entries:
            title = str(item.get("title") or "").strip()
            page = int(item.get("page", 0))
            level = max(1, min(6, int(item.get("level", 1))))
            if title and (pc == 0 or 0 <= page < pc):
                cleaned.append({"text": title, "page_index": page, "level": level})
        self.structure["bookmark_plan"] = cleaned
        self.edits_count += 1
        self.revision += 1
        return {"ok": True, "count": len(cleaned)}

    def _headings_now(self) -> list[dict[str, Any]]:
        return [h for page in sorted(self._headings) for h in self._headings[page]]

    def _settle_bookmarks(self) -> None:
        """Have the planned bookmarks say what the headings they name do now.
        A plan that is only the headings is no plan of its own, so that later
        headings are among the bookmarks too."""
        if not (planned := self.structure.get("bookmark_plan")):
            return
        headings = self._headings_now()
        entries = follow_headings(planned, headings)
        self.structure["bookmark_plan"] = [] if _as_bookmarks(entries) == _as_bookmarks(headings) else entries

    def handle_take_apart_table(
        self,
        elem_id: int,
        rows: list[int] | None,
        new_type: str | None = None,
        whole_rows: bool = False,
    ) -> dict[str, Any]:
        """Make a table's cells, or its rows, or those of some rows, elements of their own."""
        place = next((i for i, e in enumerate(self.elements) if e["_id"] == elem_id), None)
        table = {} if place is None else self.elements[place]
        if place is None or table.get("type") != "table" or not table.get("cells"):
            return {"ok": False, "error": f"Element {elem_id} is not a table with cells"}
        count = int(table.get("num_rows") or 0)
        taken = set(rows or range(count))
        if unknown := sorted(taken - set(range(count))):
            return {"ok": False, "error": f"No rows {unknown}: this table has rows 0 to {count - 1}."}
        cells = sorted(table["cells"], key=lambda c: (int(c.get("row", 0)), int(c.get("col", 0))))

        def rows_of(cell: dict[str, Any]) -> set[int]:
            top = int(cell.get("row", 0))
            return set(range(top, min(count, top + int(cell.get("row_span") or 1))))

        if cut := next((c for c in cells if rows_of(c) & taken and rows_of(c) - taken), None):
            return {
                "ok": False,
                "error": f"The cell at row {cut.get('row', 0)}, column {cut.get('col', 0)} is in rows "
                f"{sorted(rows_of(cut))}: give all of them or none.",
            }

        shared = {key: table[key] for key in ("page", "_docling_order", "lang") if key in table}
        made: list[dict[str, Any]] = []
        in_row: dict[int, list[int]] = {}
        kept = 0
        start = 0
        while start < count:
            end = start + 1
            while end < count and (end in taken) == (start in taken):
                end += 1
            here = [c for c in cells if start <= int(c.get("row", 0)) < end and _boxes_of(c)]
            if start in taken:
                for cell in here:
                    text, pieces = str(cell.get("text") or ""), cell.get("drawn") or []
                    for piece in pieces:
                        text = text.replace(piece["text"], "", 1)
                    if text.strip() or not pieces:
                        own = ("lang", "passages", "actual_text")
                        elem = shared | {key: cell[key] for key in own if cell.get(key)}
                        elem |= {"_id": self._new_id(), "type": "paragraph", "text": text.strip()}
                        _set_boxes(elem, _boxes_of(cell))
                        if [piece.get("type") for piece in cell.get("items") or []] == ["heading"]:
                            elem |= {"type": "heading", "level": cell["items"][0]["level"]}
                        made.append(elem)
                        in_row.setdefault(int(cell.get("row", 0)), []).append(elem["_id"])
                    made += [shared | self._drawn_element(int(table["page"]), piece) for piece in pieces]
            elif here:
                # What is said of the whole table goes with its first part.
                part = shared | {"_id": self._new_id()} if kept else dict(table)
                part.pop("extra_bboxes", None)
                if made:
                    part.pop("continues", None)
                    part.pop("row_continues", None)
                made.append(
                    part
                    | {
                        "type": "table",
                        "bbox": _around([(b["l"], b["b"], b["r"], b["t"]) for c in here for b in _boxes_of(c)]),
                        "num_rows": end - start,
                        "num_cols": table.get("num_cols"),
                        "cells": [
                            c | {"row": int(c.get("row", 0)) - start}
                            for c in cells
                            if start <= int(c.get("row", 0)) < end
                        ],
                        "table_decided": True,
                    }
                )
                kept += 1
            start = end
        self.elements[place : place + 1] = made
        self._touched(int(table.get("page", 0)))
        if whole_rows:
            for ids in in_row.values():
                if len(ids) > 1:
                    self.handle_merge_elements(ids, "paragraph")
            left = {e["_id"] for e in self.elements}
            made = [e for e in made if e["_id"] in left]
        if new_type in VALID_TYPES:
            words = {i for ids in in_row.values() for i in ids}
            for elem in made:
                if elem["_id"] in words:
                    self._set_type(elem, new_type)
        return {
            "ok": True,
            "elements": [
                {"id": e["_id"], "type": e["type"]}
                | ({"rows": e["num_rows"]} if e["type"] == "table" else {"text": e["text"][:80]})
                for e in made
            ],
        }

    async def handle_split_element(self, elem_id: int, parts: list[dict[str, Any]]) -> dict[str, Any]:
        """Split an element into parts in reading order, each starting at its
        ``starts_with``, each of its own type and level."""
        if len(parts) < 2:
            return {"ok": False, "error": "Give two parts or more."}
        if missing := [n for n, part in enumerate(parts[1:], 2) if not str(part.get("starts_with") or "").strip()]:
            return {
                "ok": False,
                "error": f"Nothing was split: parts {missing} have no `starts_with`. Give the first "
                "words of every part, copied from the element's text.",
            }
        needles = [str(part["starts_with"]) for part in parts[1:]]
        elem = next((e for e in self.elements if e["_id"] == elem_id), None)
        if elem is None:
            return {"ok": False, "error": f"Unknown element id {elem_id}"}
        if elem.get("type") == "table":
            return {
                "ok": False,
                "error": "A table's words are in its cells. take_apart_table makes its cells, or those "
                "of some rows, elements of their own; write_table can make several tables of it.",
            }
        if elem.get("type") == "figure" and not str(elem.get("text") or "").strip():
            return {
                "ok": False,
                "error": "A picture has no text of its own to split. If the file has text inside it, "
                "write_table with this id makes a table of that text, or several, and gives the words "
                "outside them elements of their own; add_element makes an element of the lines you name.",
            }
        text, spoken = str(elem.get("text") or ""), str(elem.get("actual_text") or "").strip()
        found = _cut_at(text, spoken or text, [needle.strip() for needle in needles])
        if isinstance(found, str):
            return {"ok": False, "error": f"Could not find {found!r} after the start of the part before it."}
        texts, says = (
            [words[start:end].strip() for start, end in pairwise([*at, len(words)])]
            for words, at in zip((text, spoken or text), found, strict=True)
        )
        if not all(texts) or not all(says):
            return {"ok": False, "error": "Split would produce an empty part"}

        page = int(elem.get("page", 0))
        shares: list[list[dict[str, float]]] = [[] for _ in texts]
        if boxes := _boxes_of(elem):
            frame = self.frames()[page]
            replaced = [
                p
                for p in elem.get("passages") or []
                if is_replaced(p) and not any(_runs_over(str(p["words"]), *pair) for pair in pairwise(texts))
            ]
            found_boxes = await to_thread(
                _split_boxes_sync,
                self.input_pdf,
                page,
                [frame.to_user_space(box) for box in boxes],
                texts,
                [[frame.to_user_space(line) for line in p["boxes"]] for p in replaced],
            )
            if not all(found_boxes):
                said = "; ".join(f'"{p["words"]}", spoken as "{p["spoken"]}"' for p in replaced)
                return {
                    "ok": False,
                    "error": "Nothing was split, because these words are spoken as one piece and a part "
                    f"would be left with none of its own: {said}. Split where they begin or end, or first "
                    "take that back by replacing the words with themselves.",
                }
            shares = [[frame.to_docling(box) for box in share] for share in found_boxes]

        # Another page's fixer may have edited the list while boxes were measured.
        pos = next((i for i, e in enumerate(self.elements) if e is elem), None)
        if pos is None:
            return {"ok": False, "error": f"Element {elem_id} was changed meanwhile"}
        made = []
        for number, (part, own_text, says_now, share) in enumerate(zip(parts, texts, says, shares, strict=True)):
            new = copy.deepcopy(elem) | {"text": own_text}
            # Which part a form field is in shows from where it is printed.
            new.pop(ANNOUNCES, None)
            new.pop(ANNOUNCED_AFTER, None)
            if number:
                new["_id"] = self._new_id()
                new.pop("figure_index", None)
                new.pop("begins_list", None)
                if new.get("continued_ref"):
                    # The first part belongs to the page before, the rest to the next.
                    new["starts_here"] = True
            if number < len(parts) - 1:
                new.pop("ends_here", None)
            _set_boxes(new, share)
            self._set_type(new, str(part["type"]))
            self._set_level(new, part.get("level"))
            if spoken:
                self._say_instead(new, says_now)
            elif elem_id in self._as_printed:
                self._as_printed.add(new["_id"])
            made.append(new)
        _share_passages(elem.get("passages") or [], made)
        self.elements[pos : pos + 1] = made
        self._touched(page)
        result: dict[str, Any] = {
            "ok": True,
            "parts": [{"id": new["_id"], "type": new["type"], "text": said_for(new)[:100]} for new in made],
        }
        opening = str(parts[0].get("starts_with") or "").strip()
        if not text.strip().lower().startswith(opening.lower()):
            result["note"] = (
                f"The first part begins where the element does, at {text.strip()[:40]!r}, not at {opening!r}."
            )
        return result

    def handle_merge_elements(
        self, ids: list[int], new_type: str | None = None, level: int | None = None
    ) -> dict[str, Any]:
        ids = list(dict.fromkeys(ids))
        if len(ids) < 2:
            return {
                "ok": False,
                "error": "Give the ids of two or more different elements. What a single one is, is set with update_elements.",
            }
        id_map = self._by_id()
        if any(i not in id_map for i in ids):
            return {"ok": False, "error": "Unknown id in merge"}
        targets = [id_map[i] for i in ids]
        pages = {int(e.get("page", 0)) for e in targets}
        if len(pages) != 1:
            return {"ok": False, "error": f"Different pages: {sorted(pages)}"}
        page = next(iter(pages))
        keep_id, drop_ids = ids[0], set(ids[1:])
        merged = id_map[keep_id]
        becomes = new_type if new_type in VALID_TYPES else None
        if tables := [e["_id"] for e in targets if e.get("type") == "table" and e.get("cells")]:
            if becomes in {None, "table"}:
                return {
                    "ok": False,
                    "error": f"Element {tables[0]} is a table, whose words are in its cells. To put the others in "
                    "it, or make one table of several, use write_table with all the ids. To speak them all as "
                    "plain text, give the `type` that is.",
                }
        elif becomes == "table":
            return {"ok": False, "error": "None of these has cells. Make a table of them with write_table."}
        pictures = [e["_id"] for e in targets if e.get("type") == "figure"]
        if pictures and (becomes or merged.get("type")) != "figure":
            return {
                "ok": False,
                "error": f"Element {pictures[0]} is a picture, and would no longer be heard. Join text to a "
                "picture by giving the picture first, or leave the picture out.",
            }
        unsaid = [
            {"id": i, "alt_text": text}
            for i in ids[1:]
            if (text := str(self.figure_overrides.get(i, {}).get("text") or "").strip())
        ]
        for elem in targets[1:]:
            self._join_overleaf(merged, elem)
        if not all(e["_id"] in self._as_printed or e.get("actual_text") for e in targets):
            self._as_printed.discard(keep_id)
        _join_spoken(merged, targets)
        merged["text"] = " ".join(
            str(e.get("text") or "").strip() for e in targets if str(e.get("text") or "").strip()
        )
        # Each keeps its own boxes: one around them all could take in a neighbor.
        _set_boxes(merged, [box for e in targets for box in _boxes_of(e)])
        if new_type and new_type in VALID_TYPES:
            self._set_type(merged, new_type)
        self._set_level(merged, level)
        self.elements[:] = [e for e in self.elements if e["_id"] not in drop_ids]
        self._touched(page)
        return {"ok": True, "merged_id": keep_id, "dropped_ids": sorted(drop_ids)} | (
            {
                "no_longer_described": {
                    "pictures": unsaid,
                    "why": f"They are part of picture {keep_id} now, and only its alt_text is heard.",
                }
            }
            if unsaid else {}
        )

    def export_clean_plan(
        self, *, with_ids: bool = False
    ) -> tuple[dict[str, Any], list[dict[str, Any]], list[AltTextResult]]:
        """The structure for the tagger, its alt texts, and one result per figure."""
        clean_structure = copy.deepcopy(self.structure)
        _join_continued(clean_structure.get("elements", []))
        alt_dicts: list[dict[str, Any]] = []
        alt_results: list[AltTextResult] = []
        for e in clean_structure.get("elements", []):
            eid = e.pop("_id")
            e.pop("silent_because", None)
            if with_ids:
                e["plan_id"] = eid
            fig_idx = e.get("figure_index")
            if not isinstance(fig_idx, int) or e.get("type") not in {"figure", "artifact"}:
                # A picture re-read as text or a table needs no description.
                continue
            ov = self.figure_overrides.get(eid, {})
            text = str(ov.get("text") or "").strip()
            if e["type"] == "artifact" or ov.get("decorative"):
                alt_dicts.append(
                    {"figure_index": fig_idx, "status": "rejected", "decorative": True, "text": ""}
                )
                status, action, confidence = FigureStatus.DECORATIVE, "mark_decorative", "high"
                text = ""
            elif text:
                alt_dicts.append(
                    {"figure_index": fig_idx, "status": "approved", "decorative": False, "text": text}
                )
                status, action, confidence = FigureStatus.DESCRIPTION, "set_alt_text", "high"
            else:
                status, action, confidence = FigureStatus.NEEDS_DESCRIPTION, "set_alt_text", "low"
            alt_results.append(
                AltTextResult(
                    figure_index=fig_idx,
                    generated_text=text,
                    status=status,
                    suggested_action=action,
                    confidence=confidence,
                    # The others are listed too, and a person can change them.
                    reviewable=status is FigureStatus.NEEDS_DESCRIPTION,
                )
            )
        clean_structure["figures_count"] = sum(
            e.get("type") == "figure" for e in clean_structure.get("elements", [])
        )
        return clean_structure, alt_dicts, alt_results

    async def read_back(self) -> None:
        """Make the pages whose plan has changed, and read what they say.

        Fixers working at the same time share one file: whoever asks while it
        is being made waits, and is served by it if it holds their changes.
        """
        wanted = self.revision
        async with self._making:
            if self._read_revision < wanted:
                await self._make(check=False)

    async def handle_compile_and_verify(
        self, *, adopt: bool = False, whole_words: Awaitable[list[str]] | None = None
    ) -> dict[str, Any]:
        """Make the real file, read it back, and check it: the PDF/UA rules,
        and that its pages still look the same. The first time, ``adopt`` what
        the file already says of itself, and the ``whole_words`` among those it
        breaks at the end of a line."""
        async with self._making:
            if adopt:
                await to_thread(self._adopt_author_tags)
            await self._make(check=True, adopt=adopt, whole_words=whole_words)
        assert self.last_verify is not None
        return self.last_verify

    async def _make(
        self, *, check: bool, adopt: bool = False, whole_words: Awaitable[list[str]] | None = None
    ) -> None:
        with tempfile.TemporaryDirectory(prefix="model-led-verify-") as tmpdir:
            out_pdf = Path(tmpdir) / "compiled.pdf"
            if not self._page_letters:
                self._page_letters = [_letters(words) for words in await to_thread(words_by_page, self.input_pdf)]

            async def tag(only_pages: set[int] | None = None) -> TaggingResult:
                return await tag_pdf(
                    input_path=self.input_pdf,
                    output_path=out_pdf,
                    structure_json=structure,
                    alt_texts=alts,
                    original_filename=self.original_filename,
                    only_pages=only_pages,
                    source=self.source,
                )

            if adopt:
                structure, alts, _ = self.export_clean_plan(with_ids=True)
                draft = await tag()
                self._adopt_table_headers(draft.table_headers)
                self._adopt_beyond_cells(draft.beyond_cells)
                self._same_picture = await to_thread(
                    _same_pictures_sync, self.input_pdf, [e for e in self.elements if e.get("type") == "figure"]
                )
                await to_thread(self.adopt_page_plans, draft.page_plans)
                if whole_words is not None:
                    self.structure["whole_words"] = await whole_words
            # Others may go on editing while this is made.
            revision, claimed = self.revision, set(self._claimed)
            share_header_columns(
                {page: [e for _, e in self.page_elements(page)] for page in range(self.page_count)},
                self.frames(),
            )
            structure, alts, _ = self.export_clean_plan(with_ids=True)
            made_from = {eid: _held_by(elem) for eid, elem in self._by_id().items()}
            keys = _page_keys(structure, alts, self.page_count)
            only = None
            if self._page_keys and not check:
                only = {
                    page
                    for page, (key, was) in enumerate(zip(keys, self._page_keys, strict=True))
                    if key != was
                }
                only |= _read_with(only, structure["elements"], alts)
            if only == set():
                self._read_revision = revision
                self._settle_bookmarks()
                self.bookmarks = self._bookmarks_now()
                return
            tagged = await tag(only)
            read_back, checked = await asyncio.gather(
                to_thread(_read_back_sync, out_pdf, None if only is None else tagged.pages_tagged),
                self._check(out_pdf) if check else asyncio.sleep(0),
            )
        made = tagged.pages_tagged
        wordless = await to_thread(self._find_wordless, made)
        inside, behind = await asyncio.gather(
            to_thread(self._read_in_pictures, tagged.text_in_figures),
            to_thread(self._read_in_pictures, tagged.text_behind_figures),
        )
        self._take_in(read_back, made, tagged.headers_repeated)
        on_page = {eid: int(elem.get("page", 0)) for eid, elem in self._by_id().items()}
        self.heard = {i: said for i, said in self.heard.items() if on_page.get(i, -1) not in made} | read_back.held
        self.heard_in_cells = {
            at: said for at, said in self.heard_in_cells.items() if on_page.get(at[0], -1) not in made
        } | read_back.cells
        self.lines_in_pictures, self.lines_behind_pictures = (
            {
                eid: lines
                for eid, lines in before.items()
                if any(line.page not in made for line in lines.values())
            }
            | {eid: {self._line_id(line): line for line in lines} for eid, lines in now.items()}
            for before, now in (
                (self.lines_in_pictures, inside), (self.lines_behind_pictures, behind),
            )
        )
        self._claimed -= claimed
        self._page_keys = keys
        self._adopt_lines_left_over(tagged.page_plans, structure["elements"], made_from)
        self._take_in_words(read_back.held, made, made_from)
        self._bulleted |= read_back.bulleted
        if self.revision == revision:
            structure, alts, _ = self.export_clean_plan(with_ids=True)
            self._page_keys = _page_keys(structure, alts, self.page_count)
        as_text = set(tagged.figures_read_as_text)
        elsewhere = {eid for eid, e in self._by_id().items() if int(e.get("page", 0)) not in made}
        self.read_as_text = (self.read_as_text & elsewhere) | {
            e["_id"] for e in self.elements
            if e.get("type") == "figure" and e.get("figure_index") in as_text
        }
        self.wordless = (self.wordless & elsewhere) | wordless
        self._untagged = (self._untagged & elsewhere) | {
            eid
            for eid, elem in self._by_id().items()
            if eid in made_from and not elem.get("continued_ref")
            and int(elem.get("page", 0)) in made and eid not in read_back.held
        }
        self._unsaid = {eid: words for eid, words in self._unsaid.items() if eid in elsewhere} | {
            eid: unsaid
            for eid, elem in self._by_id().items()
            if eid not in elsewhere and made_from.get(eid) == _held_by(elem)
            and (unsaid := self._replaced_but_unsaid(elem, read_back, tagged.headers_repeated))
        }
        self._out_of_order = {at: said for at, said in self._out_of_order.items() if at[0] in elsewhere}
        for eid, elem in self._by_id().items():
            if eid not in elsewhere and made_from.get(eid) == _held_by(elem):
                self._out_of_order |= self._read_in_another_order(elem, read_back)
        self._read_revision = revision
        self._makes += 1
        for page in made:
            self._headings[page] = [h for h in tagged.headings if h["page_index"] == page]
        self._settle_bookmarks()
        # A file with only some pages made has only their headings for bookmarks.
        whole = len(made) == self.page_count
        self.bookmarks = read_back.bookmarks if whole else self._bookmarks_now()
        if checked is not None:
            self._checked_revision = revision
            self.last_verify = self._verdict(*checked, read_back)

    def _bookmarks_now(self) -> list[dict[str, Any]]:
        return _as_bookmarks(
            _bookmark_plan_entries(self.structure.get("bookmark_plan"), self.page_count) or self._headings_now()
        )

    async def _check(self, out_pdf: Path) -> tuple[ValidationResult, dict[str, Any]]:
        return await asyncio.gather(
            validate_pdf(
                pdf_path=out_pdf,
                verapdf_path=self.settings.verapdf_path,
                flavour=self.settings.verapdf_flavour,
                timeout_seconds=self.settings.subprocess_timeout_validation,
            ),
            to_thread(_check_visual_fidelity_sync, self.input_pdf, out_pdf),
        )

    def _take_in(
        self, read_back: ReadBack, made: set[int],
        headers_repeated: dict[int, list[dict[str, float]]] | None = None,
    ) -> None:
        def updated[T](now: list[T], new: list[T]) -> list[T]:
            return [new[page] if page in made else now[page] for page in range(len(new))]

        def repeat(line: UnspokenLine) -> UnspokenLine:
            # A table's header row printed again where it goes on is silent on
            # purpose (see tagger_table_structure): its headers were given once.
            boxes = (headers_repeated or {}).get(line.page, [])
            if line.kind == "unexplained" and _in_boxes(line.bbox, boxes):
                return replace(line, kind="repeated_header")
            return line

        self.readings = updated(self.readings, read_back.readings)
        self._unspoken = updated(
            self._unspoken, [[repeat(line) for line in lines] for lines in read_back.silent]
        )
        self.silent = with_running_lines(self._unspoken)
        self._silent_on = Counter(text for lines in self.silent for text in {line.text for line in lines})
        self.annotations = updated(self.annotations, read_back.annotations)
        self.undescribed_on = (self.undescribed_on - made) | {
            f["page"] for f in read_back.figures if not f["alt"] and f["page"] is not None
        }
        self.lines_by_id = {}
        for line in (line for lines in self.silent for line in lines if line.kind == "unexplained"):
            self.lines_by_id[self._line_id(line)] = line

    def _take_in_words(
        self, held: dict[int, str], made: set[int], made_from: dict[int, str]
    ) -> None:
        """Have each element's text be what it speaks. The layout step's text
        can be of other words than those in its box: without an item's number,
        a whole paragraph where this page has its end, or the line above."""
        for eid, elem in self._by_id().items():
            if (
                elem.get("type") not in LINK_TEXT_ELEMENT_TYPES - {"formula"}
                or int(elem.get("page", 0)) not in made
                or elem.get("continued_ref")
                or str(elem.get("actual_text") or "").strip()
                or made_from.get(eid) != _held_by(elem)
            ):
                continue
            words = " ".join(without_marks(held.get(eid, "")).split())
            if elem["type"] in {"heading", "list_item"}:
                words = re.sub(r"^(?:#+|-) ", "", words)
            elem["text"] = words

    def _line_id(self, line: UnspokenLine) -> str:
        where = _drawn_where(line)
        if where not in self._line_ids:
            self._line_ids[where] = f"{line.page + 1}:{self._lines_numbered[line.page]}"
            self._lines_numbered[line.page] += 1
        return self._line_ids[where]

    def _read_in_pictures(
        self, boxes: dict[int, list[dict[str, float]]]
    ) -> dict[int, list[UnspokenLine]]:
        pages = {eid: int(elem.get("page", 0)) for eid, elem in self._by_id().items()}
        with PdfiumText(self.input_pdf) as words:
            return {
                eid: in_rows([
                    UnspokenLine(pages[eid], text, box, "in_picture", words.turn_in(pages[eid], box))
                    for box in lines
                    if (text := words.in_boxes(pages[eid], [box]).strip())
                ])
                for eid, lines in boxes.items()
                if eid in pages
            }

    def _verdict(
        self, validation: ValidationResult, pictures: dict[str, Any], read_back: ReadBack
    ) -> dict[str, Any]:
        # Fonts are repaired after this step, so their rules are not judged here.
        failures = [
            v for v in validation.violations
            if v.severity == "error" and "-7.21." not in v.rule_id
        ]
        headings = self.outline()
        levels = [h["level"] for h in headings]
        return {
            "ok": True,
            "verapdf": {
                "compliant": validation.compliant,
                "error": validation.error,
                "non_font_failed_checks": sum(v.count or 1 for v in failures),
                "failed_rules": [
                    {"rule": v.rule_id, "description": v.description[:200], "count": v.count}
                    for v in failures[:10]
                ],
            },
            "visual_fidelity": pictures,
            "screen_reader": {
                "headings_count": len(headings),
                "headings": headings,
                "has_h1": 1 in levels,
                "skipped_heading_levels": [
                    f"H{a}->H{b}" for a, b in zip(levels, levels[1:]) if b > a + 1
                ],
                "figures_count": len(read_back.figures),
                "undescribed_figures": sum(1 for f in read_back.figures if not f["alt"]),
                "undescribed_on_pages": sorted(self.undescribed_on),
                "figures": read_back.figures,
            },
        }

    def undecided_note(self, page: int | None = None) -> list[dict[str, Any]]:
        return [
            {"page": on, "hidden_by_element": holder, "printed_on_no_other_page": alone, "lines": _by_row(lines)}
            for (on, holder, alone), lines in self._never_spoken(page).items()
        ]

    def _never_spoken(self, page: int | None) -> dict[tuple[int, int | None, bool], dict[str, UnspokenLine]]:
        """The same lines, by page, by the silent element that holds them, and
        by whether another page has them too."""
        found: dict[tuple[int, int | None, bool], dict[str, UnspokenLine]] = defaultdict(dict)
        for key, line in self.undecided_lines(page).items():
            holder = self._hidden_over(line)
            found[line.page, holder["_id"] if holder else None, self._only_here(line)][key] = line
        return dict(found)

    def _unaccounted(self, page: int | None = None) -> list[tuple[int | None, dict[str, UnspokenLine]]]:
        """The same lines, those to decide on together: all that one silent
        element holds, and those in no element that come one after another."""
        found: dict[tuple[int, int], tuple[int | None, dict[str, UnspokenLine]]] = {}
        alone = 0
        for key, line in self.undecided_lines(page).items():
            holder = self._hidden_over(line)
            alone += holder is not None
            group = (line.page, -alone) if holder is None else (line.page, holder["_id"] + 1)
            found.setdefault(group, (holder["_id"] if holder else None, {}))[1][key] = line
        return list(found.values())

    def found_by_checks(self, places: Collection[int | None] | None = None) -> list[Problem]:
        """What the file itself shows to be wrong, in all of it or in these
        ``places``, None for the document as a whole: what it says, as last
        read back, and what the full check found if nothing has changed since."""
        verify = {} if self.unchecked else self.last_verify or {}
        standard = verify.get("verapdf") or {}
        pictures = verify.get("visual_fidelity") or {}
        if places is None:
            places = [*range(self.page_count), None]
        pages = sorted(page for page in set(places) if page is not None)
        problems = [
            Problem(
                page=next(iter(lines.values())).page,
                kind="missing_text",
                quote=_text_of(lines),
                problem=f"This is on the page but never spoken: {_these_lines(holder, lines)}.",
                fix=_what_to_do(holder),
                models={CHECKS},
            )
            for page in pages
            for holder, lines in self._unaccounted(page)
        ]
        problems += [
            Problem(
                page=page,
                kind="picture",
                quote="",
                problem="A picture on this page has no description.",
                fix="Describe it, or mark it decorative.",
                models={CHECKS},
            )
            # A picture drawn as shapes is in the file only once it is described.
            for page in pages
            if page in self.undescribed_on or self._undescribed(page)
        ]
        problems += [
            Problem(
                page=page,
                kind="picture" if elem.get("type") == "figure" else "missing_text",
                quote=self._given_words(elem)[:200],
                problem=f"The words given to element {eid} are never heard.",
                fix=UNHEARD,
                models={CHECKS},
            )
            for page in pages
            for eid, elem in self._unheard(page)
        ]
        problems += [
            Problem(
                page=page,
                kind="wrong_words",
                quote="; ".join(unread[:10]),
                problem=f"The file gives {len(unread)} of the printed characters here no meaning, shown as "
                f"{NO_MEANING}, so nothing is heard for them.",
                fix="Give each the words or the sign that the page prints there, with replace_words, or silence it "
                "there if it only decorates.",
                models={CHECKS},
            )
            for page in pages
            if (unread := _around_unreadable(self.reading(page)))
        ]
        problems += [
            Problem(
                page=page,
                kind="missing_text",
                quote=replaced["words"],
                problem=f'{where} was to say "{replaced["spoken"]}" for this, and the file does not.',
                fix=replaced["fix"],
                models={CHECKS},
            )
            for page in pages
            for where, replaced in self._unsaid_on(page)
        ]
        problems += [
            Problem(
                page=None,
                kind="standard",
                quote=rule["rule"],
                problem=f"The PDF/UA check failed: {rule['description']}",
                fix="",
                models={CHECKS},
            )
            for rule in (standard.get("failed_rules") or [] if None in places else [])
        ]
        if pictures and not pictures.get("zero_diff", True):
            problems += [
                Problem(
                    page=page,
                    kind="appearance",
                    quote="",
                    problem="The page no longer looks the same as in the original file.",
                    fix="Undo the change to this page that did it.",
                    models={CHECKS},
                )
                for page in pictures.get("diff_pages") or [None]
                if page in places
            ]
        return problems
