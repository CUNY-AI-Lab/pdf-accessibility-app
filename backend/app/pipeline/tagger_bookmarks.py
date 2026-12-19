"""Bookmarks: keep a working author outline, otherwise follow the tagged headings.

The Tagged PDF Best Practice Guide (7.2) recommends that outlines follow the
document's headings and that the default view of a document with an outline
shows it; WTPDF 1.0 8.12.2 asks longer documents for an outline. A PDF has one
outline, so the output never shows the author's next to a generated one.

The author's outline is kept when every entry still works: it opens a page of
this document (or a web address), and its title is text printed on that page
or the page before or after it. One failing entry means the outline as a whole
is not the author's navigation of this document (an outline exported from file
names, one Acrobat built from a structure tree the tagger replaces, labels a
tool made up), so it is replaced by one built from the tagged headings, at
their final levels and in reading order. Kept entries lose /SE, which points
into the replaced structure tree.
"""

import logging
import unicodedata
from collections.abc import Callable
from typing import Any

import pikepdf

from app.pipeline.tagger_geometry import _obj_key
from app.services.pdf_objects import author_text

logger = logging.getLogger(__name__)
# Viewers place a bookmark one page early or late when the heading sits at a
# page break, so its text is looked for on the neighbouring pages too.
TITLE_PAGE_TOLERANCE = 1


def _text_key(text: Any) -> str:
    """Letters and digits only, compatibility-folded and case-folded."""
    return "".join(c for c in unicodedata.normalize("NFKC", str(text or "")).casefold() if c.isalnum())


def _outline_items(pdf: pikepdf.Pdf) -> list[pikepdf.Dictionary]:
    """Every item of the document outline, each once."""
    outlines = pdf.Root.get("/Outlines")
    if not isinstance(outlines, pikepdf.Dictionary):
        return []
    items: list[pikepdf.Dictionary] = []
    seen: set[tuple[int, int]] = set()
    pending = [outlines.get("/First")]
    while pending:
        item = pending.pop()
        while isinstance(item, pikepdf.Dictionary):
            key = _obj_key(item)
            if key is not None:
                if key in seen:
                    break
                seen.add(key)
            items.append(item)
            pending.append(item.get("/First"))
            item = item.get("/Next")
    return items


def _named_destinations(pdf: pikepdf.Pdf) -> dict[str, Any]:
    """Named destinations from the /Dests name tree and the older /Dests dictionary."""
    found: dict[str, Any] = {}
    names = pdf.Root.get("/Names")
    tree = names.get("/Dests") if isinstance(names, pikepdf.Dictionary) else None
    if isinstance(tree, pikepdf.Dictionary):
        try:
            for key, value in pikepdf.NameTree(tree).items():
                found[key] = value
        except Exception:
            logger.warning("Could not read the named destinations", exc_info=True)
    legacy = pdf.Root.get("/Dests")
    if isinstance(legacy, pikepdf.Dictionary):
        for key, value in legacy.items():
            found.setdefault(key.lstrip("/"), value)
    return found


def _outline_target(
    item: pikepdf.Dictionary, pages: dict[tuple[int, int], int], named: dict[str, Any], page_count: int,
) -> int | str | None:
    """The page index an outline item opens, "uri" for a web address, or None."""
    destination = item.get("/Dest")
    if destination is None:
        action = item.get("/A")
        if not isinstance(action, pikepdf.Dictionary):
            return None
        if action.get("/S") == pikepdf.Name("/URI"):
            return "uri"
        if action.get("/S") != pikepdf.Name("/GoTo"):
            return None
        destination = action.get("/D")
    if isinstance(destination, pikepdf.Name):
        destination = named.get(str(destination).lstrip("/"))
    elif isinstance(destination, pikepdf.String):
        destination = named.get(str(destination))
    if isinstance(destination, pikepdf.Dictionary):
        destination = destination.get("/D")
    if not isinstance(destination, pikepdf.Array) or not len(destination):
        return None
    page = destination[0]
    if isinstance(page, pikepdf.Dictionary):
        return pages.get(page.objgen)
    if isinstance(page, int) and 0 <= int(page) < page_count:
        return int(page)
    return None


def _author_outline_problem(pdf: pikepdf.Pdf, page_text: Callable[[int], str]) -> str | None:
    """Why the author's outline cannot be kept, or None when every entry works."""
    items = _outline_items(pdf)
    if not items:
        return "absent"
    pages = {page.obj.objgen: index for index, page in enumerate(pdf.pages)}
    page_count = len(pdf.pages)
    named = _named_destinations(pdf)
    page_keys: dict[int, str] = {}

    def nearby_text(page_index: int) -> str:
        indexes = range(
            max(0, page_index - TITLE_PAGE_TOLERANCE), min(page_count, page_index + TITLE_PAGE_TOLERANCE + 1)
        )
        for index in indexes:
            if index not in page_keys:
                page_keys[index] = _text_key(page_text(index))
        return "".join(page_keys[index] for index in indexes)

    for item in items:
        title = _text_key(author_text(item.get("/Title")))
        if not title:
            return "untitled_entry"
        target = _outline_target(item, pages, named, page_count)
        if target is None:
            return "entry_without_destination"
        if target != "uri" and title not in nearby_text(target):
            return "title_not_on_page"
    return None


def heading_outline_entries(headings: list[dict], page_count: int) -> list[dict[str, Any]]:
    """One bookmark per tagged heading with readable text, at its level."""
    entries = []
    for heading in headings:
        text = " ".join(str(heading.get("text") or "").split())
        page_index = heading.get("page_index")
        if not _text_key(text) or not isinstance(page_index, int) or not 0 <= page_index < page_count:
            continue
        entries.append({"text": text, "page_index": page_index, "level": int(heading.get("level") or 1)})
    return entries


def _write_outline(pdf: pikepdf.Pdf, entries: list[dict[str, Any]]) -> int:
    if not entries:
        return 0
    root_items: list[pikepdf.OutlineItem] = []
    stack: list[tuple[int, pikepdf.OutlineItem]] = []
    for entry in entries:
        item = pikepdf.OutlineItem(entry["text"], entry["page_index"])
        while stack and stack[-1][0] >= entry["level"]:
            stack.pop()
        (stack[-1][1].children if stack else root_items).append(item)
        stack.append((entry["level"], item))
    try:
        with pdf.open_outline() as outline:
            outline.root.extend(root_items)
    except Exception as e:
        logger.warning(f"Could not add bookmarks: {e}")
        return 0
    return len(entries)


def _add_bookmarks(
    pdf: pikepdf.Pdf, headings: list[dict], page_text: Callable[[int], str],
) -> tuple[int, str]:
    """Keep the author's outline or replace it with the headings' outline.

    ``page_text`` returns the text printed on a page. Returns the number of
    bookmarks in the output and where they came from: "author", "headings",
    or "" when the output has no outline.
    """
    problem = _author_outline_problem(pdf, page_text)
    if problem is None:
        items = _outline_items(pdf)
        for item in items:
            if "/SE" in item:
                del item["/SE"]
        count, source = len(items), "author"
    else:
        if problem != "absent":
            logger.info(f"Replacing the source outline: {problem}")
        if "/Outlines" in pdf.Root:
            del pdf.Root["/Outlines"]
        count = _write_outline(pdf, heading_outline_entries(headings, len(pdf.pages)))
        source = "headings" if count else ""
    if count:
        pdf.Root["/PageMode"] = pikepdf.Name("/UseOutlines")
    elif pdf.Root.get("/PageMode") == pikepdf.Name("/UseOutlines"):
        del pdf.Root["/PageMode"]
    return count, source


def _sanitize_outline_leaf_counts(pdf: pikepdf.Pdf) -> int:
    """Remove explicit /Count 0 from bookmark leaves for stricter viewer compatibility."""
    changed = 0
    for item in _outline_items(pdf):
        if isinstance(item.get("/First"), pikepdf.Dictionary) or "/Count" not in item:
            continue
        try:
            has_zero_count = int(item.get("/Count")) == 0
        except (TypeError, ValueError):
            has_zero_count = False
        if has_zero_count:
            del item["/Count"]
            changed += 1
    return changed
