"""Check tagged PDFs the way a screen reader presents them.

For each PDF this builds the reading the tags intend (the text a
tag-following screen reader hears, from ``app/services/structure_text.py``,
plus the headings with levels, Figure descriptions, list items with labels and
table cells the structure tree holds) and compares it with what a real
accessibility stack presents. ``scripts/screen_reader_compare.py`` defines
the comparison and the scores.

``pdfkit`` (macOS only) compares with what PDFKit, the engine behind Preview,
exposes to VoiceOver (``scripts/pdfkit_reading.py``, run through
``uv run --script``). ``intended`` only writes the intended readings, for the
NVDA workflow (``.github/workflows/screen-reader.yml``).

    PYTHONPATH=. uv run --frozen python scripts/screen_reader_check.py pdfkit \\
        <pdf or folder>... --out report.json [--against before.json]

A folder is searched for ``*.pdf`` at any depth; a document is named by its
path inside the folder, without ``.tagged.pdf`` or ``.pdf``.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path

import pikepdf

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS.parent))

from scripts.screen_reader_compare import (  # noqa: E402
    compare,
    print_against,
    print_summary,
    reading_from_pdfkit,
    summarize,
)


def find_pdfs(paths: list[Path]) -> dict[str, Path]:
    found: dict[str, Path] = {}
    for path in paths:
        if path.is_dir():
            for pdf in sorted(path.rglob("*.pdf")):
                name = pdf.relative_to(path).as_posix()
                found[name.removesuffix(".pdf").removesuffix(".tagged")] = pdf
        else:
            found[path.name.removesuffix(".pdf").removesuffix(".tagged")] = path
    return found


# ---------------------------------------------------------------- intended


def intended_reading(pdf_path: Path) -> dict:
    """The reading the tag tree intends, in ``screen_reader_compare``'s shape."""
    import app  # noqa: F401 - installs the PDFium guard before any PDF is opened
    from app.pipeline.page_glyphs import PdfGlyphReader
    from app.pipeline.pdfium_text import read_page_text
    from app.services.pdf_inspection import inspection_pdf
    from app.services.pdf_objects import author_text, pdf_integer, pdf_page_key
    from app.services.structure_text import (
        HEADING_LEVELS,
        MarkedContentReader,
        _standard_role,
        screen_reader_text,
    )

    reading: dict = {
        "text": screen_reader_text(pdf_path),
        "headings": [],
        "figures": [],
        "lists": [],
        "tables": [],
    }
    with PdfGlyphReader(pdf_path) as glyphs, inspection_pdf(pdf_path) as pdf:
        root = pdf.Root.get("/StructTreeRoot")
        if root is None:
            return reading
        page_index = {page.obj.objgen: index for index, page in enumerate(pdf.pages)}
        reader = MarkedContentReader(pdf, glyphs, read_page_text(pdf_path))
        role_map = root.get("/RoleMap")

        def role_of(node) -> str:
            return _standard_role(node, role_map)

        def kids_of(node) -> list:
            kids = node.get("/K")
            if kids is None:
                return []
            return list(kids) if isinstance(kids, pikepdf.Array) else [kids]

        def page_of(node, page):
            key = pdf_page_key(node.get("/Pg")) if isinstance(node, pikepdf.Dictionary) else None
            return page_index.get(key, page) if key is not None else page

        def text_of(node, page, skip: frozenset[str] = frozenset()) -> str:
            """What the element reads as, as structure_text reads it."""
            parts: list[str] = []
            reader.last_read = None

            def visit(kid, page) -> None:
                if isinstance(kid, int):
                    if page is not None:
                        parts.append(reader.read(page, None, kid) or "")
                    return
                if not isinstance(kid, pikepdf.Dictionary):
                    return
                if kid.get("/Type") == "/MCR":
                    owner = kid.get("/Pg")
                    number = page_index.get(owner.objgen) if owner is not None else page
                    if number is not None:
                        parts.append(reader.read(number, kid.get("/Stm"), int(kid.MCID)) or "")
                    return
                if kid.get("/Type") == "/OBJR":
                    return
                page = page_of(kid, page)
                role = role_of(kid)
                if "/ActualText" in kid:
                    parts.append(f" {author_text(kid.ActualText)} ")
                    reader.last_read = None
                    return
                if role in skip or role in ("Artifact", "Figure"):
                    return
                for grandchild in kids_of(kid):
                    visit(grandchild, page)

            if "/ActualText" in node:
                return author_text(node.ActualText)
            for kid in kids_of(node):
                visit(kid, page_of(node, page))
            return " ".join("".join(parts).split())

        def table(node, page) -> dict:
            rows: list[list] = []

            def collect(kid) -> None:
                role = role_of(kid)
                if role == "TR":
                    rows.append([cell for cell in kids_of(kid)
                                 if isinstance(cell, pikepdf.Dictionary)
                                 and role_of(cell) in ("TH", "TD")])
                elif role in ("THead", "TBody", "TFoot"):
                    for grandchild in kids_of(kid):
                        if isinstance(grandchild, pikepdf.Dictionary):
                            collect(grandchild)

            for kid in kids_of(node):
                if isinstance(kid, pikepdf.Dictionary):
                    collect(kid)
            taken: set[tuple[int, int]] = set()
            cells = []
            columns = 0
            for row_number, row in enumerate(rows):
                column = 0
                for cell in row:
                    while (row_number, column) in taken:
                        column += 1
                    row_span = column_span = 1
                    attributes = cell.get("/A")
                    for owner in attributes if isinstance(attributes, pikepdf.Array) else [attributes]:
                        if isinstance(owner, pikepdf.Dictionary) and owner.get("/O") == "/Table":
                            row_span = max(row_span, pdf_integer(owner.get("/RowSpan")))
                            column_span = max(column_span, pdf_integer(owner.get("/ColSpan")))
                    for r in range(row_number, row_number + row_span):
                        for c in range(column, column + column_span):
                            taken.add((r, c))
                    cells.append({
                        "row": row_number,
                        "column": column,
                        "header": role_of(cell) == "TH",
                        "text": text_of(cell, page_of(cell, page)),
                    })
                    column += column_span
                columns = max(columns, column, *(c + 1 for r, c in taken if r == row_number))
            return {"rows": len(rows), "columns": columns, "cells": cells}

        def walk(node, page, depth: int) -> None:
            if not isinstance(node, pikepdf.Dictionary) or node.get("/Type") in ("/MCR", "/OBJR"):
                return
            page = page_of(node, page)
            role = role_of(node)
            if role == "Artifact":
                return
            if role in HEADING_LEVELS:
                reading["headings"].append(
                    {"level": HEADING_LEVELS[role], "text": text_of(node, page)}
                )
                return
            if role == "Figure":
                reading["figures"].append({"alt": author_text(node.get("/Alt"))})
                return
            if role == "Table":
                reading["tables"].append(table(node, page))
                return
            if role == "L":
                entry = {"depth": depth, "items": []}
                reading["lists"].append(entry)
                nested = []
                for item in kids_of(node):
                    if not isinstance(item, pikepdf.Dictionary):
                        continue
                    if role_of(item) != "LI":
                        nested.append(item)
                        continue
                    label = " ".join(
                        text_of(kid, page) for kid in kids_of(item)
                        if isinstance(kid, pikepdf.Dictionary) and role_of(kid) == "Lbl"
                    )
                    body = " ".join(
                        text_of(kid, page, skip=frozenset({"L"})) if role_of(kid) == "LBody"
                        else ""
                        for kid in kids_of(item)
                        if isinstance(kid, pikepdf.Dictionary) and role_of(kid) != "Lbl"
                    ).strip() or text_of(item, page, skip=frozenset({"L", "Lbl"}))
                    entry["items"].append({"label": label, "text": body})
                    nested.extend(
                        grandchild for kid in kids_of(item) if isinstance(kid, pikepdf.Dictionary)
                        for grandchild in ([kid] if role_of(kid) == "L" else kids_of(kid))
                        if isinstance(grandchild, pikepdf.Dictionary)
                        and role_of(grandchild) in ("L", "Figure", "Table")
                    )
                for kid in nested:
                    walk(kid, page, depth + 1)
                return
            for kid in kids_of(node):
                walk(kid, page, depth)

        for kid in kids_of(root):
            walk(kid, None, 0)
    return reading


def _intended(item: tuple[str, Path]) -> tuple[str, dict]:
    name, path = item
    import logging

    logging.disable(logging.CRITICAL)
    try:
        return name, intended_reading(path)
    except Exception as exc:  # noqa: BLE001 - one document's failure is reported, not raised
        return name, {"error": f"tag tree: {exc!r}"}


def intended_readings(pdfs: dict[str, Path], jobs: int) -> dict[str, dict]:
    with ProcessPoolExecutor(max_workers=jobs) as pool:
        return dict(pool.map(_intended, pdfs.items()))


# ---------------------------------------------------------------- PDFKit


def _pdfkit_tree(path: Path, timeout: int) -> dict:
    command = ["uv", "run", "--quiet", "--script", str(SCRIPTS / "pdfkit_reading.py"), str(path)]
    try:
        result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8",
                                timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return {"error": f"PDFKit took longer than {timeout} s"}
    if result.returncode != 0 or not result.stdout.strip():
        return {"error": f"PDFKit reader exited {result.returncode}: "
                + result.stderr.strip()[-300:]}
    return json.loads(result.stdout)


def pdfkit_trees(pdfs: dict[str, Path], jobs: int, timeout: int) -> dict[str, dict]:
    """Run ``pdfkit_reading.py`` on each PDF, ``jobs`` at a time, each in its own
    process so that one slow document times out alone."""
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        futures = {name: pool.submit(_pdfkit_tree, path, timeout) for name, path in pdfs.items()}
        return {name: future.result() for name, future in futures.items()}


def check_pdfkit(pdfs: dict[str, Path], jobs: int, timeout: int) -> dict:
    intended = intended_readings(pdfs, jobs)
    trees = pdfkit_trees(pdfs, jobs, timeout)
    documents: dict[str, dict] = {}
    for name in pdfs:
        if "error" in intended[name]:
            documents[name] = {"error": intended[name]["error"]}
        elif "error" in trees[name]:
            documents[name] = {"error": trees[name]["error"]}
        else:
            documents[name] = {
                "pages": trees[name]["pages"],
                **compare(intended[name], reading_from_pdfkit(trees[name]["tree"])),
            }
    return {"summary": summarize(documents), "documents": documents}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    pdfkit = sub.add_parser("pdfkit", help="compare with macOS PDFKit's accessibility tree")
    pdfkit.add_argument("pdfs", type=Path, nargs="+")
    pdfkit.add_argument("--out", type=Path, help="write the full report as JSON")
    pdfkit.add_argument("--against", type=Path, help="an earlier report to compare scores with")
    pdfkit.add_argument("--jobs", type=int, default=max((os.cpu_count() or 2) // 2, 1))
    pdfkit.add_argument("--timeout", type=int, default=300, help="seconds for PDFKit per PDF")
    intended = sub.add_parser("intended", help="write the readings the tags intend")
    intended.add_argument("pdfs", type=Path, nargs="+")
    intended.add_argument("--out", type=Path, required=True)
    intended.add_argument("--jobs", type=int, default=max((os.cpu_count() or 2) // 2, 1))
    options = parser.parse_args()
    pdfs = find_pdfs(options.pdfs)
    if not pdfs:
        parser.error("no PDFs found")
    if options.command == "intended":
        readings = intended_readings(pdfs, options.jobs)
        options.out.write_text(json.dumps(readings, indent=1, ensure_ascii=False), encoding="utf-8")
        failed = [name for name, reading in readings.items() if "error" in reading]
        print(f"{len(readings) - len(failed)} intended readings written, {len(failed)} failed")
        sys.exit(1 if failed else 0)
    if sys.platform != "darwin":
        parser.error("the PDFKit check runs on macOS only")
    report = check_pdfkit(pdfs, options.jobs, options.timeout)
    if options.out:
        options.out.write_text(json.dumps(report, indent=1, ensure_ascii=False), encoding="utf-8")
    print_summary(report["summary"])
    if options.against:
        print_against(json.loads(options.against.read_text(encoding="utf-8")), report)


if __name__ == "__main__":
    main()
