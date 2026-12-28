# /// script
# requires-python = ">=3.12"
# dependencies = ["pyobjc-framework-Quartz==13.1"]
# ///
"""Dump what macOS PDFKit exposes to VoiceOver for each PDF (macOS only).

Loads each PDF into a PDFKit ``PDFView`` in this process, never shown on
screen, and walks the NSAccessibility tree the view vends. Preview and other
PDFKit apps hand VoiceOver this tree, so it is close to what VoiceOver reads
there. Reading this process's own accessibility objects needs no privacy
permission and changes no settings.

Prints one JSON object per PDF, one per line: ``{"pdf", "pages", "tree"}``,
or ``{"pdf", "error"}``. Each tree node has ``role`` and, when set,
``subrole``, ``title``, ``label``, ``value``, ``row_count``, ``column_count``,
``row``, ``column`` (a table cell's first row and column), and ``children``.
``screen_reader_check.py`` reads this; run it with ``uv run --script`` so the
PyObjC dependency stays out of the backend's lock file:

    uv run --script scripts/pdfkit_reading.py out/a.pdf out/b.pdf > pdfkit.jsonl
"""

from __future__ import annotations

import json
import sys

ATTRIBUTES = (
    ("subrole", "accessibilitySubrole"),
    ("title", "accessibilityTitle"),
    ("label", "accessibilityLabel"),
    ("value", "accessibilityValue"),
)


def _get(element, name: str):
    method = getattr(element, name, None)
    if method is None:
        return None
    try:
        return method()
    except Exception:  # noqa: BLE001 - PDFKit raises for attributes an element lacks
        return None


def _node(element, depth: int = 0) -> dict:
    role = str(_get(element, "accessibilityRole") or "")
    node: dict = {"role": role}
    for key, name in ATTRIBUTES:
        value = _get(element, name)
        if value is None or value == "":
            continue
        node[key] = value if isinstance(value, (bool, int, float)) else str(value)
    if role == "AXTable":
        node["row_count"] = int(_get(element, "accessibilityRowCount") or 0)
        node["column_count"] = int(_get(element, "accessibilityColumnCount") or 0)
    elif role == "AXCell":
        rows = _get(element, "accessibilityRowIndexRange")
        columns = _get(element, "accessibilityColumnIndexRange")
        if rows is not None and columns is not None:
            node["row"], node["column"] = int(rows.location), int(columns.location)
            node["row_span"], node["column_span"] = int(rows.length), int(columns.length)
    children = _get(element, "accessibilityChildren") or []
    if children and depth < 60:
        node["children"] = [_node(child, depth + 1) for child in children]
    return node


def main(paths: list[str]) -> None:
    from AppKit import NSApplication, NSBackingStoreBuffered, NSMakeRect, NSWindow
    from Foundation import NSURL
    from Quartz import PDFDocument, PDFView

    NSApplication.sharedApplication()
    frame = NSMakeRect(0, 0, 900, 1200)
    window = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        frame, 0, NSBackingStoreBuffered, False
    )
    for path in paths:
        view = PDFView.alloc().initWithFrame_(frame)
        document = PDFDocument.alloc().initWithURL_(NSURL.fileURLWithPath_(path))
        if document is None:
            print(json.dumps({"pdf": path, "error": "PDFKit could not open the file"}))
            continue
        view.setDocument_(document)
        window.setContentView_(view)
        record = {"pdf": path, "pages": int(document.pageCount()), "tree": _node(view)}
        print(json.dumps(record, ensure_ascii=False), flush=True)
        window.setContentView_(None)


if __name__ == "__main__":
    main(sys.argv[1:])
