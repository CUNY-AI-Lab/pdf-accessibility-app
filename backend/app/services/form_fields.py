from __future__ import annotations

from pathlib import Path
from typing import Any

import pikepdf

from app.services.pdf_objects import author_text, pdf_text

# Of an annotation (ISO 32000-1, table 165).
HIDDEN = 1 << 1
BUTTON_FLAG_RADIO = 1 << 15
BUTTON_FLAG_PUSHBUTTON = 1 << 16
CHOICE_FLAG_COMBO = 1 << 17
# Default on-states that authoring tools give buttons; numbered defaults such as
# Choice1 or 1 are caught by is_technical_field_name.
GENERIC_BUTTON_STATES = frozenset({"on", "off"})
GENERIC_CHECKBOX_STATES = GENERIC_BUTTON_STATES | {"yes"}


def _objgen_str(obj: Any) -> str | None:
    objgen = getattr(obj, "objgen", None)
    if (
        isinstance(objgen, tuple)
        and len(objgen) == 2
        and isinstance(objgen[0], int)
        and isinstance(objgen[1], int)
    ):
        return f"{objgen[0]} {objgen[1]}"
    return None


def _resolve_dictionary(obj: Any) -> pikepdf.Dictionary | None:
    return obj if isinstance(obj, pikepdf.Dictionary) else None


def _resolve_array(obj: Any) -> pikepdf.Array | None:
    return obj if isinstance(obj, pikepdf.Array) else None


def _normalize_text(value: Any) -> str:
    return " ".join(str(value or "").split())


def _rect_to_bbox(rect: Any) -> dict[str, float] | None:
    if not isinstance(rect, pikepdf.Array) or len(rect) < 4:
        return None
    try:
        left = float(rect[0])
        bottom = float(rect[1])
        right = float(rect[2])
        top = float(rect[3])
    except Exception:
        return None
    if right <= left or top <= bottom:
        return None
    return {
        "l": left,
        "t": top,
        "r": right,
        "b": bottom,
    }


def _iter_field_lineage(widget: pikepdf.Dictionary) -> list[pikepdf.Dictionary]:
    lineage: list[pikepdf.Dictionary] = []
    current: pikepdf.Dictionary | None = widget
    seen: set[tuple[int, int]] = set()
    while isinstance(current, pikepdf.Dictionary):
        objgen = getattr(current, "objgen", None)
        if isinstance(objgen, tuple) and objgen in seen:
            break
        if isinstance(objgen, tuple):
            seen.add(objgen)
        lineage.append(current)
        parent = current.get("/Parent")
        current = parent if isinstance(parent, pikepdf.Dictionary) else None
    return lineage


def _semantic_field_entries(lineage: list[pikepdf.Dictionary]) -> list[pikepdf.Dictionary]:
    field_entries = [
        entry
        for entry in lineage
        if isinstance(entry, pikepdf.Dictionary) and entry.get("/FT") is not None
    ]
    if field_entries:
        return field_entries
    return lineage[:1]


def _lineage_attr(lineage: list[pikepdf.Dictionary], key: str) -> Any:
    for entry in lineage:
        value = entry.get(key)
        if value is not None:
            return value
    return None


def _field_type_name(ft_value: Any, ff_value: Any) -> str:
    ft = str(ft_value or "").strip()
    flags = int(ff_value) if isinstance(ff_value, int) else 0
    if ft == "/Tx":
        return "text"
    if ft == "/Btn":
        if flags & BUTTON_FLAG_PUSHBUTTON:
            return "push_button"
        if flags & BUTTON_FLAG_RADIO:
            return "radio_button"
        return "checkbox"
    if ft == "/Ch":
        if flags & CHOICE_FLAG_COMBO:
            return "combo_box"
        return "list_box"
    if ft == "/Sig":
        return "signature"
    return ft.lstrip("/") or "unknown"


_SPOKEN_TYPES = {"text": "text field", "signature": "signature field", "push_button": "button", "unknown": "field"}


def spoken_field(annotation: Any) -> tuple[str, str] | None:
    """A form field's name and its kind, as a screen reader says them, unless
    it is hidden or no field."""
    if not isinstance(annotation, pikepdf.Dictionary) or annotation.get("/Subtype") != "/Widget":
        return None
    if int(annotation.get("/F", 0)) & HIDDEN:
        return None
    lineage = _iter_field_lineage(annotation)
    kind = _field_type_name(_lineage_attr(lineage, "/FT"), _lineage_attr(lineage, "/Ff"))
    name = _normalize_text(_lineage_attr(lineage, "/TU")) or _normalize_text(_lineage_attr(lineage, "/T"))
    return name, _SPOKEN_TYPES.get(kind, kind.replace("_", " "))


def field_value(annotation: pikepdf.Dictionary) -> str:
    """What is typed or chosen in a form field, as a PDF reader shows it and a
    screen reader says it after the field's name and kind."""
    lineage = _iter_field_lineage(annotation)
    if str(_lineage_attr(lineage, "/FT")) not in {"/Tx", "/Ch"}:
        return ""
    value, options = _lineage_attr(lineage, "/V"), _lineage_attr(lineage, "/Opt")
    # An option can be kept under another name than the one shown for it.
    shown = {
        pdf_text(option[0]): pdf_text(option[1])
        for option in (options if isinstance(options, pikepdf.Array) else [])
        if isinstance(option, pikepdf.Array) and len(option) == 2
    }
    given = map(pdf_text, value if isinstance(value, pikepdf.Array) else [value])
    return _normalize_text(", ".join(shown.get(one, one) for one in given))


def is_technical_field_name(value: str) -> bool:
    text = _normalize_text(value)
    if not text:
        return False
    lowered = text.lower()
    if lowered.startswith("topmostsubform"):
        return True
    if any(token in lowered for token in ("[0]", ".page", ".subform", "textfield")):
        return True
    if any(char in "_[]" for char in text):
        return True
    if "." in text and " " not in text:
        return True
    if text.isalnum() and any(char.isdigit() for char in text):
        return True
    return False


def field_label_quality(*, accessible_name: str, field_name: str) -> str:
    label = _normalize_text(accessible_name)
    technical_name = _normalize_text(field_name)
    if not label:
        return "missing"
    if is_technical_field_name(label):
        return "weak"
    if technical_name and label == technical_name and is_technical_field_name(technical_name):
        return "weak"
    return "good"


def kid_widget_field(widget: pikepdf.Dictionary) -> pikepdf.Dictionary | None:
    """The terminal field of a widget that is only a kid annotation: it has no
    /T of its own and its /Parent has one."""
    if _normalize_text(pdf_text(widget.get("/T"))):
        return None
    parent = _resolve_dictionary(widget.get("/Parent"))
    if parent is None or not _normalize_text(pdf_text(parent.get("/T"))):
        return None
    return parent


def name_widget_field(widget: pikepdf.Dictionary) -> None:
    """Give a widget's terminal field its partial name /T as /TU when the
    field has no name: the parent of a kid widget, or the widget itself when
    field and widget are one dictionary."""
    field = kid_widget_field(widget)
    if field is None and _normalize_text(pdf_text(widget.get("/T"))):
        field = widget
    if field is not None and not author_text(field.get("/TU")):
        field["/TU"] = pikepdf.String(author_text(field.get("/T")))


def _decode_pdf_name(name: str) -> str:
    # pikepdf resolves #xx escapes and keeps bytes that are not UTF-8 as
    # surrogates, which a pikepdf.String cannot hold.
    raw = name.removeprefix("/").encode("utf-8", "surrogateescape")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("latin-1")


def button_option_name(widget: pikepdf.Dictionary) -> str:
    """The option a radio-button or checkbox kid widget turns on: its on-state
    appearance name, which is the export value, unless that name is generic."""
    if kid_widget_field(widget) is None:
        return ""
    lineage = _iter_field_lineage(widget)
    field_type = _field_type_name(_lineage_attr(lineage, "/FT"), _lineage_attr(lineage, "/Ff"))
    if field_type == "radio_button":
        generic = GENERIC_BUTTON_STATES
    elif field_type == "checkbox":
        generic = GENERIC_CHECKBOX_STATES
    else:
        return ""
    appearances = _resolve_dictionary(widget.get("/AP"))
    normal = _resolve_dictionary(appearances.get("/N")) if appearances is not None else None
    if normal is None:
        return ""
    on_states = [key for key in normal.keys() if key != "/Off"]
    if len(on_states) != 1:
        return ""
    name = _normalize_text(_decode_pdf_name(on_states[0]))
    if not name or name.lower() in generic or is_technical_field_name(name):
        return ""
    return name


def _field_review_id(widget: pikepdf.Dictionary, terminal_field: pikepdf.Dictionary, *, page_number: int, index: int) -> str:
    widget_obj = _objgen_str(widget)
    terminal_obj = _objgen_str(terminal_field)
    if widget_obj:
        return f"field-widget-{widget_obj.replace(' ', '-')}"
    if terminal_obj:
        return f"field-{terminal_obj.replace(' ', '-')}"
    return f"field-page-{page_number}-{index}"


def _iter_widget_field_entries(pdf: pikepdf.Pdf):
    for page_number, page in enumerate(pdf.pages, start=1):
        annots = page.get("/Annots")
        if not isinstance(annots, pikepdf.Array):
            continue
        widget_index = 0
        for annot in annots:
            widget = _resolve_dictionary(annot)
            if widget is None:
                continue
            try:
                if widget.get("/Subtype") != pikepdf.Name("/Widget"):
                    continue
            except Exception:
                continue
            widget_index += 1
            lineage = _iter_field_lineage(widget)
            field_entries = _semantic_field_entries(lineage)
            terminal_field = field_entries[0] if field_entries else widget
            ft_value = _lineage_attr(field_entries, "/FT")
            ff_value = _lineage_attr(field_entries, "/Ff")
            accessible_name = _normalize_text(_lineage_attr(field_entries, "/TU"))
            field_name = _normalize_text(_lineage_attr(field_entries, "/T"))
            value_text = _normalize_text(_lineage_attr(field_entries, "/V"))
            bbox = _rect_to_bbox(widget.get("/Rect") or _lineage_attr(lineage, "/Rect"))
            yield {
                "field_review_id": _field_review_id(widget, terminal_field, page_number=page_number, index=widget_index),
                "page": page_number,
                "order": widget_index,
                "field_type": _field_type_name(ft_value, ff_value),
                "field_name": field_name,
                "accessible_name": accessible_name,
                "value_text": value_text,
                "bbox": bbox,
                "widget_objgen": _objgen_str(widget),
                "field_objgen": _objgen_str(terminal_field),
                "label_quality": field_label_quality(
                    accessible_name=accessible_name,
                    field_name=field_name,
                ),
                "_widget": widget,
                "_field": terminal_field,
                "_field_entries": field_entries,
            }


def extract_widget_fields(pdf_path: Path) -> list[dict[str, Any]]:
    fields: list[dict[str, Any]] = []
    with pikepdf.Pdf.open(pdf_path) as pdf:
        for entry in _iter_widget_field_entries(pdf):
            fields.append(
                {
                    "field_review_id": entry["field_review_id"],
                    "page": entry["page"],
                    "order": entry["order"],
                    "field_type": entry["field_type"],
                    "field_name": entry["field_name"],
                    "accessible_name": entry["accessible_name"],
                    "value_text": entry["value_text"],
                    "bbox": entry["bbox"],
                    "widget_objgen": entry["widget_objgen"],
                    "field_objgen": entry["field_objgen"],
                    "label_quality": entry["label_quality"],
                }
            )
    return fields


def apply_field_accessible_names(
    *,
    input_pdf: Path,
    output_pdf: Path,
    labels_by_review_id: dict[str, str],
) -> list[str]:
    normalized_labels = {
        str(review_id).strip(): _normalize_text(label)
        for review_id, label in labels_by_review_id.items()
        if str(review_id).strip() and _normalize_text(label)
    }
    if not normalized_labels:
        output_pdf.write_bytes(input_pdf.read_bytes())
        return []

    applied: list[str] = []
    with pikepdf.Pdf.open(input_pdf) as pdf:
        for entry in _iter_widget_field_entries(pdf):
            review_id = str(entry["field_review_id"])
            label = normalized_labels.get(review_id)
            if not label:
                continue
            widget_target = entry["_widget"]
            field_targets = [
                target
                for target in entry.get("_field_entries", [])
                if isinstance(target, pikepdf.Dictionary)
            ]
            # A label for one of several widgets of a field, such as a radio
            # option, names that widget only, not the group.
            group = kid_widget_field(widget_target)
            group_widgets = _resolve_array(group.get("/Kids")) if group is not None else None
            if group_widgets is not None and len(group_widgets) > 1:
                field_targets = []
            try:
                for field_target in field_targets:
                    field_target["/TU"] = pikepdf.String(label)
                widget_target["/TU"] = pikepdf.String(label)
                applied.append(review_id)
            except Exception:
                continue
        pdf.save(output_pdf)
    return applied


def _same_pdf_object(left: Any, right: Any) -> bool:
    left_objgen = getattr(left, "objgen", None)
    right_objgen = getattr(right, "objgen", None)
    if (
        isinstance(left_objgen, tuple)
        and len(left_objgen) == 2
        and isinstance(right_objgen, tuple)
        and len(right_objgen) == 2
    ):
        return left_objgen == right_objgen
    return left is right


def _remove_object_from_array(container: pikepdf.Array | None, target: Any) -> bool:
    if not isinstance(container, pikepdf.Array):
        return False
    removed_indexes = [
        idx for idx, item in enumerate(container) if _same_pdf_object(item, target)
    ]
    for idx in reversed(removed_indexes):
        del container[idx]
    return bool(removed_indexes)


def _field_parent(field: pikepdf.Dictionary) -> pikepdf.Dictionary | None:
    parent = field.get("/Parent")
    return parent if isinstance(parent, pikepdf.Dictionary) else None


def _remove_field_from_tree(
    *,
    field: pikepdf.Dictionary,
    root_fields: pikepdf.Array | None,
) -> bool:
    removed = False
    parent = _field_parent(field)
    if parent is not None:
        kids = _resolve_array(parent.get("/Kids"))
        removed = _remove_object_from_array(kids, field)
        if removed and isinstance(kids, pikepdf.Array):
            if len(kids) > 0:
                return True
            try:
                del parent["/Kids"]
            except Exception:
                pass
            _remove_field_from_tree(field=parent, root_fields=root_fields)
        return removed
    return _remove_object_from_array(root_fields, field)


def _cleanup_empty_acroform(pdf: pikepdf.Pdf) -> None:
    acroform = _resolve_dictionary(pdf.Root.get("/AcroForm"))
    if not isinstance(acroform, pikepdf.Dictionary):
        return
    fields = _resolve_array(acroform.get("/Fields"))
    if isinstance(fields, pikepdf.Array) and len(fields) > 0:
        return
    try:
        del pdf.Root["/AcroForm"]
    except Exception:
        pass


def remove_widget_fields(
    *,
    input_pdf: Path,
    output_pdf: Path,
    review_ids_to_remove: set[str] | list[str] | tuple[str, ...],
) -> list[str]:
    normalized_ids = {
        str(review_id).strip()
        for review_id in review_ids_to_remove
        if str(review_id).strip()
    }
    if not normalized_ids:
        output_pdf.write_bytes(input_pdf.read_bytes())
        return []

    applied: list[str] = []
    with pikepdf.Pdf.open(input_pdf) as pdf:
        entries = list(_iter_widget_field_entries(pdf))
        acroform = _resolve_dictionary(pdf.Root.get("/AcroForm"))
        root_fields = (
            _resolve_array(acroform.get("/Fields"))
            if isinstance(acroform, pikepdf.Dictionary)
            else None
        )

        for entry in entries:
            review_id = str(entry.get("field_review_id") or "").strip()
            if review_id not in normalized_ids:
                continue

            page_number = entry.get("page")
            if not isinstance(page_number, int) or page_number <= 0 or page_number > len(pdf.pages):
                continue

            page = pdf.pages[page_number - 1]
            widget = entry.get("_widget")
            if not isinstance(widget, pikepdf.Dictionary):
                continue

            annots = _resolve_array(page.get("/Annots"))
            _remove_object_from_array(annots, widget)
            if isinstance(annots, pikepdf.Array) and len(annots) == 0:
                try:
                    del page["/Annots"]
                except Exception:
                    pass

            terminal_field = entry.get("_field")
            if isinstance(terminal_field, pikepdf.Dictionary):
                _remove_field_from_tree(field=terminal_field, root_fields=root_fields)
            else:
                _remove_field_from_tree(field=widget, root_fields=root_fields)

            applied.append(review_id)

        _cleanup_empty_acroform(pdf)
        pdf.save(output_pdf)
    return applied
