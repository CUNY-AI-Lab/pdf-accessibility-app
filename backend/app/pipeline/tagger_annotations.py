"""Prepare and tag page links, widgets and other annotations."""

import math
from collections import Counter
from typing import Any

import pikepdf
from docling_core.types.doc.page import TextCellUnit
from docling_parse.pdf_parsers import DecodePageConfig

from app.pipeline.tagger_fields import FieldPlace, field_box, field_key
from app.pipeline.tagger_geometry import (
    LINK_TEXT_ELEMENT_TYPES,
    ContentTarget,
    _as_positive_int,
    _bbox_area,
    _containment_ratio,
    _element_boxes,
    _normalize_annotation_rect,
    _normalize_text,
    _rect_array_to_bbox,
    _rect_to_bbox,
    _table_cell_bbox,
    place_by_position,
)
from app.pipeline.tagger_link_labels import (
    _best_annotation_source_element,
    _infer_link_contents,
    _infer_widget_accessible_name,
    _is_generated_label,
)
from app.pipeline.tagger_ownership import _best_bbox_match
from app.pipeline.tagger_semantics import _element_accessible_text
from app.pipeline.tagger_structure import StructTreeBuilder
from app.services.form_fields import button_option_name, name_widget_field, spoken_field
from app.services.pdf_objects import pdf_text


def _tagging_page_config() -> DecodePageConfig:
    """Decode a page's text, links and widgets as docling-parse's default does.

    The default also decodes every image on the page, re-encodes it as PNG and
    keeps it in the page cache for the life of the document, so tagging a scan
    held all of its image data at once. Tagging reads no images or shapes.
    """
    config = DecodePageConfig()
    config.page_boundary = "crop_box"
    config.do_sanitization = False
    config.keep_bitmaps = False
    config.keep_shapes = False
    return config


def _get_docling_parse_page(parser_doc: Any | None, page_index: int) -> Any | None:
    """Return a docling-parse page object for a 0-indexed page, if available."""
    if parser_doc is None:
        return None

    page_no = page_index + 1  # docling-parse is 1-indexed
    try:
        if page_no > parser_doc.number_of_pages():
            return None
        return parser_doc.get_page(page_no, config=_tagging_page_config())
    except Exception:
        return None


def _extract_docling_parse_text_cells(page: Any, unit: TextCellUnit) -> list[dict]:
    """Extract normalized text cells from a docling-parse page."""
    cells: list[dict] = []
    try:
        iterator = page.iterate_cells(unit)
    except Exception:
        return cells

    for cell in iterator:
        bbox = _rect_to_bbox(cell.rect)
        if not bbox:
            continue
        raw_text = " ".join(str(getattr(cell, "text", "") or getattr(cell, "orig", "")).split()).strip()
        text = _normalize_text(raw_text)
        cells.append({
            "bbox": bbox,
            "display_text": raw_text,
            "text": text,
            "index": _as_positive_int(getattr(cell, "index", len(cells) + 1), default=len(cells) + 1),
        })
    return cells


def _build_docling_parse_page_words(
    parser_doc: Any | None,
    page_index: int,
    cache: dict[int, list[dict]],
) -> list[dict]:
    """Extract word-level text cells from docling-parse for one page."""
    if parser_doc is None:
        return []
    if page_index in cache:
        return cache[page_index]

    page = _get_docling_parse_page(parser_doc, page_index)
    if page is None:
        cache[page_index] = []
        return []

    words = _extract_docling_parse_text_cells(page, TextCellUnit.WORD)
    cache[page_index] = words
    return words


def _build_docling_parse_page_hyperlinks(
    parser_doc: Any | None,
    page_index: int,
    cache: dict[int, list[dict]],
) -> list[dict]:
    """Extract hyperlink rectangles and metadata from docling-parse for one page."""
    if parser_doc is None:
        return []
    if page_index in cache:
        return cache[page_index]

    page = _get_docling_parse_page(parser_doc, page_index)
    if page is None:
        cache[page_index] = []
        return []

    hyperlinks: list[dict] = []
    for link in getattr(page, "hyperlinks", []) or []:
        bbox = _rect_to_bbox(getattr(link, "rect", None))
        if not bbox:
            continue
        hyperlinks.append({
            "bbox": bbox,
            "uri": str(getattr(link, "uri", "") or "").strip(),
            "widget_text": " ".join(str(getattr(link, "widget_text", "") or "").split()).strip(),
            "widget_description": " ".join(str(getattr(link, "widget_description", "") or "").split()).strip(),
            "index": _as_positive_int(getattr(link, "index", len(hyperlinks) + 1), default=len(hyperlinks) + 1),
        })

    cache[page_index] = hyperlinks
    return hyperlinks


def _build_docling_parse_page_widgets(
    parser_doc: Any | None,
    page_index: int,
    cache: dict[int, list[dict]],
) -> list[dict]:
    """Extract widget rectangles and metadata from docling-parse for one page."""
    if parser_doc is None:
        return []
    if page_index in cache:
        return cache[page_index]

    page = _get_docling_parse_page(parser_doc, page_index)
    if page is None:
        cache[page_index] = []
        return []

    widgets: list[dict] = []
    for widget in getattr(page, "widgets", []) or []:
        bbox = _rect_to_bbox(getattr(widget, "rect", None))
        if not bbox:
            continue
        widgets.append({
            "bbox": bbox,
            "field_name": " ".join(str(getattr(widget, "widget_field_name", "") or "").split()).strip(),
            "description": " ".join(str(getattr(widget, "widget_description", "") or "").split()).strip(),
            "text": " ".join(str(getattr(widget, "widget_text", "") or "").split()).strip(),
            "field_type": str(getattr(widget, "widget_field_type", "") or "").strip(),
            "index": _as_positive_int(getattr(widget, "index", len(widgets) + 1), default=len(widgets) + 1),
        })

    cache[page_index] = widgets
    return widgets


# The share of an element a link covers when the element is the link.
WHOLE_LINK_SHARE = 0.6


def _hide_if_unseen(annotation: pikepdf.Object, has_words: bool) -> bool:
    """Hide a link that is nothing to anyone, so that nobody hears it. Some
    software writes one with no size for the second line of a wrapped address,
    or one on the space before a link. The first can't be seen or clicked, and
    the second does nothing when it has no destination either."""
    rect = annotation.get("/Rect")
    sizeless = isinstance(rect, pikepdf.Array) and len(rect) >= 4 and not _rect_array_to_bbox(rect)
    empty = not (has_words or any(key in annotation for key in ("/A", "/Dest", "/AA"))) and _is_generated_label(
        pdf_text(annotation.get("/Contents")).strip(), "", False
    )
    if not (sizeless or empty):
        return False
    annotation["/F"] = int(annotation.get("/F", 0)) | 2
    return True


def _wordless_under(annotation: pikepdf.Object, elements: list[dict]) -> dict | None:
    """The picture, or the silent text such as a page's footer, that a link is
    on: most of the link is in it, and not in any text that is spoken."""
    rect = _rect_array_to_bbox(annotation.get("/Rect"))
    if rect is None:
        return None
    under = []
    for element in elements:
        share = max((_containment_ratio(rect, box) for box in _element_boxes(element)), default=0.0)
        if share <= 0.5:
            continue
        if element.get("type") in LINK_TEXT_ELEMENT_TYPES | {"table"}:
            return None
        if element.get("type") in {"figure", "artifact"} and element.get("reading_order") is not None:
            under.append((share, element))
    return max(under, key=lambda found: found[0])[1] if under else None


def _link_order(annotation: pikepdf.Object, elements: list[dict]) -> float:
    """Where a link with no text of its own is read on the page."""
    if under := _wordless_under(annotation, elements):
        return under["reading_order"] + 0.5
    rect = _rect_array_to_bbox(annotation.get("/Rect"))
    order = rect and place_by_position(
        rect,
        (
            (element["reading_order"], box)
            for element in elements
            if element.get("reading_order") is not None and element.get("type") != "artifact"
            for box in _element_boxes(element)
        ),
    )
    return math.inf if order is None else order


def _tag_link_annotations(
    page: pikepdf.Page,
    page_ref: pikepdf.Object,
    builder: StructTreeBuilder,
    page_elements: list[dict[str, Any]] | None = None,
    docling_page_words: list[dict[str, Any]] | None = None,
    docling_page_hyperlinks: list[dict[str, Any]] | None = None,
    link_words: dict[tuple[int, int], str] | None = None,
) -> int:
    """Tag link annotations as /Link struct elements using OBJR."""
    annots = page.get("/Annots")
    if not isinstance(annots, pikepdf.Array):
        return 0

    has_link_annotation = False
    tagged = 0
    # The rest of a link comes after the link itself.
    for idx, annotation in sorted(
        enumerate(annots), key=lambda numbered: numbered[1].objgen in builder.rest_of_link
    ):
        try:
            if annotation.get("/Subtype") != pikepdf.Name("/Link"):
                continue
        except Exception:
            continue
        has_link_annotation = True
        if _hide_if_unseen(annotation, annotation.objgen in (link_words or {})):
            continue
        _normalize_annotation_rect(annotation)
        current_contents = pdf_text(annotation.get("/Contents")).strip()
        inferred_contents = _infer_link_contents(
            annotation,
            page_elements,
            page_words=docling_page_words,
            page_hyperlinks=docling_page_hyperlinks,
            own_words=(link_words or {}).get(annotation.objgen, ""),
        )
        if inferred_contents and inferred_contents != current_contents:
            annotation["/Contents"] = pikepdf.String(inferred_contents)

        if not getattr(annotation, "is_indirect", False):
            try:
                annotation = builder.pdf.make_indirect(pikepdf.Dictionary(annotation))
                annots[idx] = annotation
            except Exception:
                continue

        parent_struct = _annotation_parent(annotation, page_elements, builder)
        # A second link to the same place with no words of its own, such as one
        # left on the space after the first, is the rest of that one.
        if annotation.objgen not in (link_words or {}):
            beside = parent_struct or _annotation_parent(
                annotation, page_elements, builder, margin=6.0
            )
            twin = builder.speaking_link_like(annotation, beside)
            if twin is not None:
                builder.rest_of_link[annotation.objgen] = twin
        with builder.at_reading_order(_link_order(annotation, page_elements or [])):
            if builder.add_link_annotation(page_ref, annotation, parent=parent_struct):
                tagged += 1

    if has_link_annotation:
        page["/Tabs"] = pikepdf.Name("/S")

    return tagged


def _link_boxes(annotation: pikepdf.Object) -> list[dict[str, float]]:
    """Where a link is on the page. QuadPoints describe each line of a wrapped
    link; its Rect alone would also capture unrelated words between them."""
    boxes = []
    quads = annotation.get("/QuadPoints")
    if isinstance(quads, pikepdf.Array) and len(quads) % 8 == 0:
        try:
            for offset in range(0, len(quads), 8):
                points = [float(quads[offset + i]) for i in range(8)]
                box = {"l": min(points[::2]), "r": max(points[::2]),
                       "b": min(points[1::2]), "t": max(points[1::2])}
                if all(math.isfinite(value) for value in points) and _bbox_area(box) > 0:
                    boxes.append(box)
        except (TypeError, ValueError):
            boxes = []
    if not boxes and (box := _rect_array_to_bbox(annotation.get("/Rect"))):
        boxes.append(box)
    return boxes


def _page_link_targets(page: pikepdf.Page, builder: StructTreeBuilder) -> list[ContentTarget]:
    """Each box of a page's links, for text to belong to."""
    annots = page.get("/Annots")
    if not isinstance(annots, pikepdf.Array):
        return []
    targets = []
    for index, annotation in enumerate(annots):
        if not isinstance(annotation, pikepdf.Dictionary) or annotation.get("/Subtype") != "/Link":
            continue
        _normalize_annotation_rect(annotation)
        if not annotation.is_indirect:
            annotation = builder.pdf.make_indirect(pikepdf.Dictionary(annotation))
            annots[index] = annotation
        targets += [
            ContentTarget(-1, box=box, link_key=annotation.objgen, annotation=annotation)
            for box in _link_boxes(annotation)
        ]
    return targets


def _note_whole_links(
    owners: dict[tuple, ContentTarget | None], builder: StructTreeBuilder
) -> None:
    """Note the links that are the element or cell they are in, by how much of
    its text they hold."""
    letters: dict[tuple, Counter] = {}
    for key, owner in owners.items():
        if owner is not None and key[0].strip():
            letters.setdefault((owner.elem_idx, owner.cell_key), Counter())[owner.link_key] += 1
    for held in letters.values():
        links = [link for link in held if link is not None]
        if len(links) == 1 and held[links[0]] >= WHOLE_LINK_SHARE * held.total():
            builder.whole_links.add(links[0])


def _annotation_parent(annotation, elements, builder, margin: float = 0.0):
    # A link on a picture is read after it, not in text that its edge touches.
    if _wordless_under(annotation, elements or []) and not margin:
        return None
    source = _best_annotation_source_element(
        annotation, elements, allowed_types=LINK_TEXT_ELEMENT_TYPES | {"table"}, margin=margin,
    )
    if source is None or source.get("type") != "table":
        return builder.source_element_struct(source)
    cells = builder._fragmented_table_cache.get(id(source), {})
    cell = _best_bbox_match(_rect_array_to_bbox(annotation.get("/Rect")),
                           [dict(c, bbox=_table_cell_bbox(source, c)) for c in source.get("cells", [])])
    return cells.get((cell.get("row"), cell.get("col"))) if cell else None


def _widget_label_order(annotation: pikepdf.Object, elements: list[dict]) -> float | None:
    """Place a field just after the closest label to its left on the same
    line, or, failing that, the closest text above it. The label of a checkbox
    or radio button is the text that follows it (WCAG technique G162)."""
    rect = _rect_array_to_bbox(annotation.get("/Rect"))
    if rect is None:
        return None
    _, kind = spoken_field(annotation) or ("", "")
    follows = []
    same_line = []
    above = []
    for element in elements:
        if element.get("type") not in LINK_TEXT_ELEMENT_TYPES or not _element_accessible_text(element):
            continue
        order = element.get("reading_order")
        if order is None:
            continue
        for box in _element_boxes(element):
            middle = (box["b"] + box["t"]) / 2
            if rect["b"] <= middle <= rect["t"] and box["l"] < rect["l"]:
                same_line.append((max(0, rect["l"] - box["r"]), -order, order))
            elif rect["b"] <= middle <= rect["t"] and kind in {"checkbox", "radio button"}:
                follows.append((box["l"] - rect["r"], order))
            elif box["b"] >= rect["t"]:
                horizontal_gap = max(box["l"] - rect["r"], rect["l"] - box["r"], 0)
                above.append((box["b"] - rect["t"], horizontal_gap, -order, order))
    if follows:
        return min(follows)[-1] - 0.5
    if same_line:
        return min(same_line)[-1] + 0.5
    if above:
        return min(above)[-1] + 0.5
    return None


def _tag_widget_annotations(
    page: pikepdf.Page,
    page_ref: pikepdf.Object,
    builder: StructTreeBuilder,
    docling_page_widgets: list[dict[str, Any]] | None = None,
    page_elements: list[dict[str, Any]] | None = None,
    places: dict[tuple[float, ...], FieldPlace] | None = None,
) -> int:
    """Tag widget annotations as /Form struct elements using OBJR, each where
    ``places`` has it or else after its label."""
    annots = page.get("/Annots")
    if not isinstance(annots, pikepdf.Array):
        return 0

    tagged = 0
    for idx, annotation in enumerate(annots):
        try:
            if annotation.get("/Subtype") != pikepdf.Name("/Widget"):
                continue
        except Exception:
            continue

        _normalize_annotation_rect(annotation)
        if not pdf_text(annotation.get("/TU")).strip():
            inferred_name = _infer_widget_accessible_name(
                annotation, docling_page_widgets
            ) or button_option_name(annotation)
            if inferred_name:
                annotation["/TU"] = pikepdf.String(inferred_name)
        # A kid widget's /TU names one option; readers and PDF/UA take the
        # field's name from the terminal field itself. docling-parse does not
        # report every widget (choice fields, some radio buttons), so a field
        # it leaves unnamed is named from its own /T.
        name_widget_field(annotation)

        if not getattr(annotation, "is_indirect", False):
            try:
                annotation = builder.pdf.make_indirect(pikepdf.Dictionary(annotation))
                annots[idx] = annotation
            except Exception:
                continue

        box = field_box(annotation)
        place = (places or {}).get(field_key(box)) if box is not None else None
        parent = _struct_of(place, builder) if place is not None else None
        order = _widget_label_order(annotation, page_elements or [])
        if place is not None and parent is None and (place.after or place.element.get("type") == "table"):
            # In a row the table has no words in, so not one of its cells.
            order = place.element.get("reading_order", 0) + 1 - 0.5 / (1 + place.turn)
        with builder.at_reading_order(order):
            if builder.add_widget_annotation(
                page_ref, annotation, parent=parent, part=place.part if place is not None and parent is not None else None
            ):
                tagged += 1

    return tagged


def _struct_of(place: FieldPlace, builder: StructTreeBuilder) -> pikepdf.Object | None:
    """The tag of the element or cell a field is in, if it is in one."""
    if place.after:
        return None
    if place.element.get("type") != "table":
        return builder.source_element_struct(place.element)
    return builder._fragmented_table_cache.get(id(place.element), {}).get(place.cell) if place.cell else None


def _tag_generic_annotations(
    page: pikepdf.Page,
    page_ref: pikepdf.Object,
    builder: StructTreeBuilder,
) -> int:
    """Tag non-link, non-widget annotations as /Annot struct elements using OBJR."""
    annots = page.get("/Annots")
    if not isinstance(annots, pikepdf.Array):
        return 0

    tagged = 0
    for idx, annotation in enumerate(annots):
        try:
            subtype = annotation.get("/Subtype")
            if subtype in (
                pikepdf.Name("/Link"),
                pikepdf.Name("/TrapNet"),
                pikepdf.Name("/Widget"),
                pikepdf.Name("/PrinterMark"),
            ):
                continue
        except Exception:
            continue

        _normalize_annotation_rect(annotation)
        if not getattr(annotation, "is_indirect", False):
            try:
                annotation = builder.pdf.make_indirect(pikepdf.Dictionary(annotation))
                annots[idx] = annotation
            except Exception:
                continue

        if builder.add_generic_annotation(page_ref, annotation):
            tagged += 1

    return tagged


def _prune_incidental_annotations(page: pikepdf.Page) -> int:
    """Remove annotation subtypes that PDF/UA does not permit as accessible content."""
    annots = page.get("/Annots")
    if not isinstance(annots, pikepdf.Array) or len(annots) == 0:
        return 0

    filtered = pikepdf.Array()
    removed = 0
    incidental_subtypes = {
        pikepdf.Name("/TrapNet"),
        pikepdf.Name("/PrinterMark"),
    }

    for annotation in annots:
        try:
            if annotation.get("/Subtype") in incidental_subtypes:
                removed += 1
                continue
        except Exception:
            pass
        filtered.append(annotation)

    if removed == 0:
        return 0

    if len(filtered) == 0:
        try:
            del page["/Annots"]
        except Exception:
            page["/Annots"] = pikepdf.Array()
    else:
        page["/Annots"] = filtered

    return removed


def _infer_annotation_contents(
    annotation: pikepdf.Object,
    subtype: pikepdf.Object | None,
) -> str:
    """Generate a meaningful /Contents string based on annotation subtype."""
    subtype_str = str(subtype) if subtype else ""

    # Markup annotations
    if subtype_str == "/Highlight":
        return "Highlighted text"
    if subtype_str == "/StrikeOut":
        return "Strikethrough text"
    if subtype_str == "/Underline":
        return "Underlined text"
    if subtype_str == "/Squiggly":
        return "Squiggly-underlined text"

    # Text note — extract user comment if present
    if subtype_str in ("/Text", "/Note"):
        try:
            contents = pdf_text(annotation.get("/Contents")).strip()
            if contents:
                return contents
        except Exception:
            pass
        return "Text note"

    # Free text annotation
    if subtype_str == "/FreeText":
        try:
            contents = pdf_text(annotation.get("/Contents")).strip()
            if contents:
                return contents
        except Exception:
            pass
        return "Free text annotation"

    # File attachment — extract filename
    if subtype_str == "/FileAttachment":
        try:
            fs = annotation.get("/FS")
            if fs is not None and hasattr(fs, "get"):
                filename = str(fs.get("/UF") or fs.get("/F") or "").strip()
                if filename:
                    return f"File attachment: {filename}"
        except Exception:
            pass
        return "File attachment"

    # Stamp
    if subtype_str == "/Stamp":
        try:
            name = pdf_text(annotation.get("/Name")).strip().lstrip("/")
            if name:
                return f"Stamp: {name}"
        except Exception:
            pass
        return "Stamp annotation"

    # Caret (insertion point)
    if subtype_str == "/Caret":
        return "Insertion mark"

    # Ink (freehand drawing)
    if subtype_str == "/Ink":
        return "Freehand drawing"

    # Fallback — use cleaned subtype name
    if subtype_str.startswith("/"):
        return f"{subtype_str[1:]} annotation"
    return "Annotation"


def _ensure_annotation_baseline(page: pikepdf.Page):
    """Apply baseline PDF/UA annotation requirements on a page."""
    _prune_incidental_annotations(page)
    annots = page.get("/Annots")
    if not isinstance(annots, pikepdf.Array) or len(annots) == 0:
        return

    page["/Tabs"] = pikepdf.Name("/S")

    for annotation in annots:
        try:
            _normalize_annotation_rect(annotation)
            subtype = annotation.get("/Subtype")
            if subtype == pikepdf.Name("/Widget"):
                continue
            if pdf_text(annotation.get("/Contents")).strip():
                continue
            if subtype == pikepdf.Name("/Link"):
                annotation["/Contents"] = pikepdf.String(_infer_link_contents(annotation))
            else:
                annotation["/Contents"] = pikepdf.String(
                    _infer_annotation_contents(annotation, subtype)
                )
        except Exception:
            continue
