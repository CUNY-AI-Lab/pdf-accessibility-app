"""The tools a fixer calls, and how each call is carried out on the plan.

Models count pages from 1, as people do and as the problems they pass to each
other are worded. The plan counts them from 0; ``run_tool`` and
``pages_from_one`` turn one into the other, and text is worded from 1."""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

from app.services.model_led_plan import EVERY, MAX_PAGES_ACROSS, VALID_TYPES, RemediationPlan

INTEGER = {"type": "integer"}
PAGE = {"type": "integer", "minimum": 1}
PLACE = {"type": "integer", "minimum": 0}  # a row, a column, or a link or field by its number
TEXT = {"type": "string"}
FLAG = {"type": "boolean"}
LEVEL = {"type": "integer", "minimum": 1, "maximum": 6}
TYPE = {"type": "string", "enum": sorted(VALID_TYPES)}
# A table and silence each have a tool of their own.
DRAWN_TYPE = {"type": "string", "enum": sorted(VALID_TYPES - {"artifact", "table"})}
LINES_TYPE = {"type": "string", "enum": sorted(VALID_TYPES - {"artifact", "table", "figure"})}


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
        "Change what elements are. `type`: `artifact` is silent; `toc_item` is an entry of a table of contents, spoken without "
        "the row of dots before its page number. `silent_because`: makes an element silent, and says to a "
        "reviewer why a listener loses nothing. `level`: how deep a heading, a contents entry or a "
        "list item is (1 in a main list, 2 in a list inside one of its items), or for a paragraph, "
        "figure or formula, the level of the list item it belongs inside. `begins_list`: whether a new "
        "list begins with a list item, or it goes on in the list of the item before it, on this page "
        "or the one before. `alt_text`, `decorative`: "
        "for figures. `text_in_description`: a figure's description already says all the text inside "
        "it, its `text_inside`, which is otherwise spoken after the description. Text to be heard as text "
        "or as a table gets elements of its own, with add_element or write_table. `lang`: a BCP-47 "
        "code, for an element in another language. `continued_from_page_before`: whether an element is "
        "the rest of the paragraph or item that the page before breaks off; `continues_on_next_page`: "
        "whether a later page has the rest of this one. The rest is the first text after its page that is "
        "not said to begin there, with `continued_from_page_before` false. The two parts are then one element, of the "
        "first one's type. A new item or paragraph is never the rest of the one before it. `actual_text`: spoken in "
        "place of all the element's own characters, exactly as written, such as a formula said "
        "aloud; an empty string removes it. It stands for everything in the element, links "
        "included, so to change only some of its words use replace_words.",
        {
            "edits": _list(
                _object(
                    {
                        "id": INTEGER,
                        "type": TYPE,
                        "silent_because": TEXT,
                        "level": LEVEL,
                        "begins_list": FLAG,
                        "alt_text": TEXT,
                        "decorative": FLAG,
                        "text_in_description": FLAG,
                        "continued_from_page_before": FLAG,
                        "continues_on_next_page": FLAG,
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
        "Split one element that holds several things into its parts, in reading order, such as "
        "a heading run together with its paragraph or a list run together as one. Give each part "
        "its `type`, its `level`, and the first few words it `starts_with`, copied from the "
        "element's text.",
        {
            "id": INTEGER,
            "parts": {
                **_list(
                    _object(
                        {"starts_with": TEXT, "type": TYPE, "level": LEVEL}, "starts_with", "type"
                    )
                ),
                "minItems": 2,
            },
        },
        "id",
        "parts",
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
        "Set how many rows and columns of a table are headers, that it is only a "
        "layout grid, or whether it is one table with the last table on the page before "
        "(`continued_from_page_before`) or the first on the next (`continues_on_next_page`): the "
        "header row is then the one it began with, and `header_cols` counts for all its pages. The "
        "two `row_` fields say whether a row was cut in two at that page break. Its rows and columns "
        "stay as they are: two rows run together, or a cell in the wrong place, take write_table. "
        "A layout grid is still heard row by row: words that run on down the page beside others take "
        "write_table, with a table for each, or take_apart_table. "
        "A title printed with the table is an element of its own, of type `caption`.",
        {
            "id": INTEGER,
            "header_rows": {"type": "integer", "minimum": 0, "maximum": 5},
            "header_cols": {"type": "integer", "minimum": 0, "maximum": 5},
            "is_layout_table": FLAG,
            "continued_from_page_before": FLAG,
            "row_continued_from_page_before": FLAG,
            "continues_on_next_page": FLAG,
            "row_continues_on_next_page": FLAG,
        },
        "id",
    ),
    _tool(
        "update_cells",
        "Change single cells of a table. Rows and columns count from 0 in the part of the table on "
        f"this page, and {EVERY} is every row or every column. `lang` marks a "
        "cell in another language than the rest of the table, whose own `lang` is set with "
        "update_elements. `row_span` and `col_span` join the cells from there into one; 1 takes them "
        "apart again. `heading` makes the words of a cell a heading of that level as well, 0 for none. "
        "`html` is everything one cell holds, written out as in write_table, to set which of its "
        "words are lists, headings, paragraphs and tables. Cells written in one call share their "
        "words, so one that is in the wrong cell moves when you write both. "
        "`actual_text` is spoken instead of garbled characters, exactly as written: markup in it "
        "is read out as characters, so a list in a cell is made with `html`. The result says "
        "which cells changed.",
        {
            "id": INTEGER,
            "cells": _list(
                _object(
                    {
                        "row": {"type": "integer", "minimum": EVERY},
                        "col": {"type": "integer", "minimum": EVERY},
                        "header": {"type": "string", "enum": ["none", "column", "row", "both"]},
                        "heading": {"type": "integer", "minimum": 0, "maximum": 6},
                        "html": TEXT,
                        "lang": TEXT,
                        "actual_text": TEXT,
                        "row_span": {"type": "integer", "minimum": 1},
                        "col_span": {"type": "integer", "minimum": 1},
                    },
                    "row",
                    "col",
                )
            ),
        },
        "id",
        "cells",
    ),
    _tool(
        "write_table",
        "Write a table out when its rows or columns are wrong: cells joined, split or in the wrong "
        "place, or rows missing. It can also make one table of elements that aren't one yet, or of the "
        "text inside a figure. `ids` "
        "are all the elements that hold its words, those add_drawn_element made of words that are "
        "only drawn among them; words of theirs outside the table become elements of their own. `html` is the whole table as this page prints "
        "it, or several <table>s if it is really more than one, in the order they are read, also where they are printed side by side, with <table>, <tr>, <th>, <td>, colspan and rowspan; on a <th> that heads its row, put "
        'scope="row". A cell can hold lists (<ul> or <ol>, with <li>, without their bullets), lists inside their items, headings (<h1> to <h6>), a <p> for each paragraph when it has several, and a <table> printed inside it. <table continued> is the rest of a table that began on the page before, and <tr continued> its first row, if the page break cut that row; in its cells, <p continued>, <li continued> or <table continued> is the rest of what each cell broke off, heard as one with it; what begins on this page is not continued. Copy every word into its cell and leave empty cells empty. A form field goes in its cell as [Field 0], with its index. What is spoken is '
        "still the file's own text: your words only show which cell each belongs in. Where text recognition read "
        "the words from a picture, such as a scan, what you write is spoken in their place, also in a cell it read "
        "nothing in, so write each cell as the picture shows it.",
        {"ids": {**_list(INTEGER), "minItems": 1}, "html": TEXT},
        "ids",
        "html",
    ),
    _tool(
        "take_apart_table",
        "Turn a table, or only the `rows` you list, back into ordinary elements in its place: "
        "`one_for_each` row, or cell with words in it. `type` is what they become, a paragraph if you "
        "don't say. Rows above and below stay tables. Rows count from 0.",
        {
            "id": INTEGER,
            "one_for_each": {"type": "string", "enum": ["row", "cell"]},
            "rows": _list(PLACE),
            "type": TYPE,
        },
        "id",
        "one_for_each",
    ),
    _tool(
        "mark_language",
        "Mark words inside an element that are in another language than the rest of it. `words` is "
        "exactly as the page has them. For a table, give the cell's row and column. When a whole "
        "element or cell is in that language, set its `lang` instead. An empty `lang` removes the "
        "mark.",
        {"id": INTEGER, "words": TEXT, "lang": TEXT, "row": PLACE, "col": PLACE},
        "id",
        "words",
        "lang",
    ),
    _tool(
        "replace_words",
        "Speak other words in place of some words of an element as the file has them, such as "
        "garbled characters, a lost letter or a symbol said aloud. The rest of the element, and its "
        "links, stay as they are. If the `words` are there more than once, `occurrence` says which, "
        f"counting from 1, or {EVERY} for all of them. For a table, give the cell's row and column if more than one cell has them. An empty `spoken` makes those words silent; the same words again "
        "as `spoken` undo a replacement.",
        {"id": INTEGER, "words": TEXT, "spoken": TEXT, "row": PLACE, "col": PLACE, "occurrence": {"type": "integer", "minimum": EVERY}},
        "id",
        "words",
        "spoken",
    ),
    _tool(
        "add_element",
        "Give text that the file holds, and that has no element, one of its own: lines that are "
        "never spoken, or a figure's `text_inside` that is not part of the picture. Lines that "
        "belong together go in one call. It is placed by its position on the page unless you give "
        "`after_id` (-1 for first).",
        {"line_ids": _list(TEXT), "type": LINES_TYPE, "level": LEVEL, "after_id": INTEGER},
        "line_ids",
        "type",
    ),
    _tool(
        "add_drawn_element",
        "Give something on the page that the file holds no text for an element: a picture, or words "
        "that are drawn or are part of an image, such as a scan. `box` is around it: [left, top, "
        "right, bottom] from 0 to 1000, measured from the page's top left corner. `spoken` is the "
        "words exactly as printed, or for a `figure` its description. It is placed by its position "
        "on the page unless you give `after_id` (-1 for first).",
        {
            "page": PAGE,
            "box": BOX,
            "type": DRAWN_TYPE,
            "spoken": TEXT,
            "level": LEVEL,
            "after_id": INTEGER,
        },
        "page",
        "box",
        "type",
        "spoken",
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
        "set_link_labels",
        "Say what a link with no words of its own is for, by page and link index. Other links "
        "speak the page's words that they cover.",
        {
            "updates": _list(
                _object({"page": PAGE, "index": PLACE, "label": TEXT}, "page", "index", "label")
            )
        },
        "updates",
    ),
    _tool(
        "update_form_fields",
        "Change form fields, by page and field index. `tooltip`: the name spoken for a field. `id`: the "
        "element it is announced in, right after the words printed to the left of it; for a table, "
        "with the `row` and `col` of the cell. `after_id`: the element it comes after, by itself. "
        "Fields put in one place are announced in the order given here.",
        {
            "updates": _list(
                _object(
                    {
                        "page": PAGE, "index": PLACE, "tooltip": TEXT,
                        "id": INTEGER, "row": PLACE, "col": PLACE, "after_id": INTEGER,
                    },
                    "page",
                    "index",
                )
            )
        },
        "updates",
    ),
    _tool(
        "zoom",
        "See an element, or any part of a page, enlarged: small print, a QR code, a chart, some rows "
        "of a dense table. Give the `page`, and an element's `id` or a `box` around the part: [left, "
        "top, right, bottom] from 0 to 1000, measured from the page's top left corner. The smaller "
        "the part, the larger it is shown.",
        {"page": PAGE, "id": INTEGER, "box": BOX},
        "page",
    ),
    _tool("inspect_pages", "See up to 4 pages again, with their elements as they are now.", {"pages": _list(PAGE)}, "pages"),
    _tool(
        "undo",
        "Take back all that your last changes did, when they did more than you meant or made things worse. "
        "Call it by itself, and again to take back the changes before those.",
    ),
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
    "Say why a reported problem is not one. Someone who has seen neither side decides at once. "
    "For a problem that is real but that you can't fix, use cannot_fix.",
    {"problem_id": TEXT, "reason": TEXT},
    "problem_id",
    "reason",
)

CANNOT_FIX_TOOL = _tool(
    "cannot_fix",
    "Say that a reported problem is real but these tools can't fix it, or not without changing "
    "another page, and why, in words the person checking it can follow. If someone who has seen "
    "neither side agrees that it is real, it goes to a fixer who can change the pages around it as "
    "well, once the others are done, and then to a person, with your reason.",
    {"problem_id": TEXT, "reason": TEXT},
    "problem_id",
    "reason",
)

DOCUMENT_TOOLS = [
    _tool("get_document_map", "The document's headings, figures, tables and repeated text, as they are now."),
    _tool(
        "look_across_pages",
        f"See up to {MAX_PAGES_ACROSS} pages at once, small, each under its number.",
        {"first_page": PAGE, "last_page": PAGE},
        "first_page",
        "last_page",
    ),
    _tool("set_title", "Set the document's title, as a person would write it.", {"title": TEXT}, "title"),
    _tool(
        "set_language",
        "Set the document's main language, as a BCP-47 code.",
        {"language": TEXT},
        "language",
    ),
    _tool(
        "bulk_update_elements",
        "Change every element that matches a filter, such as a header repeated on each page. Say which "
        "elements by their `type`, their words, or both.",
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
            "set": _object(
                {"type": TYPE, "silent_because": TEXT, "level": LEVEL, "decorative": FLAG, "alt_text": TEXT}
            ),
        },
        "filter",
        "set",
    ),
    _tool(
        "inspect_bookmarks",
        "The bookmarks the author made. They are not in the file now: its bookmarks are the headings, or a list of yours.",
    ),
    _tool(
        "set_bookmark_plan",
        "Make the bookmarks something other than the headings. Without a list of your own they are the headings, and "
        "change whenever those do. In your list, an entry with a heading's exact words belongs to that heading: it "
        "says what the heading comes to say, and goes if that is no longer a heading. An empty list makes them the "
        "headings again.",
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


# Tools that change nothing, and so can be used on anyone's page.
LOOKING = frozenset({"inspect_pages", "zoom", "look_across_pages", "read_page"})
_CHANGES_NOTHING = LOOKING | {"get_document_map", "inspect_bookmarks"}


class ToolError(Exception):
    """A call that can't be carried out, with what to tell the model."""


_PAGE_FIELDS = frozenset(
    {
        "page", "pages", "first_page", "last_page", "min_page", "max_page", "start_page",
        "same_on_pages", "sample_pages", "pages_shown",
    }
)


# The arguments that are numbers, or lists of them, whatever a model writes them as.
_NUMBERS = _PAGE_FIELDS - {"same_on_pages"} | {"id", "ids", "element_ids", "after_id"}


def _as_numbers(value: Any, *, is_number: bool = False) -> Any:
    """The same arguments, with every page and id that came as text, "3", a number."""
    if isinstance(value, dict):
        return {key: _as_numbers(held, is_number=key in _NUMBERS) for key, held in value.items()}
    if isinstance(value, list):
        return [_as_numbers(held, is_number=is_number) for held in value]
    return int(value) if is_number and isinstance(value, str) and re.fullmatch(r"\s*-?\d+\s*", value) else value


def _renumbered(value: Any, by: int, *, is_page: bool = False) -> Any:
    if isinstance(value, dict):
        return {key: _renumbered(held, by, is_page=key in _PAGE_FIELDS) for key, held in value.items()}
    if isinstance(value, list | tuple):
        return [_renumbered(held, by, is_page=is_page) for held in value]
    return value + by if is_page and isinstance(value, int) else value


def pages_from_one(value: Any) -> Any:
    """What the plan says, with its pages counted from 1, for a model."""
    return _renumbered(value, 1)


def _lowest_page(args: Any, *, is_page: bool = False) -> int:
    if isinstance(args, dict):
        return min((_lowest_page(held, is_page=key in _PAGE_FIELDS) for key, held in args.items()), default=1)
    if isinstance(args, list):
        return min((_lowest_page(held, is_page=is_page) for held in args), default=1)
    return args if is_page and isinstance(args, int) else 1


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
    working on the rest at the same time. An edit that leaves everything as it
    was says so, or a model takes it for a fix.
    """
    args = _as_numbers(args)
    if _lowest_page(args) < 1:
        raise ToolError(f"Pages count from 1, up to {plan.page_count}.")
    args = _renumbered(args, -1)
    if isinstance(args.get("line_ids"), list):
        args = args | {"line_ids": plan.lines_named(args["line_ids"])}
    before = None if name in _CHANGES_NOTHING else plan.plan_digest(pages)
    as_heard = plan.is_read()
    result, pictures = await _run(plan, name, args, pages)
    if before is not None and result.get("ok") and plan.plan_digest(pages) == before:
        result["changed_nothing"] = "It was like this already."
        if as_heard and (spoken := plan.spoken_there(args)):
            result["changed_nothing"] = "It was like this already, and this is what is heard there."
            result["heard_there"] = spoken
    return pages_from_one(result), pictures


async def _run(
    plan: RemediationPlan, name: str, args: dict[str, Any], pages: Iterable[int] | None
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if pages is not None:
        outside = _pages_touched(plan, args) - set(pages)
        if outside and name not in LOOKING:
            raise ToolError(
                f"Pages {sorted(page + 1 for page in outside)} are not yours to change, though you can look at them."
            )
    if name == "inspect_pages":
        return await plan.handle_inspect_pages(list(args["pages"]))
    if name == "look_across_pages":
        return await plan.handle_look_across_pages(int(args["first_page"]), int(args["last_page"]))
    if name == "zoom":
        # Whoever works on one page means that one.
        own = next(iter(pages)) if pages is not None and len(pages := set(pages)) == 1 else None
        return await plan.handle_zoom(args.get("id"), args.get("page", own), args.get("box"))
    if name == "split_element":
        return await plan.handle_split_element(int(args["id"]), list(args["parts"])), []
    if name == "write_table":
        return await plan.handle_write_table([int(i) for i in args["ids"]], str(args["html"])), []
    if name == "update_cells":
        return await plan.handle_write_cells(int(args["id"]), list(args["cells"])), []
    if name == "mark_language":
        return await plan.handle_mark_language(
            int(args["id"]), str(args["words"]), str(args["lang"]), args.get("row"), args.get("col")
        ), []
    if name == "replace_words":
        return await plan.handle_replace_words(
            int(args["id"]),
            str(args["words"]),
            str(args["spoken"]),
            args.get("row"),
            args.get("col"),
            args.get("occurrence"),
        ), []
    if name == "read_page":
        await plan.read_back()
    return _run_plain(plan, name, args), []


def _add_drawn_element(plan: RemediationPlan, args: dict[str, Any]) -> dict[str, Any]:
    page, box, spoken = int(args["page"]), list(args["box"]), str(args["spoken"])
    kind, after = str(args["type"]), args.get("after_id")
    if kind == "figure":
        return plan.handle_add_picture(page, box, spoken, after)
    return plan.handle_speak_drawn_words(page, box, spoken, kind, args.get("level"), after)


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
                args.get("is_layout_table"),
                args.get("continued_from_page_before"),
                args.get("row_continued_from_page_before"),
                args.get("continues_on_next_page"),
                args.get("row_continues_on_next_page"),
            )
        case "take_apart_table":
            return plan.handle_take_apart_table(
                int(args["id"]), args.get("rows"), args.get("type"), args.get("one_for_each") == "row"
            )
        case "add_element":
            return plan.handle_speak_text(
                list(args["line_ids"]), str(args["type"]), args.get("level"), args.get("after_id")
            )
        case "add_drawn_element":
            return _add_drawn_element(plan, args)
        case "keep_silent":
            return plan.handle_keep_silent(list(args["line_ids"]), str(args["reason"]))
        case "set_link_labels":
            return plan.handle_set_link_labels(list(args["updates"]))
        case "update_form_fields":
            return plan.handle_update_form_fields(list(args["updates"]))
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
