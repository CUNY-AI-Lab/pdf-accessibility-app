"""Step 3: Extract document structure using IBM Docling."""

from __future__ import annotations

import base64
import io
import logging
import re
import subprocess
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass, field
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any

from app.config import get_settings
from app.pdfium_guard import PDFIUM_LOCK
from app.pipeline.docling_io import (
    DoclingConversion,
    LocalDoclingConversion,
)
from app.pipeline.docling_io import (
    _docling_serve_request as _docling_serve_request,
)
from app.pipeline.docling_io import (
    _is_retryable_docling_serve_error as _is_retryable_docling_serve_error,
)
from app.pipeline.document_title import select_document_title
from app.pipeline.language import (
    detect_language as _detect_language,
)
from app.pipeline.language import (
    normalize_lang_tag as _normalize_lang_tag,
)
from app.pipeline.page_orientation import SidewaysPage, elements_to_shown, upright_copy
from app.pipeline.subprocess_utils import run_bounded
from app.services.runtime_paths import enriched_subprocess_env, resolve_binary
from app.services.thread_work import owned_thread_work, to_thread

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from PIL import Image

TOC_HEADING_TEXTS = {
    "contents",
    "table of contents", "tabla de contenidos", "tabla de contenido", "índice de contenidos",
    "table des matières", "sommaire", "inhaltsverzeichnis", "inhoudsopgave",
    "sommario", "sumário", "оглавление", "目录", "目錄", "目次", "목차", "فهرس المحتويات",
}
TOC_TRAILING_PAGE_RE = re.compile(
    r"(?:\.{2,}\s*|(?:\.\s*){2,}|\s{2,}|\t+)(?:\d+|[ivxlcdm]+)\s*$|(?:\s+)(?:\d+)\s*$",
    re.IGNORECASE,
)
TITLE_SPACED_CAPS_RE = re.compile(r"\b(?:[A-Z]\s+){2,}[A-Z](?:\s+\d+)*\b")
TITLE_TABLE_CAPTION_RE = re.compile(r"^(?:table|figure)\s+\d+\s*[:.]", re.IGNORECASE)
TOC_GROUP_HEADING_EXCLUDE = {
    "page",
    "lists",
}


@dataclass
class FigureInfo:
    index: int
    path: Path
    caption: str | None = None
    page: int | None = None
    bbox: dict | None = None
    classification: str | None = None


@dataclass
class StructureResult:
    document_json: dict
    figures: list[FigureInfo] = field(default_factory=list)
    processed_pdf_path: Path | None = None
    page_count: int = 0
    headings_count: int = 0
    tables_count: int = 0
    figures_count: int = 0


def ensure_figure_images(
    pdf_path: Path, structure: dict, figures: list[FigureInfo], figures_dir: Path,
) -> list[FigureInfo]:
    """Keep a candidate for every extracted figure, even if Docling omitted its image.

    A missing crop must not silently remove a figure from semantic analysis.
    Render it from the source page, or retain a missing-path candidate so its
    unresolved description remains visible to the review and release checks.
    A Docling image that shows much less than the page does is replaced by
    the page's own rendering (see _show_figures_as_the_page_does).
    """
    from app.services.pdf_preview import render_bbox_preview_png_bytes

    by_index = {figure.index: figure for figure in figures}
    _show_figures_as_the_page_does(
        pdf_path,
        [figure for figure in figures if figure.path.is_file()],
    )
    figures_dir.mkdir(parents=True, exist_ok=True)
    for elem in structure.get("elements", []):
        index, page = elem.get("figure_index"), elem.get("page")
        if elem.get("type") != "figure" or not isinstance(index, int):
            continue
        figure = by_index.get(index)
        if figure is None:
            figure = FigureInfo(
                index=index, path=figures_dir / f"figure_{index}.png",
                page=page, bbox=elem.get("bbox"), caption=elem.get("caption"),
            )
            by_index[index] = figure
        if figure.path.is_file() or not isinstance(page, int) or page < 0:
            continue
        if not isinstance(figure.bbox, dict):
            continue
        try:
            figure.path.write_bytes(render_bbox_preview_png_bytes(
                pdf_path, page + 1, figure.bbox, highlight=False, crop_margin_points=0,
            ))
        except Exception:
            logger.warning("Could not recover figure %s crop", index, exc_info=True)
    return sorted(by_index.values(), key=lambda figure: figure.index)


# Docling's renderer draws some images without their soft masks or
# transparency groups, so a photo can come back as a flat or graded block of
# colour, and the model then calls it blank or decorative. A figure image
# with less than this share of the detail the page shows in the same box, at
# any of the FIGURE_DETAIL_SIDES, is replaced by the page's own rendering.
FIGURE_IMAGE_DETAIL_SHARE = 0.5
# A flat block shows none of the page's edges at 64 px. A layered scan (mixed
# raster content) draws its text as a masked foreground image over a
# background in which the text is smudged out; Docling's image can show only
# that background. Its smudges keep the layout's edges at 64 px, but not the
# letter strokes, which show at 256 px.
FIGURE_DETAIL_SIDES = (64, 256)
# Docling renders figure images at images_scale 2.0.
FIGURE_RENDER_SCALE = 2.0
FIGURE_RENDER_MAX_SIDE = 4000


def _image_detail(image: Image.Image, side: int = 64) -> float:
    """Mean edge strength of an image seen at side x side pixels; 0 for one colour."""
    from PIL import Image as PILImage
    from PIL import ImageFilter, ImageStat

    small = image.convert("L").resize((side, side), PILImage.Resampling.BOX)
    edges = small.filter(ImageFilter.FIND_EDGES).crop((1, 1, side - 1, side - 1))
    return ImageStat.Stat(edges).mean[0]


def _show_figures_as_the_page_does(pdf_path: Path, figures: list[FigureInfo]) -> None:
    """Replace each figure image that shows much less than its page region.

    Boxes are in Docling's frame, the page as displayed with the origin at the
    bottom left, which is the frame pdfium renders. Each page is rendered once.
    Anything that cannot be read or rendered keeps Docling's image.
    """
    by_page: dict[int, list[FigureInfo]] = {}
    for figure in figures:
        if isinstance(figure.page, int) and figure.page >= 0 and isinstance(figure.bbox, dict):
            by_page.setdefault(figure.page, []).append(figure)
    if not by_page:
        return
    try:
        import pypdfium2 as pdfium
        from PIL import Image as PILImage

        document = pdfium.PdfDocument(str(pdf_path))
    except Exception:
        logger.warning("Could not open the PDF to check figure images", exc_info=True)
        return
    try:
        for page_index, page_figures in sorted(by_page.items()):
            try:
                if page_index >= len(document):
                    continue
                page = document[page_index]
                try:
                    scale = min(
                        FIGURE_RENDER_SCALE,
                        FIGURE_RENDER_MAX_SIDE / max(*page.get_size(), 1.0),
                    )
                    bitmap = page.render(scale=scale, draw_annots=False)
                    try:
                        rendered = bitmap.to_pil().convert("RGB")
                    finally:
                        bitmap.close()
                finally:
                    page.close()
            except Exception:
                logger.warning(
                    "Could not render page %s to check figure images", page_index + 1, exc_info=True
                )
                continue
            for figure in page_figures:
                try:
                    bbox = figure.bbox or {}
                    box = (
                        max(0, round(float(bbox["l"]) * scale)),
                        max(0, round(rendered.height - float(bbox["t"]) * scale)),
                        min(rendered.width, round(float(bbox["r"]) * scale)),
                        min(rendered.height, round(rendered.height - float(bbox["b"]) * scale)),
                    )
                    if box[2] - box[0] < 2 or box[3] - box[1] < 2:
                        continue
                    region = rendered.crop(box)
                    with PILImage.open(figure.path) as image:
                        shown = image.convert("L")
                    for side in FIGURE_DETAIL_SIDES:
                        shown_detail = _image_detail(shown, side)
                        page_detail = _image_detail(region, side)
                        if shown_detail < FIGURE_IMAGE_DETAIL_SHARE * page_detail:
                            region.save(figure.path, format="PNG")
                            logger.info(
                                "Figure %s: Docling's image shows less than the page "
                                "(detail %.1f of %.1f at %s px); using the page's rendering",
                                figure.index,
                                shown_detail,
                                page_detail,
                                side,
                            )
                            break
                except Exception:
                    logger.warning("Could not check figure %s image", figure.index, exc_info=True)
    finally:
        document.close()


def _normalize_native_toc(node: Any) -> dict[str, Any] | None:
    """Convert a docling-parse table-of-contents tree into plain JSON-safe dicts."""
    if node is None:
        return None
    if hasattr(node, "model_dump"):
        data = node.model_dump()
    elif isinstance(node, dict):
        data = node
    else:
        return None

    text = " ".join(str(data.get("text") or "").split()).strip()
    orig = " ".join(str(data.get("orig") or "").split()).strip()
    marker = " ".join(str(data.get("marker") or "").split()).strip()
    children: list[dict[str, Any]] = []
    for child in data.get("children") or []:
        normalized_child = _normalize_native_toc(child)
        if normalized_child is not None:
            children.append(normalized_child)

    normalized: dict[str, Any] = {"text": text, "children": children}
    if orig:
        normalized["orig"] = orig
    if marker:
        normalized["marker"] = marker
    if text or children:
        return normalized
    return None


def _extract_native_toc_from_pdf(pdf_path: Path) -> dict[str, Any] | None:
    """Read the parser-native TOC tree when the source PDF exposes one."""
    try:
        from app.pipeline.docling_pages import open_pages
    except ImportError as exc:
        # docling-parse is an optional dependency; absence is expected in some
        # deployments (e.g. slim images without the native parser).
        logger.debug("docling-parse unavailable; skipping native TOC extraction: %s", exc)
        return None

    try:
        parser_doc = open_pages(pdf_path)
        try:
            native_toc = parser_doc.get_table_of_contents()
        finally:
            if hasattr(parser_doc, "unload"):
                parser_doc.unload()
    except Exception as exc:
        logger.info("Native TOC extraction unavailable for %s: %s", pdf_path.name, exc)
        return None

    normalized = _normalize_native_toc(native_toc)
    if not normalized or not normalized.get("children"):
        return None
    return normalized


def _resolve_ref(doc_dict: dict, ref: str):
    """Resolve a JSON pointer like '#/texts/0' into the actual item from doc_dict."""
    if not ref or not ref.startswith("#/"):
        return None
    parts = ref[2:].split("/")
    obj = doc_dict
    for part in parts:
        if isinstance(obj, dict):
            obj = obj.get(part)
        elif isinstance(obj, list):
            try:
                obj = obj[int(part)]
            except (ValueError, IndexError):
                return None
        else:
            return None
        if obj is None:
            return None
    return obj


def _walk_body_tree(doc_dict: dict) -> list[dict]:
    """Walk the body tree in reading order and return a flat list of content items.

    Docling stores document structure as a tree rooted at doc_dict["body"],
    with children referenced via JSON pointers. We do a depth-first traversal
    to get elements in reading order, which maps directly to PDF structure order.
    A picture's or table's captions and footnotes are its children, not the
    body's; they are printed text a reader must hear, so each comes out as its
    own item, before the picture or table when printed above it and after it
    otherwise. Other children of a picture (text inside a chart) stay part of it.
    """
    items = []
    seen: set[str] = set()

    def _visit(ref_str: str):
        if ref_str in seen:
            return
        seen.add(ref_str)
        item = _resolve_ref(doc_dict, ref_str)
        if item is None:
            return

        # If it's a group (list, section, etc.), visit children in order
        if ref_str.startswith("#/groups") or ref_str in ("#/body", "#/furniture"):
            for child_ref in item.get("children", []):
                _visit(child_ref.get("$ref", ""))
            return

        # It's a content item — add it, with its captions and footnotes
        attached = []
        for ref in [*item.get("captions", []), *item.get("footnotes", [])]:
            attached_ref = ref.get("$ref", "") if isinstance(ref, dict) else ""
            attached_item = None if attached_ref in seen else _resolve_ref(doc_dict, attached_ref)
            if attached_item is not None:
                seen.add(attached_ref)
                attached.append(attached_item)
        above = [entry for entry in attached if _printed_above(entry, item)]
        items.extend(above)
        items.append(item)
        items.extend(entry for entry in attached if entry not in above)

    body = doc_dict.get("body", {})
    for child_ref in body.get("children", []):
        _visit(child_ref.get("$ref", ""))

    return items


def _printed_above(item: dict, other: dict) -> bool:
    """Whether ``item`` is printed above ``other`` on the same page."""
    item_prov, other_prov = item.get("prov") or [], other.get("prov") or []
    if not item_prov or not other_prov or item_prov[0].get("page_no") != other_prov[0].get("page_no"):
        return False
    item_box, other_box = _extract_bbox(item_prov), _extract_bbox(other_prov)
    if not item_box or not other_box:
        return False
    return (item_box["b"] + item_box["t"]) / 2 > other_box["t"]


def _page_height(doc_dict: dict, page_index: int) -> float | None:
    page = (doc_dict.get("pages") or {}).get(str(page_index + 1)) or {}
    height = (page.get("size") or {}).get("height")
    return float(height) if height else None


def _prov_page(entry) -> int | None:
    return entry.get("page_no") if isinstance(entry, dict) else getattr(entry, "page_no", None)


def _extract_bbox(prov: list[dict]) -> dict | None:
    """Extract bounding box from Docling provenance data.

    Returns bbox in bottom-left origin coordinates: {l, b, r, t}
    where (l,b) is bottom-left and (r,t) is top-right.
    """
    if not prov:
        return None
    first = prov[0]
    if isinstance(first, dict):
        bbox = first.get("bbox")
    else:
        bbox = getattr(first, "bbox", None)
    if not bbox:
        return None

    if isinstance(bbox, dict):
        left = bbox.get("l", 0)
        bottom = bbox.get("b", 0)
        right = bbox.get("r", 0)
        top = bbox.get("t", 0)
    else:
        left = getattr(bbox, "l", 0)
        bottom = getattr(bbox, "b", 0)
        right = getattr(bbox, "r", 0)
        top = getattr(bbox, "t", 0)
    return {
        "l": left,
        "b": bottom,
        "r": right,
        "t": top,
    }


def _normalize_docling_elements(doc_dict: dict) -> list[dict]:
    """Convert Docling's rich document model into a flat elements array for the tagger.

    Each element has:
      - type: heading | paragraph | figure | table | list_item | code | formula
      - page: 0-indexed page number
      - bbox: {l, b, r, t} bounding box in bottom-left coordinates (for spatial matching)
      - text: text content (for text-based elements)
      - level: heading level (for headings)
      - And type-specific fields (table data, list markers, etc.)
    """
    elements = []
    figure_index = 0

    for item in _walk_body_tree(doc_dict):
        label = item.get("label", "")
        prov = item.get("prov", [])
        elements_before = len(elements)
        # Docling uses 1-based page numbers; convert to 0-based for pikepdf
        page = (prov[0]["page_no"] - 1) if prov else 0
        # Without formula enrichment Docling gives a formula text "" and keeps
        # what the page shows in orig; an empty text falls back to orig.
        text = item.get("text") or item.get("orig") or ""
        bbox = _extract_bbox(prov)

        # Docling may provide per-element language via Watson NLP metadata
        _docling_meta = item.get("meta") or item.get("metadata") or {}
        _docling_lang = (
            _docling_meta.get("language")
            or _docling_meta.get("detected_language")
            or item.get("language")
        )
        _item_lang = _normalize_lang_tag(_docling_lang)

        if label == "title":
            elem_dict: dict = {
                "type": "heading",
                "level": 1,
                "text": text,
                "page": page,
                "bbox": bbox,
                "_is_title": True,  # internal flag for level inference
            }
            if _item_lang:
                elem_dict["lang"] = _item_lang
            elements.append(elem_dict)

        elif label == "section_header":
            level = item.get("level", 1)
            level = max(1, min(6, level))
            elem_dict = {
                "type": "heading",
                "level": level,
                "text": text,
                "page": page,
                "bbox": bbox,
            }
            if _item_lang:
                elem_dict["lang"] = _item_lang
            elements.append(elem_dict)

        elif label in ("text", "paragraph"):
            if text.strip():
                elem_dict = {
                    "type": "paragraph",
                    "text": text,
                    "page": page,
                    "bbox": bbox,
                }
                if _item_lang:
                    elem_dict["lang"] = _item_lang
                elements.append(elem_dict)

        elif label == "caption":
            if text.strip():
                elem_dict = {
                    "type": "caption",
                    "text": text,
                    "page": page,
                    "bbox": bbox,
                }
                if _item_lang:
                    elem_dict["lang"] = _item_lang
                elements.append(elem_dict)

        elif label == "reference":
            if text.strip():
                elem_dict = {
                    "type": "bib_entry",
                    "text": text,
                    "page": page,
                    "bbox": bbox,
                }
                if _item_lang:
                    elem_dict["lang"] = _item_lang
                elements.append(elem_dict)

        elif label == "footnote":
            if text.strip():
                elem_dict = {
                    "type": "note",
                    "text": text,
                    "page": page,
                    "bbox": bbox,
                }
                if _item_lang:
                    elem_dict["lang"] = _item_lang
                elements.append(elem_dict)

        elif label == "list_item":
            parent_ref = item.get("parent", {}).get("$ref", "")
            parent = _resolve_ref(doc_dict, parent_ref)
            parent_label = parent.get("label", "") if parent else ""
            list_group_ref = parent_ref if parent_label == "list" else None

            # Detect nesting: if this list group's parent is also a list
            # group, record it so the tagger can build nested /L elements.
            parent_list_group_ref = None
            if list_group_ref and parent:
                gp_ref = parent.get("parent", {}).get("$ref", "")
                gp = _resolve_ref(doc_dict, gp_ref)
                if gp and gp.get("label") == "list":
                    parent_list_group_ref = gp_ref

            elements.append({
                "type": "list_item",
                "text": text,
                "page": page,
                "bbox": bbox,
                "enumerated": item.get("enumerated", False),
                "marker": item.get("marker", ""),
                "list_group_ref": list_group_ref,
                "parent_list_group_ref": parent_list_group_ref,
            })

        elif label in ("picture", "chart"):
            elements.append({
                "type": "figure",
                "page": page,
                "bbox": bbox,
                "figure_index": figure_index,
                "caption": _get_caption_text(item, doc_dict),
            })
            figure_index += 1

        elif label in ("table", "document_index"):
            table_data = item.get("data", {})
            elements.append({
                "type": "table",
                "page": page,
                "bbox": bbox,
                "caption": _get_caption_text(item, doc_dict),
                "num_rows": table_data.get("num_rows", 0),
                "num_cols": table_data.get("num_cols", 0),
                "cells": _normalize_table_cells(table_data, _page_height(doc_dict, page)),
            })

        elif label == "code":
            elements.append({
                "type": "code",
                "text": text,
                "page": page,
                "bbox": bbox,
                "language": item.get("code_language", ""),
            })

        elif label == "formula":
            elements.append({
                "type": "formula",
                "text": text,
                "page": page,
                "bbox": bbox,
            })

        elif label in ("page_header", "page_footer"):
            elements.append({
                "type": "artifact",
                "text": text,
                "page": page,
                "bbox": bbox,
                "artifact_type": label,
            })

        if len(elements) > elements_before and _item_lang:
            elements[-1]["lang"] = _item_lang

        # Text Docling continues in another column of the page has a box
        # there too, and text it continues on a later page has boxes there;
        # the tagger reads the element's glyphs from all of them, the later
        # page's through a continuation element that shares its structure
        # element (continued_ref).
        if len(elements) > elements_before and len(prov) > 1:
            element = elements[-1]
            boxes_by_page: dict[int, list[dict]] = {}
            for entry in prov[1:]:
                if (box := _extract_bbox([entry])) and (entry_page := _prov_page(entry)):
                    boxes_by_page.setdefault(entry_page - 1, []).append(box)
            if same_page := boxes_by_page.pop(element["page"], None):
                element["extra_bboxes"] = same_page
            if boxes_by_page and element["type"] not in {"table", "figure", "artifact"}:
                element["continued_ref"] = item.get("self_ref") or str(len(elements))
                for later_page, (first_box, *more_boxes) in sorted(boxes_by_page.items()):
                    continuation = {
                        **element, "page": later_page, "bbox": first_box, "continuation": True
                    }
                    continuation.pop("extra_bboxes", None)
                    if more_boxes:
                        continuation["extra_bboxes"] = more_boxes
                    elements.append(continuation)
    return elements


def _mark_toc_sequences(elements: list[dict]) -> None:
    """Convert obvious table-of-contents runs into TOC caption/item elements."""
    toc_counter = 0
    index = 0

    while index < len(elements):
        element = elements[index]
        if element.get("type") != "heading":
            index += 1
            continue

        heading_text = " ".join(str(element.get("text", "")).split()).strip().lower()
        if heading_text not in TOC_HEADING_TEXTS:
            index += 1
            continue

        entry_indexes: list[int] = []
        cursor = index + 1
        while cursor < len(elements):
            candidate = elements[cursor]
            candidate_type = candidate.get("type")
            if candidate_type == "artifact":
                cursor += 1
                continue
            if candidate_type in {"paragraph", "list_item", "heading"} and _looks_like_toc_entry(candidate.get("text", "")):
                entry_indexes.append(cursor)
                cursor += 1
                continue
            if candidate_type == "table" and _looks_like_toc_table(candidate):
                entry_indexes.append(cursor)
                cursor += 1
                continue
            break

        if len(entry_indexes) >= 1:
            toc_group_ref = f"toc-{toc_counter}"
            toc_counter += 1
            element["type"] = "toc_caption"
            element["toc_group_ref"] = toc_group_ref
            for toc_index in entry_indexes:
                if elements[toc_index].get("type") == "table":
                    elements[toc_index]["type"] = "toc_item_table"
                else:
                    elements[toc_index]["type"] = "toc_item"
                elements[toc_index]["toc_group_ref"] = toc_group_ref

        index = max(cursor, index + 1)


def _expand_toc_item_tables(elements: list[dict]) -> list[dict]:
    """Expand TOC tables into row-level toc_item elements.

    Docling often emits a visible table of contents as one or more table blocks.
    Treating each whole table as a single TOCI is too coarse for assistive
    technology. We instead convert each logical row into its own toc_item while
    keeping the group association created by TOC detection.
    """
    expanded: list[dict] = []
    for element in elements:
        if element.get("type") != "toc_item_table":
            expanded.append(element)
            continue

        row_items = _toc_row_items_from_table(element)
        if row_items:
            expanded.extend(row_items)
        else:
            fallback = dict(element)
            fallback["type"] = "toc_item"
            fallback["text"] = _toc_table_text(element)
            expanded.append(fallback)
    return expanded


def _toc_row_items_from_table(element: dict) -> list[dict]:
    """Build row-level TOC entries from a table element."""
    cells = element.get("cells") or []
    if not isinstance(cells, list) or not cells:
        return []

    rows: dict[int, list[dict]] = {}
    for cell in cells:
        try:
            row = int(cell.get("row", 0))
        except Exception:
            row = 0
        rows.setdefault(row, []).append(cell)

    if not rows:
        return []

    bbox = element.get("bbox")
    min_row = min(rows)
    max_row = max(rows)
    row_span = max(max_row - min_row + 1, 1)
    row_height = None
    if isinstance(bbox, dict):
        height = max(float(bbox.get("t", 0)) - float(bbox.get("b", 0)), 0.0)
        if height > 0:
            row_height = height / row_span

    toc_items: list[dict] = []
    for row_index in sorted(rows):
        row_cells = sorted(
            rows[row_index],
            key=lambda cell: int(cell.get("col", 0) or 0),
        )
        texts = [" ".join(str(cell.get("text", "")).split()).strip() for cell in row_cells]
        texts = [text for text in texts if text]
        if not texts:
            continue
        row_text = " ".join(texts).strip()
        if not _looks_like_toc_entry(row_text):
            continue

        row_bbox = None
        if row_height and isinstance(bbox, dict):
            row_offset = row_index - min_row
            top = float(bbox.get("t", 0)) - (row_offset * row_height)
            bottom = max(float(bbox.get("b", 0)), top - row_height)
            row_bbox = {
                "l": float(bbox.get("l", 0)),
                "b": bottom,
                "r": float(bbox.get("r", 0)),
                "t": top,
            }

        toc_items.append({
            "type": "toc_item",
            "page": element.get("page"),
            "bbox": row_bbox or bbox,
            "text": row_text,
            "toc_group_ref": element.get("toc_group_ref"),
            "toc_row_index": row_index,
            "toc_source": "table_row",
        })

    return toc_items


def _toc_table_text(element: dict) -> str:
    """Collapse a TOC table's visible rows into one fallback text string."""
    cells = element.get("cells") or []
    if not isinstance(cells, list) or not cells:
        return ""

    rows: dict[int, list[str]] = {}
    for cell in cells:
        try:
            row = int(cell.get("row", 0))
        except Exception:
            row = 0
        text = " ".join(str(cell.get("text", "")).split()).strip()
        if text:
            rows.setdefault(row, []).append(text)

    parts: list[str] = []
    for row_index in sorted(rows):
        parts.append(" ".join(rows[row_index]))
    return " ".join(parts).strip()


def _looks_like_toc_entry(text: str) -> bool:
    """Heuristic TOC entry detector: title-like text followed by a page marker."""
    collapsed = " ".join(str(text or "").split()).strip()
    if len(collapsed) < 4 or not re.search(r"[A-Za-z]", collapsed):
        return False
    match = TOC_TRAILING_PAGE_RE.search(collapsed)
    if not match:
        return False
    prefix = collapsed[:match.start()].rstrip(" .\t")
    if len(prefix.split()) < 1:
        return False
    return True


def _looks_like_toc_table(element: dict) -> bool:
    """Heuristic TOC table detector based on row-wise title/page patterns."""
    cells = element.get("cells") or []
    if not isinstance(cells, list) or len(cells) < 2:
        return False

    rows: dict[int, list[dict]] = {}
    for cell in cells:
        try:
            row = int(cell.get("row", 0))
        except Exception:
            row = 0
        rows.setdefault(row, []).append(cell)

    if len(rows) < 2:
        return False

    matching_rows = 0
    for row_cells in rows.values():
        ordered = sorted(row_cells, key=lambda c: int(c.get("col", 0) or 0))
        texts = [" ".join(str(c.get("text", "")).split()).strip() for c in ordered]
        texts = [text for text in texts if text]
        if len(texts) < 2:
            continue
        page_candidate = texts[-1]
        title_candidate = " ".join(texts[:-1]).strip()
        if not title_candidate or not re.search(r"[A-Za-z]", title_candidate):
            continue
        if re.fullmatch(r"(?:\d+(?:\.\d+)*)|(?:[ivxlcdm]+)", page_candidate, re.IGNORECASE):
            matching_rows += 1

    return matching_rows >= max(1, len(rows) // 2)


def _rect_to_bbox(rect: Any) -> dict[str, float] | None:
    """Convert a docling-parse rectangle into a bottom-left bbox dict."""
    if rect is None or not hasattr(rect, "model_dump"):
        return None
    data = rect.model_dump()
    xs = [float(data.get(key, 0.0)) for key in ("r_x0", "r_x1", "r_x2", "r_x3")]
    ys = [float(data.get(key, 0.0)) for key in ("r_y0", "r_y1", "r_y2", "r_y3")]
    return {
        "l": min(xs),
        "b": min(ys),
        "r": max(xs),
        "t": max(ys),
    }


def _middle_is_in(inner: dict[str, Any], outer: dict[str, Any]) -> bool:
    x, y = (inner["l"] + inner["r"]) / 2, (inner["b"] + inner["t"]) / 2
    return outer["l"] <= x <= outer["r"] and outer["b"] <= y <= outer["t"]


def _toc_rows_from_word_cells(word_cells: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group word cells into visual TOC rows using shared y-position."""
    rows: list[dict[str, Any]] = []
    sorted_cells = sorted(
        (
            cell for cell in word_cells
            if isinstance(cell, dict)
            and isinstance(cell.get("bbox"), dict)
            and str(cell.get("text") or "").strip()
        ),
        key=lambda cell: (
            -float((cell["bbox"]["b"] + cell["bbox"]["t"]) / 2.0),
            float(cell["bbox"]["l"]),
        ),
    )

    for cell in sorted_cells:
        bbox = cell["bbox"]
        text = " ".join(str(cell.get("text") or "").split()).strip()
        y_center = (float(bbox["b"]) + float(bbox["t"])) / 2.0
        target_row = None
        for row in rows:
            if abs(float(row["y_center"]) - y_center) <= 4.0:
                target_row = row
                break
        if target_row is None:
            target_row = {
                "y_center": y_center,
                "parts": [],
            }
            rows.append(target_row)
        target_row["parts"].append({
            "text": text,
            "bbox": bbox,
        })

    normalized_rows: list[dict[str, Any]] = []
    for row in rows:
        parts = sorted(row["parts"], key=lambda part: float(part["bbox"]["l"]))
        if not parts:
            continue
        texts = [part["text"] for part in parts if part["text"]]
        if not texts:
            continue
        merged_text = " ".join(texts).strip()
        bbox = {
            "l": min(float(part["bbox"]["l"]) for part in parts),
            "b": min(float(part["bbox"]["b"]) for part in parts),
            "r": max(float(part["bbox"]["r"]) for part in parts),
            "t": max(float(part["bbox"]["t"]) for part in parts),
        }
        normalized_rows.append({
            "text": merged_text,
            "bbox": bbox,
            "y_center": row["y_center"],
        })

    return normalized_rows


def _looks_like_toc_group_heading(text: str) -> bool:
    """Detect short section labels on TOC pages that group later entries."""
    collapsed = " ".join(str(text or "").split()).strip()
    if not collapsed or _looks_like_toc_entry(collapsed):
        return False
    lowercase = collapsed.lower()
    if lowercase in TOC_GROUP_HEADING_EXCLUDE:
        return False
    if len(collapsed) > 80:
        return False
    words = [word for word in collapsed.split() if word]
    if not 1 <= len(words) <= 4:
        return False
    if not re.search(r"[A-Za-z]", collapsed):
        return False
    return True


def _looks_like_structured_toc_section(text: str) -> bool:
    """Detect TOC entries that already carry an explicit section prefix."""
    collapsed = " ".join(str(text or "").split()).strip()
    if not collapsed:
        return False
    return bool(re.match(r"^(?:appendix\s+[a-z0-9]+|\d+(?:\.\d+)*)\b", collapsed, re.IGNORECASE))


def _extract_docling_parse_toc_page_rows(page: Any) -> list[dict[str, Any]]:
    """Build plausible TOC rows from docling-parse word cells on a page."""
    try:
        from docling_core.types.doc.page import TextCellUnit
    except Exception:
        return []

    word_cells: list[dict[str, Any]] = []
    try:
        iterator = page.iterate_cells(TextCellUnit.WORD)
    except Exception:
        return []

    for cell in iterator:
        bbox = _rect_to_bbox(getattr(cell, "rect", None))
        if not bbox:
            continue
        text = " ".join(str(getattr(cell, "text", "") or getattr(cell, "orig", "")).split()).strip()
        if not text:
            continue
        word_cells.append({
            "text": text,
            "bbox": bbox,
        })

    return _toc_rows_from_word_cells(word_cells)


def _join_toc_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """The rows of one entry, as one row."""
    boxes = [row["bbox"] for row in rows]
    return {
        "text": " ".join(" ".join(str(row["text"]).split()) for row in rows),
        "bbox": {
            "l": min(box["l"] for box in boxes),
            "b": min(box["b"] for box in boxes),
            "r": max(box["r"] for box in boxes),
            "t": max(box["t"] for box in boxes),
        },
    }


def _rebuild_toc_elements_from_page_rows(
    elements: list[dict[str, Any]],
    toc_page_rows: dict[int, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    """Replace malformed TOC items with rows reconstructed from visible page words.

    A row inside the items it replaces that has no page number, and is not a
    short label, begins an entry that wraps: it is kept with the rows after it,
    up to the page number."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for element in elements:
        if not isinstance(element, dict):
            continue
        toc_group_ref = element.get("toc_group_ref")
        if toc_group_ref is None:
            continue
        if element.get("type") not in {"toc_caption", "toc_item", "toc_item_table"}:
            continue
        groups.setdefault(str(toc_group_ref), []).append(element)

    if not groups:
        return elements

    replacements: dict[str, list[dict[str, Any]]] = {}
    for toc_group_ref, group_entries in groups.items():
        pages = sorted({
            int(entry.get("page", 0) or 0)
            for entry in group_entries
            if isinstance(entry.get("page"), int) or str(entry.get("page", "")).isdigit()
        })
        if not pages:
            continue

        rebuilt_group: list[dict[str, Any]] = []
        found_caption = False
        pending_group_heading: str | None = None
        pending_group_bbox: dict[str, Any] | None = None

        for page_index in pages:
            page_rows = toc_page_rows.get(page_index) or []
            if not page_rows:
                continue

            replaced = [
                entry["bbox"] for entry in group_entries
                if entry.get("page") == page_index and isinstance(entry.get("bbox"), dict)
            ]
            wrapped: list[dict[str, Any]] = []
            started = found_caption
            for row in page_rows:
                row_text = " ".join(str(row.get("text") or "").split()).strip()
                if not row_text:
                    continue
                lowered = row_text.lower()
                if lowered in TOC_HEADING_TEXTS:
                    if not found_caption:
                        rebuilt_group.append({
                            "type": "toc_caption",
                            "page": page_index,
                            "bbox": row.get("bbox"),
                            "text": row_text,
                            "toc_group_ref": toc_group_ref,
                            "toc_source": "word_rows",
                        })
                        found_caption = True
                    started = True
                    pending_group_heading = None
                    pending_group_bbox = None
                    continue

                if not started:
                    continue

                if _looks_like_toc_entry(row_text):
                    row = _join_toc_rows([*wrapped, row])
                    row_text = row["text"]
                    wrapped = []
                    if pending_group_heading:
                        if not _looks_like_structured_toc_section(row_text):
                            rebuilt_group.append({
                                "type": "toc_item",
                                "page": page_index,
                                "bbox": pending_group_bbox,
                                "text": pending_group_heading,
                                "toc_group_ref": toc_group_ref,
                                "toc_group_heading": True,
                                "toc_source": "word_rows",
                            })
                        pending_group_heading = None
                        pending_group_bbox = None
                    rebuilt_group.append({
                        "type": "toc_item",
                        "page": page_index,
                        "bbox": row.get("bbox"),
                        "text": row_text,
                        "toc_group_ref": toc_group_ref,
                        "toc_source": "word_rows",
                    })
                    continue

                if not wrapped and _looks_like_toc_group_heading(row_text):
                    pending_group_heading = row_text
                    pending_group_bbox = row.get("bbox")
                elif any(_middle_is_in(row["bbox"], box) for box in replaced):
                    wrapped.append(row)

            if wrapped:
                row = _join_toc_rows(wrapped)
                rebuilt_group.append({
                    "type": "toc_item",
                    "page": page_index,
                    "bbox": row["bbox"],
                    "text": row["text"],
                    "toc_group_ref": toc_group_ref,
                    "toc_source": "word_rows",
                })

        if rebuilt_group:
            replacements[toc_group_ref] = rebuilt_group

    if not replacements:
        return elements

    rebuilt_elements: list[dict[str, Any]] = []
    emitted_groups: set[str] = set()
    for element in elements:
        toc_group_ref = str(element.get("toc_group_ref")) if element.get("toc_group_ref") is not None else None
        if toc_group_ref and toc_group_ref in replacements and element.get("type") in {"toc_caption", "toc_item", "toc_item_table"}:
            if toc_group_ref not in emitted_groups:
                rebuilt_elements.extend(replacements[toc_group_ref])
                emitted_groups.add(toc_group_ref)
            continue
        rebuilt_elements.append(element)

    return rebuilt_elements


def _rebuild_toc_with_docling_parse(elements: list[dict], pdf_path: Path) -> list[dict]:
    """Use docling-parse page words to rebuild visible TOC rows when available."""
    if not any(
        isinstance(element, dict) and element.get("type") == "toc_caption"
        for element in elements
    ):
        return elements

    try:
        from app.pipeline.docling_pages import open_pages
    except Exception:
        return elements

    try:
        parser_doc = open_pages(pdf_path)
    except Exception as exc:
        logger.info("TOC word-row reconstruction unavailable for %s: %s", pdf_path.name, exc)
        return elements

    try:
        toc_pages = sorted({
            int(element.get("page", 0) or 0)
            for element in elements
            if isinstance(element, dict)
            and element.get("type") in {"toc_caption", "toc_item", "toc_item_table"}
            and (isinstance(element.get("page"), int) or str(element.get("page", "")).isdigit())
        })
        toc_page_rows: dict[int, list[dict[str, Any]]] = {}
        for page_index in toc_pages:
            page_no = page_index + 1
            try:
                if page_no > parser_doc.number_of_pages():
                    continue
                page = parser_doc.get_page(page_no)
            except Exception:
                continue
            toc_page_rows[page_index] = _extract_docling_parse_toc_page_rows(page)
    finally:
        if hasattr(parser_doc, "unload"):
            parser_doc.unload()
    return _rebuild_toc_elements_from_page_rows(elements, toc_page_rows)


def _get_caption_text(item: dict, doc_dict: dict) -> str | None:
    """Extract caption text from a figure or table's caption references."""
    captions = item.get("captions", [])
    if not captions:
        return None
    texts = []
    for ref in captions:
        cap_item = _resolve_ref(doc_dict, ref.get("$ref", ""))
        if cap_item:
            texts.append(cap_item.get("text", ""))
    return " ".join(texts).strip() or None


def _docling_cell_bbox(cell: dict, page_height: float | None) -> dict | None:
    """A Docling table cell's box in bottom-left coordinates, like element
    boxes. Docling gives cell boxes top-left, fitted to the cell's text."""
    bbox = cell.get("bbox")
    if not isinstance(bbox, dict):
        return None
    left, right = float(bbox.get("l", 0)), float(bbox.get("r", 0))
    top, bottom = float(bbox.get("t", 0)), float(bbox.get("b", 0))
    if str(bbox.get("coord_origin", "")).upper() == "TOPLEFT":
        if not page_height:
            return None
        top, bottom = page_height - top, page_height - bottom
    return {"l": left, "b": min(top, bottom), "r": right, "t": max(top, bottom)}


def _normalize_table_cells(table_data: dict, page_height: float | None = None) -> list[dict]:
    """Normalize Docling table cells into a simpler format for the tagger."""
    return [
        {
            "text": cell.get("text", ""),
            "bbox": _docling_cell_bbox(cell, page_height),
            "row": cell.get("start_row_offset_idx", 0),
            "col": cell.get("start_col_offset_idx", 0),
            "row_span": cell.get("row_span", 1),
            "col_span": cell.get("col_span", 1),
            "column_header": bool(cell.get("column_header", False)),
            "row_header": bool(cell.get("row_header", False)),
            "is_header": bool(cell.get("column_header", False) or cell.get("row_header", False)),
        }
        for cell in table_data.get("table_cells", [])
    ]


def _clean_title_candidate_text(value: Any) -> str:
    return " ".join(str(value or "").split()).strip()


def _collapse_spaced_title_caps(value: Any) -> str:
    text = _clean_title_candidate_text(value)
    if not text:
        return ""

    def repl(match: re.Match[str]) -> str:
        tokens = match.group(0).split()
        letters = [token for token in tokens if len(token) == 1 and token.isalpha() and token.isupper()]
        suffix = tokens[len(letters):]
        collapsed = "".join(letters)
        if suffix:
            collapsed = " ".join([collapsed, *suffix])
        return collapsed

    return TITLE_SPACED_CAPS_RE.sub(repl, text)


def _extract_first_page_lines(pdf_path: Path) -> list[str]:
    """Best-effort visible first-page text lines for repairing Docling title artifacts."""
    try:
        import pypdfium2 as pdfium

        document = pdfium.PdfDocument(str(pdf_path))
        try:
            if len(document) < 1:
                return []
            with PDFIUM_LOCK, closing(document[0]) as page, closing(page.get_textpage()) as text_page:
                text = text_page.get_text_range() or ""
        finally:
            document.close()
    except Exception:
        return []
    return [_clean_title_candidate_text(line) for line in text.splitlines() if line.strip()]


def _title_fingerprint(value: Any) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "", str(value or "")).lower()


def _repair_title_from_first_page_lines(text: str, pdf_path: Path | None) -> str:
    if not pdf_path:
        return text
    expected = _title_fingerprint(text)
    if not expected:
        return text
    lines = _extract_first_page_lines(pdf_path)
    for line_count in range(1, min(len(lines), 4) + 1):
        candidate = _collapse_spaced_title_caps(" ".join(lines[:line_count]))
        if _title_fingerprint(candidate) == expected:
            return candidate
    return text


def _docling_title_page_index(item: dict) -> int | None:
    prov = item.get("prov")
    if not isinstance(prov, list) or not prov:
        return None
    first = prov[0]
    if not isinstance(first, dict):
        return None
    page_no = first.get("page_no")
    if isinstance(page_no, int):
        return max(page_no - 1, 0)
    return None


def _first_heading_title(elements: list[dict] | None) -> str | None:
    headings = [
        element
        for element in (elements or [])
        if isinstance(element, dict) and element.get("type") == "heading"
    ]
    if not headings:
        return None
    for element in headings:
        if element.get("level") == 1 and int(element.get("page") or 0) <= 1:
            text = _collapse_spaced_title_caps(element.get("text"))
            if text:
                return text
    for element in headings:
        text = _collapse_spaced_title_caps(element.get("text"))
        if text:
            return text
    return None


def _looks_like_late_caption_title(text: str, page_index: int | None) -> bool:
    return page_index is not None and page_index > 2 and bool(TITLE_TABLE_CAPTION_RE.match(text))


def _extract_title_from_docling(
    doc_dict: dict,
    elements: list[dict] | None = None,
    *,
    pdf_path: Path | None = None,
) -> str | None:
    """Extract a document title from Docling, rejecting common caption false positives."""
    if pdf_path:
        decision = select_document_title(
            pdf_path, {"elements": elements or [], "title": doc_dict.get("title")}, pdf_path.name,
        )
        if decision["source"] not in {"filename", "text"}:
            return decision["title"]
    for item in doc_dict.get("texts", []):
        if not isinstance(item, dict) or item.get("label") != "title":
            continue
        text = _collapse_spaced_title_caps(item.get("text"))
        if not text:
            continue
        if _looks_like_late_caption_title(text, _docling_title_page_index(item)):
            continue
        return _repair_title_from_first_page_lines(text, pdf_path)

    metadata_title = _collapse_spaced_title_caps(doc_dict.get("title"))
    if metadata_title:
        return _repair_title_from_first_page_lines(metadata_title, pdf_path)
    return _first_heading_title(elements)


def _primary_subtag(tag: str) -> str:
    return tag.split("-")[0].lower()


def _infer_document_language(
    elements: list[dict],
    title: str | None = None,
    *,
    ocr_languages: Sequence[str] = (),
    classified_language: str | None = None,
) -> dict[str, Any]:
    """Choose the document language and record which path chose it.

    Docling element metadata wins; otherwise lingua reads the visible text.
    When that text came from OCR, ``ocr_languages`` (BCP-47, primary first)
    names the languages it was recognized in and ``classified_language`` is
    the classify step's detection. Lingua reads noisy OCR output as unrelated
    languages (English zines came out Yoruba), so a detection is kept only
    when one of those signals agrees with it. Otherwise the classify step's
    language is used, then the primary OCR language: a language without an
    installed Tesseract pack is OCR'd with the default pack, and the classify
    step's detection still names it.
    """
    language_weights: dict[str, int] = {}

    for element in elements:
        if not isinstance(element, dict):
            continue
        text = " ".join(str(element.get("text") or "").split()).strip()
        lang = _normalize_lang_tag(element.get("lang"))
        if lang:
            language_weights[lang] = language_weights.get(lang, 0) + max(len(text.split()), 1)

    if language_weights:
        language = max(
            language_weights.items(),
            key=lambda item: (
                item[1],
                item[0].count("-"),
                len(item[0]),
                item[0],
            ),
        )[0]
        return {"language": language, "reason": "docling_element_language_metadata"}
    visible_text = " ".join(
        text
        for text in [
            _clean_title_candidate_text(title),
            *[
                _clean_title_candidate_text(element.get("text"))
                for element in elements
                if isinstance(element, dict)
            ],
        ]
        if text
    )
    detected = _normalize_lang_tag(_detect_language(visible_text))
    classified = _normalize_lang_tag(classified_language)
    if not ocr_languages and not classified:
        return {
            "language": detected,
            "reason": "text_detection" if detected else "no_language_signal",
        }
    evidence = {
        "detected": detected,
        "ocr_languages": list(ocr_languages),
        "classify_language": classified,
    }
    if detected and _primary_subtag(detected) in {_primary_subtag(tag) for tag in ocr_languages}:
        return {"language": detected, "reason": "detection_matches_ocr_language", **evidence}
    if detected and classified and _primary_subtag(detected) == _primary_subtag(classified):
        return {"language": detected, "reason": "detection_matches_classify_language", **evidence}
    if classified:
        return {"language": classified, "reason": "classify_language", **evidence}
    return {"language": ocr_languages[0], "reason": "primary_ocr_language", **evidence}


def _repair_pdf_with_ghostscript(
    input_path: Path, output_path: Path, timeout: int = 120
) -> bool:
    """Try to rewrite a damaged PDF into a parser-friendly file using Ghostscript."""
    gs = resolve_binary("gs", explicit=get_settings().ghostscript_path)
    if not gs:
        return False

    cmd = [
        gs,
        "-q",
        "-dSAFER",
        "-dBATCH",
        "-dNOPAUSE",
        "-sDEVICE=pdfwrite",
        "-o",
        str(output_path),
        str(input_path),
    ]
    try:
        proc = run_bounded(
            cmd,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=enriched_subprocess_env(),
        )
    except subprocess.TimeoutExpired:
        logger.warning(
            f"Ghostscript repair timed out after {timeout}s for {input_path.name}"
        )
        return False
    except Exception as exc:
        logger.warning(f"Ghostscript repair execution failed for {input_path.name}: {exc}")
        return False

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        if err:
            logger.warning(f"Ghostscript repair failed for {input_path.name}: {err[:300]}")
        return False

    return output_path.exists() and output_path.stat().st_size > 0


def _picture_classification(picture: dict) -> str | None:
    """Retain Docling's existing prediction, without requesting another model."""
    predictions = ((picture.get("meta") or {}).get("classification") or {}).get("predictions") or []
    if not predictions:
        for annotation in picture.get("annotations") or []:
            if annotation.get("kind") == "classification":
                predictions = annotation.get("predicted_classes") or []
                break
    if predictions:
        prediction = max(predictions, key=lambda item: float(item.get("confidence") or 0))
        return str(prediction.get("class_name") or "").strip().lower() or None
    return "chart" if picture.get("label") == "chart" else None


def _save_docling_figures(doc_dict: dict, figures_dir: Path) -> list[FigureInfo]:
    """Save an image of each figure Docling found, for alt text: the figure's
    own image when Docling returns one, else a crop of its page image."""
    figures: list[FigureInfo] = []
    figures_dir.mkdir(exist_ok=True)

    dict_pictures = doc_dict.get("pictures", [])
    pages_dict = doc_dict.get("pages", {})

    # Build page image cache: page_no -> PIL Image
    page_images: dict[int, Image.Image] = {}

    for i, pic in enumerate(dict_pictures):
        prov = pic.get("prov", [])
        if not prov:
            continue
        page_no = prov[0].get("page_no")
        bbox_data = prov[0].get("bbox")
        if page_no is None or not bbox_data:
            continue

        caption = _get_caption_text(pic, doc_dict)
        bbox = _extract_bbox(prov)

        fig_path = figures_dir / f"figure_{i}.png"
        # Docling's own image of the figure; docling-serve 1.35 returns it but
        # returns page images only when asked (include_page_images).
        picture_image = pic.get("image")
        picture_uri = picture_image.get("uri", "") if isinstance(picture_image, dict) else ""
        if picture_uri.startswith("data:image/"):
            fig_path.write_bytes(base64.b64decode(picture_uri.split(",", 1)[1]))
            figures.append(
                FigureInfo(index=i, path=fig_path, caption=caption, page=page_no - 1, bbox=bbox,
                           classification=_picture_classification(pic))
            )
            continue

        # Otherwise crop the figure from its page image.
        if page_no not in page_images:
            page_key = str(page_no)
            page_info = pages_dict.get(page_key, {})
            page_img_data = page_info.get("image", {})
            uri = page_img_data.get("uri", "") if isinstance(page_img_data, dict) else ""
            if uri.startswith("data:image/"):
                try:
                    from PIL import Image as PILImage

                    # Strip data URI prefix
                    b64_str = uri.split(",", 1)[1]
                    img_bytes = base64.b64decode(b64_str)
                    page_images[page_no] = PILImage.open(io.BytesIO(img_bytes))
                except Exception as exc:
                    logger.warning("Failed to decode page %d image: %s", page_no, exc)

        page_img = page_images.get(page_no)
        if page_img is not None and bbox_data:
            try:
                page_size = pages_dict.get(str(page_no), {}).get("size", {})
                pdf_w = page_size.get("width", 612)
                pdf_h = page_size.get("height", 792)
                img_w, img_h = page_img.size

                # Convert bbox from bottom-left PDF coords to top-left pixel coords
                scale_x = img_w / pdf_w
                scale_y = img_h / pdf_h
                crop_l = bbox_data.get("l", 0) * scale_x
                crop_r = bbox_data.get("r", 0) * scale_x
                crop_t = (pdf_h - bbox_data.get("t", 0)) * scale_y
                crop_b = (pdf_h - bbox_data.get("b", 0)) * scale_y

                cropped = page_img.crop((
                    int(crop_l), int(crop_t), int(crop_r), int(crop_b),
                ))
                cropped.save(str(fig_path), "PNG")
            except Exception as exc:
                logger.warning("Failed to crop figure %d: %s", i, exc)
                fig_path = None  # type: ignore[assignment]
        else:
            fig_path = None  # type: ignore[assignment]

        if fig_path and fig_path.exists():
            figures.append(FigureInfo(
                index=i,
                path=fig_path,
                caption=caption,
                page=page_no - 1,  # Convert to 0-based
                bbox=bbox,
                classification=_picture_classification(pic),
            ))
        else:
            logger.warning(
                "No image for figure %d on page %d; it gets no generated alt text", i, page_no
            )

    # Close PIL images to free memory
    for img in page_images.values():
        img.close()
    page_images.clear()

    return figures


def docling_table_cell_matching(classification_type: str | None) -> bool:
    """Whether Docling should match table cells to the PDF's own text cells.

    Matching keeps a well-made PDF's cells, so it stays on for digital and
    mixed documents. On fully scanned documents the text cells come from OCR
    and often merge columns; measured on olmOCR-Bench, turning matching off
    there raised the scanned tables category from 58.2% to 61.3% (41 tests
    fixed, 10 broken) at a cost of 0.016 TEDS on the scanned CUNY round
    trip, while on born-digital documents it cost 0.06 TEDS.
    """
    return classification_type not in {"scanned", "ocr_scan"}


async def _convert_via_docling_serve(
    pdf_path: Path,
    job_dir: Path,
    base_url: str,
    timeout: int,
    ocr_engine: str = "rapidocr",
    token: str = "",
    include_figure_images: bool = True,
    table_cell_matching: bool = True,
) -> tuple[dict, list[FigureInfo]]:
    """Send PDF to a docling-serve instance and return (doc_dict, figures).

    Uses the async conversion endpoint with polling.  The response contains
    the same Docling ``export_to_dict()`` structure as the local converter.
    Figure images are cropped from embedded page renders using bbox data.
    """
    import httpx

    base_url = base_url.rstrip("/")

    auth_headers = {"Authorization": f"Bearer {token}", "X-Api-Key": token} if token else {}

    # The conversion owns one deadline across submission, polling, and fetch.
    per_request_timeout = httpx.Timeout(min(timeout, 120.0), connect=30.0)
    async with httpx.AsyncClient(timeout=per_request_timeout) as client:
        pdf_bytes = await to_thread(pdf_path.read_bytes)
        data = {
            "to_formats": "json",
            "ocr_engine": ocr_engine,
            # The OCR step has already given every page a text layer; Docling
            # reads it instead of recognizing the page a second time.
            "do_ocr": "false",
            "do_table_structure": "true",
            "do_picture_classification": "true",
            # Heading levels from bookmarks, section numbering, and font
            # style; without it every heading comes back as level 1.
            "do_pdf_heading_hierarchy": "true",
        }
        if not table_cell_matching:
            data["table_cell_matching"] = "false"
        if include_figure_images:
            data.update({
                "image_export_mode": "embedded",
                "include_images": "true",
                "images_scale": "2.0",
            })
        result_data = await DoclingConversion.convert(
            client, base_url, timeout,
            headers=auth_headers,
            files={"files": (pdf_path.name, pdf_bytes, "application/pdf")},
            data=data,
        )

    doc_dict = result_data["document"]["json_content"]
    processing_time = result_data.get("processing_time")
    if processing_time is not None:
        logger.info("docling-serve processing_time=%.1fs", processing_time)

    if not include_figure_images:
        return doc_dict, []
    return doc_dict, await to_thread(_save_docling_figures, doc_dict, job_dir / "figures")


async def extract_structure(
    pdf_path: Path,
    job_dir: Path,
    *,
    include_figure_images: bool = True,
    table_cell_matching: bool = True,
    ocr_languages: Sequence[str] = (),
    classified_language: str | None = None,
) -> StructureResult:
    """Extract document structure using Docling.

    Use docling-serve when configured, otherwise local Docling. Docling reads
    sideways pages turned upright, and its boxes are moved back into the
    frame of the page as shown (see page_orientation). ``ocr_languages``
    (BCP-47, primary first) and the classify step's ``classified_language``
    are given when the text came from OCR; see _infer_document_language.
    """
    settings = get_settings()
    use_docling_serve = bool(settings.docling_serve_url)
    sideways: dict[int, SidewaysPage] = {}
    job_dir.mkdir(parents=True, exist_ok=True)

    if use_docling_serve:
        logger.info("Using docling-serve at %s for structure extraction", settings.docling_serve_url)
        with TemporaryDirectory(dir=job_dir, prefix="docling-upright-") as directory:
            async with owned_thread_work():
                docling_input, sideways = await to_thread(upright_copy, pdf_path, Path(directory))
                doc_dict, figures = await _convert_via_docling_serve(
                    docling_input,
                    job_dir,
                    settings.docling_serve_url,
                    settings.docling_serve_timeout,
                    settings.docling_serve_ocr_engine,
                    settings.docling_serve_token,
                    include_figure_images,
                    table_cell_matching=table_cell_matching,
                )
        processed_pdf_path = pdf_path
    else:
        def _convert(upright_dir: Path):
            try:
                base_models = import_module("docling.datamodel.base_models")
                pipeline_options_module = import_module("docling.datamodel.pipeline_options")
                document_converter = import_module("docling.document_converter")
            except ImportError:
                raise RuntimeError(
                    "Local Docling is not installed. Either set DOCLING_SERVE_URL to use "
                    "a remote docling-serve instance, or install with: "
                    "uv sync --extra local-docling"
                )

            def _convert_one(path: Path):
                # The repaired file, when Docling needs one, has pages of its own.
                docling_input, pages = upright_copy(path, upright_dir)
                sideways.clear()
                sideways.update(pages)
                pipeline_options = pipeline_options_module.PdfPipelineOptions(
                    do_ocr=False,
                    do_pdf_heading_hierarchy=True,
                    generate_picture_images=include_figure_images,
                    images_scale=2.0,
                    do_picture_classification=True,
                    do_table_structure=True,
                    ocr_options=pipeline_options_module.RapidOcrOptions(backend="torch"),
                )
                pipeline_options.table_structure_options.do_cell_matching = (
                    table_cell_matching
                )
                converter = document_converter.DocumentConverter(
                    format_options={
                        base_models.InputFormat.PDF: document_converter.PdfFormatOption(
                            pipeline_options=pipeline_options,
                        ),
                    }
                )
                return converter.convert(str(docling_input))

            conv_result, result_processed_pdf_path = LocalDoclingConversion().run(
                _convert_one, _repair_pdf_with_ghostscript, pdf_path, job_dir / "repaired_input.pdf",
            )

            doc = conv_result.document
            doc_dict = doc.export_to_dict()

            # Extract and save figure images
            figures = []
            if include_figure_images:
                figures_dir = job_dir / "figures"
                figures_dir.mkdir(exist_ok=True)

                dict_pictures = doc_dict.get("pictures", [])

                for i, element in enumerate(doc.pictures if hasattr(doc, 'pictures') else []):
                    try:
                        img = element.get_image(conv_result)
                        if img:
                            fig_path = figures_dir / f"figure_{i}.png"
                            img.save(str(fig_path), "PNG")
                            caption = None
                            if i < len(dict_pictures):
                                caption = _get_caption_text(dict_pictures[i], doc_dict)
                            figures.append(FigureInfo(
                                index=i,
                                path=fig_path,
                                caption=caption,
                                page=(element.prov[0].page_no - 1) if element.prov else None,
                                bbox=_extract_bbox(element.prov) if getattr(element, "prov", None) else None,
                                classification=_picture_classification(dict_pictures[i]) if i < len(dict_pictures) else None,
                            ))
                    except Exception as e:
                        logger.warning(f"Failed to extract figure {i}: {e}")

            return doc_dict, figures, result_processed_pdf_path

        def convert_with_workspace():
            with TemporaryDirectory(dir=job_dir, prefix="docling-upright-") as directory:
                return _convert(Path(directory))

        doc_dict, figures, processed_pdf_path = await to_thread(convert_with_workspace)

    # Normalize into elements array and infer heading levels
    elements = _normalize_docling_elements(doc_dict)
    elements_to_shown(elements, sideways)
    for figure in figures:
        page = sideways.get(figure.page) if figure.page is not None else None
        if page is not None and isinstance(figure.bbox, dict):
            figure.bbox = page.to_shown(figure.bbox)
    toc_source_pdf = processed_pdf_path or pdf_path
    _mark_toc_sequences(elements)
    elements = _expand_toc_item_tables(elements)
    elements = await to_thread(_rebuild_toc_with_docling_parse, elements, toc_source_pdf)
    title = _extract_title_from_docling(doc_dict, elements)
    title_evidence = await to_thread(
        select_document_title, toc_source_pdf, {"title": title, "elements": elements}, pdf_path.name,
    )
    title = title_evidence["title"]
    language_evidence = _infer_document_language(
        elements, title, ocr_languages=ocr_languages, classified_language=classified_language
    )
    native_toc = await to_thread(_extract_native_toc_from_pdf, toc_source_pdf)

    page_count = len(doc_dict.get("pages", {}))
    figures_count = len(figures)
    headings_count = sum(1 for el in elements if el["type"] == "heading")
    tables_count = sum(1 for el in elements if el["type"] == "table")

    structure = {
        "source": str(pdf_path.name),
        "page_count": page_count,
        "title": title,
        "title_evidence": title_evidence,
        "language": language_evidence["language"],
        "language_evidence": language_evidence,
        "elements": elements,
        "figures_count": figures_count,
    }
    if native_toc:
        structure["native_toc"] = native_toc

    return StructureResult(
        document_json=structure,
        figures=figures,
        processed_pdf_path=processed_pdf_path,
        page_count=page_count,
        headings_count=headings_count,
        tables_count=tables_count,
        figures_count=figures_count,
    )
