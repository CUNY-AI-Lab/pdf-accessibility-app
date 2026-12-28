"""Recover table structure after tagging, without changing content ownership.

A table that continues on the next page is one Table (ISO 32000-1, Table
337: its header rows "may be redrawn at the top of each table fragment",
and there is still one THead). Its rows on the next page are tagged under
the Table of the page before, so that page's headers apply to them,
and a header row the next page repeats is an Artifact, as the PDF
Association's Tagged PDF Best Practice Guide (4.2.6) asks.

A table continues when it is the last body block on its page (headers,
footers and other artifacts aside) and the next page's first body block is
a table, near the bottom and top edges, with the same number of columns,
column starts and sides, no caption of its own (or one saying it
continues), and no header row except a repeat of the first table's. The
first table must get a header row: from its extractor, the tagger's
inference, the headings above it, or the model decision that sets its
headers. Or the model made the first table a layout (a list or text
block), and then the part on the next page, with no header cells of its
own, is the same layout. This follows Docling's open proposal
(docling#2976) and MinerU's and Azure Document Intelligence's merges: the
last and first body blocks, column count, aligned left edges, repeated
header rows stripped.
"""

import re
from collections import defaultdict
from collections.abc import Collection, Iterable, Iterator
from statistics import median
from typing import TYPE_CHECKING

import pikepdf

from app.pipeline.page_frame import PageFrame
from app.pipeline.page_glyphs import MeasuredGlyph, union_bbox
from app.pipeline.tagger_ownership import _content_targets, _owner_of
from app.services.table_decisions import has_headers, header_selection, is_decided, table_action

# Blocks that can go on a list item, inside its body, after its first words:
# its later paragraphs, or a picture or formula it holds.
GO_IN_LIST_ITEMS = frozenset({"paragraph", "figure", "formula", "code"})

if TYPE_CHECKING:
    from app.pipeline.tagger_structure import StructTreeBuilder


HEADER_FLAGS = ("is_header", "column_header", "row_header")
# Docling's frame, in points: the bottom and top bands a continued table
# ends and starts in, and how far its column starts and sides may move.
CONTINUATION_EDGE = 108.0
CONTINUATION_COLUMN_SLACK = 12.0
CONTINUATION_SIDE_SLACK = 8.0
CONTINUED_CAPTION = re.compile(r"\bcont(?:inued|['’]d|\.)|续", re.IGNORECASE)
NON_BODY_TYPES = {"artifact", "page_header", "page_footer"}


def _column_starts(table: dict, frame: PageFrame | None = None) -> list[float]:
    """Each column's median text start, in user space or, given the page's
    frame, in Docling's (the page as displayed)."""
    columns = []
    for col in range(table.get("num_cols", 0)):
        xs = [
            (frame.to_docling(c["bbox"]) if frame else c["bbox"])["l"]
            for c in table.get("cells", [])
            if c.get("col", 0) == col
            and c.get("col_span", 1) == 1
            and c.get("bbox")
            and str(c.get("text") or "").strip()
        ]
        if not xs:
            return []
        columns.append(median(xs))
    return columns


def _text(value) -> str:
    return " ".join(str(value or "").split())


def _table_review_id(table: dict) -> str:
    """The id the table's review and fidelity give it: its own, or its index
    among the structure's elements."""
    return str(table.get("review_id") or f"review-{table.get('_docling_order')}")


def _scope(cell: dict) -> str | None:
    """The scope the tagger gives a header cell (see _ensure_fragmented_table)."""
    if not any(cell.get(flag) for flag in HEADER_FLAGS):
        return None
    if cell.get("author_scope") in {"Row", "Column", "Both"}:
        return cell["author_scope"]
    if cell.get("row_header"):
        return "Row"
    if cell.get("column_header"):
        return "Column"
    return "Row" if cell.get("col", 0) == 0 else "Column"


def _cells(table: dict) -> list[dict]:
    return [c for c in table.get("cells", []) if isinstance(c, dict)]


def _row(cells: list[dict], row: int) -> list[tuple[int, int, str]]:
    """A row's cells that hold words. A blank one may or may not be listed."""
    return sorted(
        (c.get("col", 0), c.get("col_span", 1), text)
        for c in cells
        if c.get("row", 0) == row and (text := _text(c.get("text")))
    )


def _column_header_rows(table: dict) -> list[int]:
    return sorted({c.get("row", 0) for c in _cells(table) if _scope(c) in {"Column", "Both"}})


def _spans(cell: dict, table: dict) -> bool:
    """Whether a cell is as wide as its table, so that it heads no single row."""
    return cell.get("col_span", 1) >= table.get("num_cols", 0) > 1


def _header_rows(table: dict) -> list[list[tuple[int, int, str]]] | None:
    """The header rows the tagger will give a table, each as its cells'
    (column, span, text): the rows its extractor or inference marked, the
    headings recovered above it, or the rows of the first model decision
    that will set its headers (see _apply_model_table_headers). None when
    it gets no header row."""
    if table.get("_layout_table") or table.get("_table_readability"):
        return None
    cells = _cells(table)
    if any(c.get(flag) for c in cells for flag in HEADER_FLAGS):
        rows = _column_header_rows(table)
    elif headings := table.get("_external_table_headers"):
        return [[(col, 1, _text(h.get("text"))) for col, h in enumerate(headings)]]
    else:
        rows = next(
            (
                sorted(set(item.get("header_rows") or []))
                for item in table.get("table_llm_decisions", [])
                if table_action(item) == "set_table_headers" and header_selection(table, item)
            ),
            [],
        )
    header = [_row(cells, row) for row in rows]
    return header if any(text for row in header for _, _, text in row) else None


def _by_column(rows: list[list[tuple[int, int, str]]]) -> dict[tuple[int, int], str]:
    """What some rows say in each column, or in each run of columns a cell of
    theirs is over. Which row a label is in is left out: one beside two others
    can be listed in either's row, and one printed on two lines in both."""
    said: dict[tuple[int, int], str] = {}
    for col, span, text in (cell for row in rows for cell in row):
        said[col, span] = f"{said[col, span]} {text}" if (col, span) in said else text
    return said


def _repeated_rows(header: list[list[tuple[int, int, str]]], table: dict) -> int:
    """How many leading rows of ``table`` repeat ``header``, saying the same in
    every column."""
    cells, wanted = _cells(table), _by_column(header)
    rows: list[list[tuple[int, int, str]]] = []
    for row in range(1 + max((c.get("row", 0) for c in cells), default=-1)):
        rows.append(_row(cells, row))
        said = _by_column(rows)
        if any(not wanted.get(at, "").startswith(text) for at, text in said.items()):
            break
        if said == wanted:
            while len(rows) < len(header) and not _row(cells, len(rows)):
                rows.append([])
            return len(rows)
    return 0


def other_header(root: dict, table: dict) -> tuple[list[str], list[str]] | None:
    """The header rows of a table and of its part on a later page, when that
    part has some of its own that are not a repeat, and so are read as well."""
    header, own = _header_rows(root), _header_rows(table)
    if table is root or not header or not own or _repeated_rows(header, table):
        return None
    begun, here = ([text for row in rows for _, _, text in row if text] for rows in (header, own))
    return begun, here


def _body_blocks(elements: list[dict]) -> list[dict]:
    return [
        e
        for e in elements
        if isinstance(e.get("bbox"), dict) and e.get("type") not in NON_BODY_TYPES
    ]


def _page_height(frame: PageFrame) -> float:
    if frame.rotation in (90, 270):
        return frame.right - frame.left
    return frame.top - frame.bottom


def table_continued_in(table: dict, before: list[dict]) -> dict | None:
    """The table on the page before that this one, said to go on from there,
    is the rest of: the last in as many columns, as a key or another table
    can be printed below it."""
    tables = [e for e in before if e.get("type") == "table" and e.get("num_cols") == table.get("num_cols")]
    return tables[-1] if tables else None


def tables_in_line(
    previous: list[dict], current: list[dict], frames: tuple[PageFrame, PageFrame]
) -> tuple[dict, dict] | None:
    """A page's last body block and the next page's first, if both are tables
    placed as one that runs over the page break is. A table's own `continues`
    says instead, when a person or a model that saw both pages set it."""
    if said := [e for e in current if e.get("type") == "table" and "continues" in e]:
        rest = next((e for e in said if e["continues"]), None)
        first = rest and table_continued_in(rest, previous)
        return (first, rest) if first and rest else None
    before, after = _body_blocks(previous), _body_blocks(current)
    if not before or not after:
        return None
    previous_frame, frame = frames
    last = min(before, key=lambda e: previous_frame.to_docling(e["bbox"])["b"])
    first = max(after, key=lambda e: frame.to_docling(e["bbox"])["t"])
    if last.get("type") != "table" or first.get("type") != "table":
        return None
    if not 2 <= first.get("num_cols", 0) == last.get("num_cols", 0):
        return None
    a, b = previous_frame.to_docling(last["bbox"]), frame.to_docling(first["bbox"])
    if a["b"] > CONTINUATION_EDGE or _page_height(frame) - b["t"] > CONTINUATION_EDGE:
        return None
    if any(abs(a[side] - b[side]) > CONTINUATION_SIDE_SLACK for side in ("l", "r")):
        return None
    xs, ys = _column_starts(last, previous_frame), _column_starts(first, frame)
    if (
        len(xs) < 2
        or len(xs) != len(ys)
        or any(abs(x - y) > CONTINUATION_COLUMN_SLACK for x, y in zip(xs, ys, strict=True))
    ):
        return None
    return last, first


def share_header_columns(pages: dict[int, list[dict]], frames: list[PageFrame]) -> None:
    """Give a table that goes on over pages one header column. Each
    of its pages may have been decided on apart from the others, so what was
    said last about a column counts on all of them, and a guess gives way to
    it. A column whose cells were told apart stays as it is. A cell that a
    page break cut is one cell too, and what was said last of a part counts."""
    tables: list[list[dict]] = []
    for number in sorted(pages):
        if number - 1 not in pages:
            continue
        parts = tables_in_line(pages[number - 1], pages[number], (frames[number - 1], frames[number]))
        if parts is None:
            continue
        before, part = parts
        if tables and tables[-1][-1] is before:
            tables[-1].append(part)
        else:
            tables.append([before, part])
    for table in tables:
        cut = [(above, below) for above, below in zip(table, table[1:], strict=False) if below.get("row_continues")]
        # Both ways, as a row can run over more than two pages.
        for above, below in [*cut, *reversed(cut)]:
            _share_header_of_cut_row(above, below)
        for column in range(table[0].get("num_cols", 0)):
            held = [(part, names) for part in table if (names := _row_names(part, column))]
            said = [
                (max(cell["header_given"] for cell in names), heads_row(names[0]))
                for _, names in held
                if all(cell.get("header_given") for cell in names) and len(set(map(heads_row, names))) == 1
            ]
            if not said:
                continue
            _, headers = max(said)
            for part, names in held:
                if len(set(map(heads_row, names))) == 1 or not all(c.get("header_given") for c in names):
                    _set_header_column(part, column, headers)


def _share_header_of_cut_row(above: dict, below: dict) -> None:
    last = above.get("num_rows", 0) - 1
    begun = {
        c.get("col", 0): c for c in _cells(above) if c.get("row", 0) <= last < c.get("row", 0) + c.get("row_span", 1)
    }
    for cell in _cells(below):
        if cell.get("row", 0) or not (other := begun.get(cell.get("col", 0))):
            continue
        said, unsaid = sorted((cell, other), key=lambda part: part.get("header_given") or 0, reverse=True)
        if said.get("header_given"):
            for key in (*HEADER_FLAGS, "author_scope", "header_given"):
                unsaid.pop(key, None)
                if key in said:
                    unsaid[key] = said[key]


def heads_row(cell: dict) -> bool:
    return _scope(cell) in {"Row", "Both"}


def _row_names(table: dict, column: int) -> list[dict]:
    """The cells of a column that could name their rows."""
    top = _column_header_rows(table)
    return [
        cell
        for cell in _cells(table)
        if cell.get("col", 0) == column
        and cell.get("row", 0) not in top
        and _text(cell.get("text"))
        and not _spans(cell, table)
    ]


def _set_header_column(table: dict, column: int, headers: bool) -> None:
    top = _column_header_rows(table)
    for cell in _cells(table):
        if cell.get("col", 0) == column and cell.get("row", 0) not in top and not _spans(cell, table):
            cell["is_header"] = cell["row_header"] = headers


def pages_made_together(
    wanted: Iterable[int], pages: dict[int, list[dict]], frames: list[PageFrame]
) -> set[int]:
    """``wanted``, with every page that a table, a paragraph or a list inside
    another may run on from or to: their tags are one structure, so they are
    made together."""
    tied: dict[int, set[int]] = defaultdict(set)
    parts: dict[object, list[int]] = defaultdict(list)
    for number, elements in pages.items():
        if tables_in_line(pages.get(number - 1, []), elements, (frames[number - 1], frames[number])):
            parts[number].extend((number - 1, number))
        if number and _in_a_list(elements) and _in_a_list(reversed(pages.get(number - 1, []))):
            parts[("list", number)].extend((number - 1, number))
        for ref in {elem["continued_ref"] for elem in elements if elem.get("continued_ref")}:
            parts[("text", ref)].append(number)
    for group in parts.values():
        for number in group:
            tied[number].update(group)
    together = set(wanted)
    waiting = list(together)
    while waiting:
        new = tied[waiting.pop()] - together
        together |= new
        waiting.extend(new)
    return together


def _in_a_list(elements: Iterable[dict]) -> bool:
    """Whether the first of these that is spoken is an entry of a list, or a
    block that belongs to one (see group_lists_in_order)."""
    first = next((elem for elem in elements if elem.get("type") != "artifact"), {})
    return first.get("type") == "list_item" or (
        first.get("type") in GO_IN_LIST_ITEMS and first.get("list_level") is not None
    )


def _continued_table(
    previous: list[dict], current: list[dict], frames: tuple[PageFrame, PageFrame]
) -> tuple[dict, dict] | None:
    """The table the first body block of this page continues, and that
    block, judged before its own headers are inferred: the first table of
    the run (it carries the header rows or the model's layout), and this
    page's part. A table said to go on does, whatever headers it has."""
    if (in_line := tables_in_line(previous, current, frames)) is None:
        return None
    last, first = in_line
    root = last.get("_continues_table") or last
    if first.get("continues"):
        return root, first
    header = _header_rows(root)
    # A layout the model made of the table (_model_table_layout) has no header.
    layout = (root.get("_layout_table") or {}).get("model_kind")
    if (
        (header is None and layout is None)
        or first.get("_table_readability")
        or first.get("num_cols", 0) != root.get("num_cols", 0)
        or (
            _text(first.get("caption"))
            and not CONTINUED_CAPTION.search(_text(first.get("caption")))
        )
        or (
            has_headers(first)
            if header is None
            else not set(_column_header_rows(first)) <= set(range(_repeated_rows(header, first)))
        )
    ):
        return None
    return root, first


def _mark_table_continuation(root: dict, table: dict, elements: list[dict]) -> bool:
    """Once this page's headers are inferred, mark ``table`` as rows of
    ``root`` (_finish_table_structure joins them), unless it now has a
    header row of its own, which it can have if it was said to go on. A
    header row repeating the root's becomes an Artifact element over its
    cells, and the rows after it are renumbered."""
    if table.get("_layout_table") or table.get("_external_table_headers"):
        return False
    said = bool(table.get("continues"))
    header = _header_rows(root)
    if header is None and not said:
        return False
    repeated = _repeated_rows(header, table) if header else 0
    if not said and not set(_column_header_rows(table)) <= set(range(repeated)):
        return False
    cells = _cells(table)
    repeat = [c for c in cells if c.get("row", 0) < repeated]
    kept = [c for c in cells if c.get("row", 0) >= repeated]
    apart = (
        bool(kept)
        and all(isinstance(c.get("bbox"), dict) for c in cells if _text(c.get("text")))
        and not any(c.get("row", 0) + c.get("row_span", 1) > repeated for c in repeat)
    )
    if repeated and not apart and not said:
        return False
    if repeated and not apart:
        # Its first row is then the header, which is no other row's rest.
        table["row_continues"] = False
    if repeated and apart:
        table["cells"] = [{**c, "row": c.get("row", 0) - repeated, "_plan_row": c.get("row", 0)} for c in kept]
        table["num_rows"] = table.get("num_rows", 0) - repeated
        elements.append(
            {
                "type": "artifact",
                "artifact_type": "pagination",
                "text": " ".join(_text(c.get("text")) for c in repeat),
                "page": table.get("page"),
                "bbox": union_bbox(c["bbox"] for c in repeat if c.get("bbox")),
                "reading_order": table.get("reading_order"),
                "_docling_order": table.get("_docling_order"),
                "_repeats_header": True,
            }
        )
    for column in range(root.get("num_cols", 0)):
        names, here = _row_names(root, column), _row_names(table, column)
        if names and all(map(heads_row, names)) and not any(cell.get("header_given") for cell in here):
            _set_header_column(table, column, True)
    table["_continues_table"] = root
    return True


def _plan_external_table_headers(elements: list[dict], glyphs: list[MeasuredGlyph]) -> None:
    """Require a short bold fragment for every column, on the same nearby line."""
    eligible = [
        t
        for t in elements
        if t.get("type") == "table"
        and t.get("bbox")
        and not t.get("_table_readability")
        and not t.get("_layout_table")
        and not is_decided(t)
        and not t.get("continues")
        and not any(c.get(f) for c in t.get("cells", []) for f in HEADER_FLAGS)
    ]
    if not any(
        e.get("type") in {"paragraph", "heading"}
        and e.get("bbox")
        and 0 <= e["bbox"]["b"] - t["bbox"]["t"] <= 16
        for e in elements
        for t in eligible
    ):
        return
    targets = _content_targets(elements)
    drawn: dict[int, list[MeasuredGlyph]] = {}
    for g in glyphs:
        if g.text.strip() and (owner := _owner_of(g.bbox, targets, g.turn)):
            drawn.setdefault(owner.elem_idx, []).append(g)
    for table in eligible:
        starts = _column_starts(table)
        box = table.get("bbox")
        if len(starts) < 2 or not box:
            continue
        candidates = []
        for index, elem in enumerate(elements):
            b, text = elem.get("bbox"), str(elem.get("text") or "").strip()
            gs = drawn.get(index, [])
            if (
                elem.get("type") not in {"paragraph", "heading"}
                or not b
                or not text
                or elem.get("continuation")
                or elem.get("continued_ref")
                or len(text.split()) > 12
                or len(text) > 100
                or not 0 <= b["b"] - box["t"] <= 16
                or not gs
                or any(g.turn for g in gs)
                or sum("bold" in g.font_name.lower() for g in gs) < 0.8 * len(gs)
            ):
                continue
            col = min(range(len(starts)), key=lambda c: abs(b["l"] - starts[c]))
            right = starts[col + 1] if col + 1 < len(starts) else box["r"] + 12
            if abs(b["l"] - starts[col]) <= 16 and b["r"] <= right:
                candidates.append((col, elem))
        if (
            len(candidates) == len(starts)
            and sorted(c for c, _ in candidates) == list(range(len(starts)))
            and max(e["bbox"]["t"] for _, e in candidates)
            - min(e["bbox"]["t"] for _, e in candidates)
            <= 4
        ):
            table["_external_table_headers"] = [e for _, e in sorted(candidates)]


def _table_has_headers(node) -> bool:
    return any(c.get("/S") == "/TH" for row in node.K for c in row.K)


def _placed_cells(node) -> Iterator[tuple[int, int, int, int, pikepdf.Object]]:
    """A tagged table's cells, each with its row, column, height and width."""
    occupied_until: dict[int, int] = {}
    for row_index, row in enumerate(node.K):
        col = 0
        for cell in row.K:
            attrs = cell.get("/A", {})
            width = max(1, int(attrs.get("/ColSpan", 1)))
            while any(occupied_until.get(c, 0) > row_index for c in range(col, col + width)):
                col += 1
            height = max(1, int(attrs.get("/RowSpan", 1)))
            for c in range(col, col + width):
                occupied_until[c] = row_index + height
            yield row_index, col, height, width, cell
            col += width


def associate_columns(node) -> None:
    headers = []
    for _, col, _, width, cell in _placed_cells(node):
        attrs = cell.get("/A", {})
        if cell.get("/S") == "/TH" and attrs.get("/Scope") == "/Column" and cell.get("/ID"):
            headers.append((col, col + width, cell.ID))
        elif cell.get("/S") == "/TD":
            ids = [ident for start, end, ident in headers if start < col + width and end > col]
            if ids:
                if not isinstance(attrs, pikepdf.Dictionary):
                    attrs = pikepdf.Dictionary()
                attrs["/O"] = pikepdf.Name.Table
                existing = list(attrs.get("/Headers") or [])
                attrs["/Headers"] = pikepdf.Array(existing + [i for i in ids if i not in existing])
                cell.A = attrs


def say_how_many_rows(node) -> None:
    """Correct the summary of a table that others were joined to."""
    attrs = node.get("/A", {})
    if attrs.get("/Summary"):
        attrs["/Summary"] = pikepdf.String(
            re.sub(r"^Table with \d+ rows? and", f"Table with {len(node.K)} rows and", str(attrs["/Summary"]))
        )


def join_cut_row(builder: "StructTreeBuilder", node, more, cut: Collection[tuple[int, int]] = ()) -> bool:
    """Put the first row of the table ``more`` in the last row of the table
    ``node``, cell by cell: a page break cut the row in two. Those of its cells
    in ``cut`` begin with the rest of an item or paragraph."""
    last = len(node.K) - 1
    above = {
        c: (row, height, cell)
        for row, col, height, width, cell in _placed_cells(node)
        for c in range(col, col + width)
        if row <= last < row + height
    }
    rest = [placed for placed in _placed_cells(more) if placed[0] == 0]
    if last < 0 or any(col not in above for _, col, _, _, _ in rest):
        return False
    names = {str(cell.ID) for *_, cell in rest if "/ID" in cell}
    for *_, cell in _placed_cells(more):
        if held := (attrs := cell.get("/A", {})).get("/Headers"):
            # The cells of the cut row are no cells of their own any more.
            if left := [name for name in held if str(name) not in names]:
                attrs["/Headers"] = pikepdf.Array(left)
            else:
                del attrs["/Headers"]
    for _, col, height, _, cell in rest:
        row, reaches, whole = above[col]
        if last - row + height > reaches:
            attrs = whole.get("/A") or pikepdf.Dictionary(O=pikepdf.Name.Table)
            attrs["/RowSpan"] = last - row + height
            whole.A = attrs
        if "/Lang" in more and "/Lang" not in cell and str(more.Lang) != str(node.get("/Lang") or ""):
            cell["/Lang"] = more.Lang
        builder.move_cell_content(cell, whole, cell.objgen in cut)
    more.K = pikepdf.Array(list(more.K)[1:])
    return True


def _finish_table_structure(builder: "StructTreeBuilder", pages: dict[int, list[dict]]) -> int:
    """Reparent existing owners; ParentTree entries and MCRs stay intact."""
    nodes = {}
    changed = {}
    for elems in pages.values():
        for table in elems:
            if (
                table.get("type") != "table"
                or table.get("_layout_table")
                or table.get("_table_readability")
            ):
                continue
            cells = builder._fragmented_table_cache.get(id(table), {})
            if cells:
                nodes[id(table)] = next(iter(cells.values())).P.P
    for elems in pages.values():
        for table in elems:
            node = nodes.get(id(table))
            headings = table.get("_external_table_headers", [])
            owners = [builder.source_element_struct(e) for e in headings]
            if (
                node is None
                or not owners
                or any(o is None or o.P != builder.doc_elem for o in owners)
            ):
                continue
            if len({o.objgen for o in owners}) != len(owners):
                continue
            row = builder.pdf.make_indirect(
                pikepdf.Dictionary(
                    Type=pikepdf.Name.StructElem,
                    S=pikepdf.Name.TR,
                    P=node,
                    K=pikepdf.Array([]),
                )
            )
            builder._struct_elems_created += 1
            for col, owner in enumerate(owners):
                builder.doc_elem.K = pikepdf.Array([k for k in builder.doc_elem.K if k != owner])
                owner.S, owner.P = pikepdf.Name.TH, row
                owner.ID = pikepdf.String(f"t{node.objgen[0]}-external-c{col}")
                owner.A = pikepdf.Dictionary(O=pikepdf.Name.Table, Scope=pikepdf.Name.Column)
                row.K.append(owner)
            node.K = pikepdf.Array([row, *list(node.K)])
            changed[node.objgen] = node
            for heading in headings:
                heading["_table_header_recovered"] = True
            builder._headings = [
                h
                for h in builder._headings
                if not any(
                    h["page_index"] == e["page"] and h["text"] == e.get("text") for e in headings
                )
            ]
            associate_columns(node)
    # The rows of a continued table (see _continued_table) join the Table it
    # continues, before model decisions set that Table's headers.
    merged = 0
    for page_index in sorted(pages):
        for table in pages[page_index]:
            if (root := table.get("_continues_table")) is None:
                continue
            a, b = nodes.get(id(root)), nodes.get(id(table))
            if a is None or b is None or a == b:
                continue
            table["_joined_row_offset"] = len(a.K)
            cut = {
                builder.table_cell(table, cell).objgen
                for cell in table.get("cells") or []
                if any(piece.get("goes_on") for piece in cell.get("items") or [])
            }
            if table.get("row_continues") and join_cut_row(builder, a, b, cut):
                table["_joined_row_offset"] -= 1
                cached = builder._fragmented_table_cache[id(table)]
                for place in [place for place in cached if place[0] == 0]:
                    del cached[place]
            for row in b.K:
                # The language of this part, which the Table it joins may not share.
                if "/Lang" in b and "/Lang" not in row and str(b.Lang) != str(a.get("/Lang") or ""):
                    row["/Lang"] = b.Lang
                row.P = a
                a.K.append(row)
            b.K = pikepdf.Array([])
            builder.doc_elem.K = pikepdf.Array([k for k in builder.doc_elem.K if k != b])
            nodes[id(table)] = a
            changed[a.objgen] = a
            table["_joined_table"] = True
            merged += 1
            associate_columns(a)
    for node in changed.values():
        say_how_many_rows(node)
    return merged
