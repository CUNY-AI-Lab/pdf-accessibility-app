"""Bookmarks: keep the author's outline, less its broken and junk entries.

The Tagged PDF Best Practice Guide (7.2) recommends that outlines follow the
document's headings and that the default view of a document with an outline
shows it; WTPDF 1.0 8.12.2 asks longer documents for an outline whose entries
each lead somewhere. A PDF has one outline, so the output never shows the
author's next to a generated one.

The author's outline is kept. An entry whose destination does not resolve to
a page of this document or a web address is dropped, as is an entry with no
readable title; its children move up into its place. Whether a working entry
is a real label ("Cover") or something a tool left behind ("Structure
Bookmarks", a temporary file name) is a judgment, which the model makes
before tagging (services/bookmark_intelligence.py); the entries it is
confident are junk are dropped too. When no entry is left, or the outline
cannot be read, the outline is built from the tagged headings, at their final
levels and in reading order. Kept entries lose /SE, which points into the
replaced structure tree.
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


# Deeper than any real outline; pikepdf's default (15) would drop deeper entries.
OUTLINE_MAX_DEPTH = 64


def _read_outline(pdf: pikepdf.Pdf) -> tuple[Any, list[pikepdf.OutlineItem] | None]:
    """The outline and its top-level items; None for items when it cannot be read."""
    try:
        outline = pdf.open_outline(max_depth=OUTLINE_MAX_DEPTH)
        return outline, outline.root
    except Exception as e:
        logger.warning(f"Could not read the source outline: {e}")
        return None, None


def _walk_outline(
    pdf: pikepdf.Pdf, root: list[pikepdf.OutlineItem], page_text: Callable[[int], str] | None = None,
) -> list[tuple[pikepdf.OutlineItem, dict[str, Any]]]:
    """Each outline item with its entry, in reading order (each item before its children)."""
    pages = {page.obj.objgen: index for index, page in enumerate(pdf.pages)}
    page_count = len(pdf.pages)
    named = _named_destinations(pdf)
    page_keys: dict[int, str] = {}

    def nearby_text(page_index: int) -> str:
        indexes = range(
            max(0, page_index - TITLE_PAGE_TOLERANCE), min(page_count, page_index + TITLE_PAGE_TOLERANCE + 1)
        )
        for index in indexes:
            if index not in page_keys and page_text is not None:
                page_keys[index] = _text_key(page_text(index))
        return "".join(page_keys.get(index, "") for index in indexes)

    found: list[tuple[pikepdf.OutlineItem, dict[str, Any]]] = []

    def walk(items: list[pikepdf.OutlineItem], level: int) -> None:
        for item in items:
            obj = item.obj
            title = " ".join(author_text(obj.get("/Title")).split()) if obj is not None else ""
            target = _outline_target(obj, pages, named, page_count) if obj is not None else None
            page_index = target if isinstance(target, int) else None
            found.append((item, {
                "index": len(found), "level": level, "title": title, "page_index": page_index,
                "uri": target == "uri",
                "on_page": (
                    _text_key(title) in nearby_text(page_index)
                    if page_text is not None and page_index is not None and _text_key(title) else None
                ),
            }))
            walk(item.children, level + 1)

    walk(root, 1)
    return found


def _entry_works(entry: dict[str, Any]) -> bool:
    """A readable title that leads to a page of this document or a web address."""
    return bool(_text_key(entry["title"])) and (entry["page_index"] is not None or entry["uri"])


def outline_entries(pdf: pikepdf.Pdf, page_text: Callable[[int], str] | None = None) -> list[dict[str, Any]]:
    """The author's outline entries in reading order: index, level, title,
    target page index (None for a web address or a broken destination), and,
    given ``page_text``, whether the title is printed on or next to that page."""
    _, root = _read_outline(pdf)
    return [entry for _, entry in _walk_outline(pdf, root or [], page_text)]


def _keep_author_outline(pdf: pikepdf.Pdf, drop: list[dict[str, Any]]) -> int | None:
    """Prune the author's outline in place; the number of entries kept, or None
    when the outline cannot be read. ``drop`` names entries by index and title."""
    outline, root = _read_outline(pdf)
    if root is None:
        return None
    pairs = _walk_outline(pdf, root)
    junk = {
        (int(entry["index"]), _text_key(entry.get("title")))
        for entry in drop if isinstance(entry, dict) and isinstance(entry.get("index"), int)
    }
    removed = {
        id(item) for item, entry in pairs
        if not _entry_works(entry) or (entry["index"], _text_key(entry["title"])) in junk
    }

    def prune(items: list[pikepdf.OutlineItem]) -> list[pikepdf.OutlineItem]:
        kept: list[pikepdf.OutlineItem] = []
        for item in items:
            children = prune(item.children)
            if id(item) in removed:
                kept.extend(children)
                continue
            item.children[:] = children
            item.structure_element = None
            kept.append(item)
        return kept

    kept = prune(root)
    if removed:
        logger.info(f"Dropping {len(removed)} of {len(pairs)} source outline entries")
    if not kept:
        return 0
    try:
        with outline:
            outline.root[:] = kept
    except Exception as e:
        logger.warning(f"Could not rewrite the source outline: {e}")
        return None
    return len(pairs) - len(removed)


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
    pdf: pikepdf.Pdf, headings: list[dict], drop: list[dict[str, Any]] | None = None,
) -> tuple[int, str]:
    """Keep the author's outline, less broken entries and the junk in ``drop``,
    or build one from the headings.

    Returns the number of bookmarks in the output and where they came from:
    "author", "headings", or "" when the output has no outline.
    """
    count = _keep_author_outline(pdf, drop or []) if "/Outlines" in pdf.Root else 0
    source = "author" if count else ""
    if not count:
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
