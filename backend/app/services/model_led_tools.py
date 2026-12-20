"""The tools a fixer calls, and how each call is carried out on the plan."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from app.services.model_led_plan import VALID_TYPES, RemediationPlan

INTEGER = {"type": "integer"}
PAGE = {"type": "integer", "minimum": 0}
TEXT = {"type": "string"}
FLAG = {"type": "boolean"}
LEVEL = {"type": "integer", "minimum": 1, "maximum": 6}
TYPE = {"type": "string", "enum": sorted(VALID_TYPES)}
# A table, a picture and silence each need their own tool.
SPOKEN_TYPE = {"type": "string", "enum": sorted(VALID_TYPES - {"artifact", "figure", "table"})}


def _list(items: dict[str, Any]) -> dict[str, Any]:
    return {"type": "array", "items": items}


BOX = {**_list({"type": "number"}), "minItems": 4, "maxItems": 4}


def _object(properties: dict[str, Any], *required: str) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": list(required)}


def _tool(name: str, description: str, properties: dict[str, Any] | None = None, *required: str) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": _object(properties or {}, *required),
        },
    }


PAGE_TOOLS = [
    _tool(
        "reorder_page_elements",
        "Set the order a page is read in. Give every element id on the page, in order.",
        {"page": PAGE, "element_ids": _list(INTEGER)},
        "page",
        "element_ids",
    ),
    _tool(
        "update_elements",
        "Change what elements are. `artifact` is silent. `level` is for headings, and for list items: "
        "1 in a main list, 2 in a list inside one of its items, and so on. A paragraph, figure or "
        "formula that belongs inside the list item before it, such as its second paragraph, takes "
        "the `level` of that item, and the list goes on after it. `alt_text` and "
        "`decorative` are for figures. `lang` is a BCP-47 code for a passage in another language. "
        "`actual_text` is spoken instead of the characters in the file: use it to say a formula "
        "aloud, or to give the words as printed when the file's own characters are garbled; "
        "send an empty string to remove it. It is spoken exactly as written, so markup in it is "
        "read out as characters, and it replaces every word of the element, a link's words too. The text inside a figure, such as a chart's labels, is "
        "spoken after its description, and listed as its `text_inside`. Set `text_in_description` "
        "when the description already says what it says, or it is garbled.",
        {
            "edits": _list(
                _object(
                    {
                        "id": INTEGER,
                        "type": TYPE,
                        "level": LEVEL,
                        "alt_text": TEXT,
                        "decorative": FLAG,
                        "text_in_description": FLAG,
                        "actual_text": TEXT,
                        "lang": TEXT,
                    },
                    "id",
                )
            )
        },
        "edits",
    ),
    _tool(
        "split_element",
        "Split one element that holds several things, such as a heading run together with its "
        "paragraph, or list items run together as one paragraph. Each new part starts at the next "
        "words in `split_before`, in reading order: one for two parts, more for more. The first "
        "part takes `first_type`, and every later part `second_type`.",
        {
            "id": INTEGER,
            "split_before": {**_list(TEXT), "minItems": 1},
            "first_type": TYPE,
            "first_level": LEVEL,
            "second_type": TYPE,
            "second_level": LEVEL,
        },
        "id",
        "split_before",
        "first_type",
        "second_type",
    ),
    _tool(
        "merge_elements",
        "Join elements on one page that are really one thing, such as a heading split over two "
        "lines. Give the ids in reading order.",
        {"ids": {**_list(INTEGER), "minItems": 2}, "type": TYPE, "level": LEVEL},
        "ids",
    ),
    _tool(
        "update_table",
        "Set how many rows and columns of a table are headers, its caption, or that it is only a "
        "layout grid. Its rows and columns stay as they are.",
        {
            "id": INTEGER,
            "header_rows": {"type": "integer", "minimum": 0, "maximum": 5},
            "header_cols": {"type": "integer", "minimum": 0, "maximum": 5},
            "caption": TEXT,
            "is_layout_table": FLAG,
        },
        "id",
    ),
    _tool(
        "update_cells",
        "Change single cells of a table. Rows and columns count from 0 in the part of the table on "
        "this page; leave out `row` for a whole column, or `col` for a whole row. `lang` marks a "
        "cell in another language than the rest of the table, whose own `lang` is set with "
        "update_elements. `row_span` and `col_span` join the cells from there into one; 1 takes them "
        "apart again. "
        "`actual_text` is spoken instead of garbled characters, exactly as written: markup in it "
        "is read out as characters, so a list in a cell is made with write_table. The result says "
        "which cells changed.",
        {
            "id": INTEGER,
            "cells": _list(
                _object(
                    {
                        "row": PAGE,
                        "col": PAGE,
                        "header": {"type": "string", "enum": ["none", "column", "row", "both"]},
                        "lang": TEXT,
                        "actual_text": TEXT,
                        "row_span": {"type": "integer", "minimum": 1},
                        "col_span": {"type": "integer", "minimum": 1},
                    }
                )
            ),
        },
        "id",
        "cells",
    ),
    _tool(
        "write_table",
        "Write a table out when its rows or columns are wrong: cells joined, split or in the wrong "
        "place, or rows missing. It can also make one table of elements that aren't one yet. `ids` "
        "are all the elements that hold its words. `html` is the whole table as this page prints "
        "it, with <table>, <tr>, <th>, <td>, colspan and rowspan; on a <th> that heads its row, put "
        'scope="row". Write a list inside a cell as <ul><li>, without its bullets. Copy every word into its cell and leave empty cells empty. What is spoken is '
        "still the file's own text: your words only show which cell each belongs in.",
        {"ids": {**_list(INTEGER), "minItems": 1}, "html": TEXT},
        "ids",
        "html",
    ),
    _tool(
        "mark_language",
        "Mark words inside an element that are in another language than the rest of it. `words` is "
        "exactly as the page has them. For a table, give the cell's row and column. When a whole "
        "element or cell is in that language, set its `lang` instead. An empty `lang` removes the "
        "mark.",
        {"id": INTEGER, "words": TEXT, "lang": TEXT, "row": PAGE, "col": PAGE},
        "id",
        "words",
        "lang",
    ),
    _tool(
        "speak_text",
        "Give lines that have no element one of their own: text that is never spoken, or a figure's "
        "`text_inside` that is not part of the picture, such as a headline printed over a photo. "
        "Lines that belong together go in one call. It is placed by its position on the page unless you give `after_id` (-1 for first).",
        {"line_ids": _list(TEXT), "type": SPOKEN_TYPE, "level": LEVEL, "after_id": INTEGER},
        "line_ids",
        "type",
    ),
    _tool(
        "keep_silent",
        "Record that visible text should stay silent, and why a listener loses nothing. A "
        "reviewer reads the reason.",
        {"line_ids": _list(TEXT), "reason": TEXT},
        "line_ids",
        "reason",
    ),
    _tool(
        "add_picture",
        "Tag a picture on the page that has no element. `box` is [left, top, right, bottom] from "
        "0 to 1000, measured from the page's top left corner.",
        {"page": PAGE, "box": BOX, "alt_text": TEXT, "after_id": INTEGER},
        "page",
        "box",
        "alt_text",
    ),
    _tool(
        "speak_drawn_words",
        "Speak words you can see that are in no element and no never-spoken list. The file holds no "
        "text for them, because they are drawn as shapes. `box` goes around them, as for "
        "add_picture; `words` is exactly what they say.",
        {
            "page": PAGE,
            "box": BOX,
            "words": TEXT,
            "type": SPOKEN_TYPE,
            "level": LEVEL,
            "after_id": INTEGER,
        },
        "page",
        "box",
        "words",
        "type",
    ),
    _tool(
        "set_link_labels",
        "Say what a link with no words of its own is for, by page and link index. Other links "
        "speak the page's words that they cover.",
        {
            "updates": _list(
                _object({"page": PAGE, "index": PAGE, "label": TEXT}, "page", "index", "label")
            )
        },
        "updates",
    ),
    _tool(
        "set_form_field_labels",
        "Set what is spoken for form fields, by page and field index.",
        {
            "updates": _list(
                _object({"page": PAGE, "index": PAGE, "tooltip": TEXT}, "page", "index", "tooltip")
            )
        },
        "updates",
    ),
    _tool(
        "zoom_element",
        "See one element up close: small print, a QR code, a chart, a dense table.",
        {"id": INTEGER, "padding": {"type": "integer", "minimum": 0, "maximum": 120}},
        "id",
    ),
    _tool("inspect_pages", "See up to 4 pages again, with their elements as they are now.", {"pages": _list(PAGE)}, "pages"),
    _tool(
        "finish",
        "Your work is done. Call it in the same turn as your last changes. The file is then made "
        "and checked for you, and you hear about anything still wrong.",
        {"summary": {**TEXT, "description": "What you changed, and what you could not fix."}},
        "summary",
    ),
]

DISPUTE_TOOL = _tool(
    "dispute_problem",
    "Say why a reported problem is not one. Someone who has seen neither side decides at once.",
    {"problem_id": TEXT, "reason": TEXT},
    "problem_id",
    "reason",
)

DOCUMENT_TOOLS = [
    _tool("get_document_map", "The document's headings, figures, tables and repeated text, as they are now."),
    _tool("set_title", "Set the document's title, as a person would write it.", {"title": TEXT}, "title"),
    _tool(
        "set_language",
        "Set the document's main language, as a BCP-47 code.",
        {"language": TEXT},
        "language",
    ),
    _tool(
        "bulk_update_elements",
        "Change every element that matches a filter, such as a header repeated on each page.",
        {
            "filter": _object(
                {
                    "type": TYPE,
                    "text_exact": TEXT,
                    "text_contains": TEXT,
                    "min_page": PAGE,
                    "max_page": PAGE,
                }
            ),
            "set": _object({"type": TYPE, "level": LEVEL, "decorative": FLAG, "alt_text": TEXT}),
        },
        "filter",
        "set",
    ),
    _tool(
        "inspect_bookmarks",
        "The bookmarks the author made. Without a plan of your own, bookmarks follow the headings.",
    ),
    _tool(
        "set_bookmark_plan",
        "Replace the bookmarks, when following the headings isn't enough.",
        {
            "entries": _list(
                _object({"title": TEXT, "page": PAGE, "level": LEVEL}, "title", "page", "level")
            )
        },
        "entries",
    ),
    _tool(
        "set_page_labels",
        "Make the page numbers a reader is told match the ones printed on the pages.",
        {
            "ranges": _list(
                _object(
                    {
                        "start_page": PAGE,
                        "style": {
                            "type": "string",
                            "enum": [
                                "decimal",
                                "roman_lower",
                                "roman_upper",
                                "alpha_lower",
                                "alpha_upper",
                                "none",
                            ],
                        },
                        "prefix": TEXT,
                        "start_num": {"type": "integer", "minimum": 1},
                    },
                    "start_page",
                    "style",
                )
            )
        },
        "ranges",
    ),
    _tool("read_page", "What a screen reader says on a page.", {"page": PAGE}, "page"),
]


class ToolError(Exception):
    """A call that can't be carried out, with what to tell the model."""


def _pages_touched(plan: RemediationPlan, args: dict[str, Any]) -> set[int]:
    """The pages a call reads or changes, from every id and page it names."""
    by_id = plan._by_id()
    entries = [
        args,
        *(e for key in ("edits", "updates") for e in args.get(key) or [] if isinstance(e, dict)),
    ]
    ids = [e["id"] for e in entries if "id" in e]
    ids += [i for key in ("ids", "element_ids") for i in args.get(key) or []]
    pages = {int(by_id[i].get("page", 0)) for i in ids if i in by_id}
    pages |= {int(e["page"]) for e in entries if isinstance(e.get("page"), int)}
    pages |= {int(p) for p in args.get("pages") or []}
    pages |= {line.page for i in args.get("line_ids") or [] if (line := plan.line(str(i)))}
    return pages


async def run_tool(
    plan: RemediationPlan, name: str, args: dict[str, Any], *, pages: Iterable[int] | None = None
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """One call's result and any pictures it returns.

    ``pages`` limits a fixer to the pages it was given, because others are
    working on the rest at the same time.
    """
    if pages is not None:
        outside = _pages_touched(plan, args) - set(pages)
        if outside:
            raise ToolError(f"Pages {sorted(outside)} are not yours to change.")
    if name == "inspect_pages":
        return await plan.handle_inspect_pages(list(args["pages"]))
    if name == "zoom_element":
        return await plan.handle_zoom_element(int(args["id"]), int(args.get("padding", 24)))
    if name == "split_element":
        return await plan.handle_split_element(
            int(args["id"]),
            [str(words) for words in args["split_before"]],
            str(args["first_type"]),
            str(args["second_type"]),
            args.get("first_level"),
            args.get("second_level"),
        ), []
    if name == "write_table":
        return await plan.handle_write_table([int(i) for i in args["ids"]], str(args["html"])), []
    if name == "mark_language":
        return await plan.handle_mark_language(
            int(args["id"]), str(args["words"]), str(args["lang"]), args.get("row"), args.get("col")
        ), []
    if name == "read_page":
        await plan.read_back()
    return _run_plain(plan, name, args), []


def _run_plain(plan: RemediationPlan, name: str, args: dict[str, Any]) -> dict[str, Any]:
    match name:
        case "reorder_page_elements":
            return plan.handle_reorder_page(int(args["page"]), list(args["element_ids"]))
        case "update_elements":
            return plan.handle_update_elements(list(args["edits"]))
        case "merge_elements":
            return plan.handle_merge_elements(list(args["ids"]), args.get("type"), args.get("level"))
        case "update_table":
            return plan.handle_update_table(
                int(args["id"]),
                args.get("header_rows"),
                args.get("header_cols"),
                args.get("caption"),
                args.get("is_layout_table"),
            )
        case "update_cells":
            return plan.handle_update_cells(int(args["id"]), list(args["cells"]))
        case "speak_text":
            return plan.handle_speak_text(
                list(args["line_ids"]), str(args["type"]), args.get("level"), args.get("after_id")
            )
        case "keep_silent":
            return plan.handle_keep_silent(list(args["line_ids"]), str(args["reason"]))
        case "add_picture":
            return plan.handle_add_picture(
                int(args["page"]), list(args["box"]), str(args["alt_text"]), args.get("after_id")
            )
        case "speak_drawn_words":
            return plan.handle_speak_drawn_words(
                int(args["page"]),
                list(args["box"]),
                str(args["words"]),
                str(args["type"]),
                args.get("level"),
                args.get("after_id"),
            )
        case "set_link_labels":
            return plan.handle_set_link_labels(list(args["updates"]))
        case "set_form_field_labels":
            return plan.handle_set_form_field_labels(list(args["updates"]))
        case "get_document_map":
            return plan.handle_get_document_map()
        case "set_title":
            return plan.handle_set_metadata(str(args["title"]), None)
        case "set_language":
            return plan.handle_set_metadata(None, str(args["language"]))
        case "bulk_update_elements":
            return plan.handle_bulk_update(dict(args["filter"]), dict(args["set"]))
        case "inspect_bookmarks":
            return plan.handle_inspect_bookmarks()
        case "set_bookmark_plan":
            return plan.handle_set_bookmark_plan(list(args["entries"]))
        case "set_page_labels":
            return plan.handle_set_page_labels(list(args["ranges"]))
        case "read_page":
            return plan.handle_preview_page_reading(int(args["page"]))
    raise ToolError(f"There is no tool called {name}.")
