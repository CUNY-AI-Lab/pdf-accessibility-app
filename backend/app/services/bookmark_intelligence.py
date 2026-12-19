"""The model's review of the outline a PDF came with.

Whether an outline entry that opens a page is a real label ("Cover",
"Contents") or something a tool left behind (a container entry, a temporary
file name) is a judgment a person would make, so the model makes it from the
entries' titles, their target pages and images of those pages. The entries it
is confident are junk are recorded in the structure as
``author_outline_review``, and the tagger drops them (tagger_bookmarks.py).
The model never renames, reorders or adds an entry.

The heading-candidate helpers below serve the early-pages assist.
"""

from __future__ import annotations

import asyncio
import re
from types import SimpleNamespace
from typing import Any

import pikepdf

from app.config import get_settings
from app.pipeline.pdfium_text import PdfiumText
from app.pipeline.tagger_bookmarks import _entry_works, outline_entries
from app.services.intelligence_llm_utils import (
    context_json_part,
    page_preview_parts,
    preferred_cache_breakpoint_index,
    request_llm_json,
)
from app.services.llm_client import LlmClient
from app.services.thread_work import to_thread

MAX_BOOKMARK_TOC_ITEMS = 80
# A review of 100 entries took a median 4.7k output tokens (reasoning
# included) on the evaluation set; a reply that loops (copying out a page's
# dot leaders, say) stops here instead of at 32k.
BOOKMARK_MAX_OUTPUT_TOKENS = 16384
BOOKMARK_HEADING_TYPES = {"heading"}
BOOKMARK_LANDMARK_TYPES = {"paragraph", "list_item", "note"}
FRONT_MATTER_AUTO_CONFIDENCE = {"high", "medium"}
TOC_TRAILING_PAGE_RE = re.compile(
    r"(?:\.{2,}\s*|(?:\.\s*){2,}|\s{2,}|\t+)(?:\d+|[ivxlcdm]+)\s*$|(?:\s+)(?:\d+)\s*$",
    re.IGNORECASE,
)
APPENDIX_BOOKMARK_KEY_RE = re.compile(r"^(appendix\s+[a-z0-9]+(?:\.\d+)*)\b", re.IGNORECASE)
NUMERIC_BOOKMARK_KEY_RE = re.compile(r"^(\d+(?:\.\d+)*)\b")


def _normalize_text(value: Any) -> str:
    return " ".join(str(value or "").split()).strip()


def _int_or_default(value: Any, default: int) -> int:
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _clean_bookmark_label(value: Any) -> str:
    label = _normalize_text(value)
    if not label:
        return ""
    label = TOC_TRAILING_PAGE_RE.sub("", label).rstrip(" .\t")
    return label.strip()


def _normalize_title_like_text(value: Any) -> str:
    text = _normalize_text(value).lower()
    text = "".join(ch for ch in text if ch.isalnum() or ch.isspace())
    return " ".join(text.split()).strip()


def _bookmark_section_key(value: Any) -> str:
    label = _clean_bookmark_label(value)
    if not label:
        return ""

    appendix_match = APPENDIX_BOOKMARK_KEY_RE.match(label)
    if appendix_match:
        return re.sub(r"\s+", " ", appendix_match.group(1).lower()).strip()

    numeric_match = NUMERIC_BOOKMARK_KEY_RE.match(label)
    if numeric_match:
        return numeric_match.group(1)

    return ""


def _parent_section_key(value: Any) -> str:
    section_key = _bookmark_section_key(value)
    if not section_key:
        return ""
    if section_key.startswith("appendix "):
        prefix, _, suffix = section_key.partition(" ")
        if "." in suffix:
            return f"{prefix} {suffix.rsplit('.', 1)[0]}".strip()
        return section_key
    if "." in section_key:
        return section_key.rsplit(".", 1)[0]
    return section_key


def _sample_preview_pages(pages: list[int], *, limit: int = 4) -> list[int]:
    unique_pages = sorted({page for page in pages if isinstance(page, int) and page > 0})
    if len(unique_pages) <= limit:
        return unique_pages
    sampled: list[int] = []
    for slot in range(limit):
        index = round(slot * (len(unique_pages) - 1) / max(limit - 1, 1))
        page = unique_pages[index]
        if page not in sampled:
            sampled.append(page)
    return sampled


def _bookmark_job_for_preview(pdf_path, original_filename: str) -> Any:
    return SimpleNamespace(
        original_filename=original_filename,
        input_path=str(pdf_path),
        output_path=str(pdf_path),
    )


async def _request_bookmark_json(
    *,
    pdf_path,
    original_filename: str,
    llm_client: LlmClient,
    prompt: str,
    context_payload: dict[str, Any],
    response_schema: dict[str, Any],
    preview_pages: list[int] | None = None,
) -> dict[str, Any]:
    job = _bookmark_job_for_preview(pdf_path, original_filename)
    content = [
        {"type": "text", "text": prompt},
        *(await to_thread(page_preview_parts, job, preview_pages or [1])),
        context_json_part(context_payload),
    ]
    return await request_llm_json(
        llm_client=llm_client,
        content=content,
        schema_name=response_schema["properties"]["task_type"]["enum"][0],
        response_schema=response_schema,
        cache_breakpoint_index=preferred_cache_breakpoint_index(content),
        max_tokens=BOOKMARK_MAX_OUTPUT_TOKENS,
    )


def _neighbor_body_text(
    elements: list[dict[str, Any]],
    *,
    start_index: int,
    direction: int,
) -> str:
    cursor = start_index + direction
    while 0 <= cursor < len(elements):
        element = elements[cursor]
        if not isinstance(element, dict):
            cursor += direction
            continue
        element_type = str(element.get("type") or "").strip()
        if element_type in BOOKMARK_HEADING_TYPES:
            return ""
        text = _clean_bookmark_label(element.get("text"))
        if element_type in BOOKMARK_LANDMARK_TYPES and text:
            return text[:240]
        cursor += direction
    return ""


def _select_heading_target(
    label: str,
    heading_entries: list[dict[str, Any]],
) -> dict[str, Any] | None:
    normalized_label = _normalize_title_like_text(label)
    if not normalized_label:
        return None
    for entry in heading_entries:
        if _normalize_title_like_text(entry.get("text")) == normalized_label:
            return entry

    section_key = _bookmark_section_key(label)
    if section_key:
        for entry in heading_entries:
            if str(entry.get("section_key") or "").strip() == section_key:
                return entry
    return None


def _front_matter_page_candidates(candidate_payload: dict[str, Any], elements: list[dict[str, Any]]) -> list[dict[str, Any]]:
    toc_pages = sorted({
        int(entry.get("page"))
        for entry in candidate_payload.get("toc_entries") or []
        if isinstance(entry, dict) and isinstance(entry.get("page"), int)
    })
    if not toc_pages:
        return []

    first_toc_page = min(toc_pages)
    if first_toc_page <= 1:
        return []

    candidate_pages = list(range(1, first_toc_page))
    page_candidates: list[dict[str, Any]] = []
    for page_number in candidate_pages[:3]:
        page_index = page_number - 1
        snippets: list[dict[str, Any]] = []
        for element in elements:
            if not isinstance(element, dict):
                continue
            if _int_or_default(element.get("page"), -1) != page_index:
                continue
            elem_type = str(element.get("type") or "").strip()
            if elem_type not in {"heading", "paragraph", "note", "list_item"}:
                continue
            text = _clean_bookmark_label(element.get("text"))
            if not text:
                continue
            snippets.append({
                "type": elem_type,
                "level": element.get("level"),
                "text": text[:240],
            })
            if len(snippets) >= 8:
                break
        if snippets:
            page_candidates.append({
                "page_index": page_index,
                "page_number": page_number,
                "snippets": snippets,
            })
    return page_candidates


def collect_bookmark_heading_candidates(structure_json: dict[str, Any]) -> dict[str, Any]:
    elements = structure_json.get("elements")
    if not isinstance(elements, list):
        return {
            "toc_entries": [],
            "heading_candidates": [],
            "landmark_candidates": [],
            "pages": [],
        }

    toc_entries: list[dict[str, Any]] = []
    toc_pages: set[int] = set()
    for index, element in enumerate(elements):
        if not isinstance(element, dict):
            continue
        element_type = str(element.get("type") or "").strip()
        if element_type not in {"toc_caption", "toc_item", "toc_item_table"}:
            continue
        text = _clean_bookmark_label(element.get("text"))
        if not text:
            continue
        page = element.get("page")
        if isinstance(page, int):
            toc_pages.add(page + 1)
        toc_entries.append({
            "index": index,
            "type": element_type,
            "page": (page + 1) if isinstance(page, int) else None,
            "text": text[:240],
        })
        if len(toc_entries) >= MAX_BOOKMARK_TOC_ITEMS:
            break

    if not toc_entries:
        return {
            "toc_entries": [],
            "heading_candidates": [],
            "landmark_candidates": [],
            "pages": [],
        }

    last_toc_page = max(toc_pages) if toc_pages else 0
    all_headings: list[dict[str, Any]] = []
    visible_blocks: list[dict[str, Any]] = []
    for index, element in enumerate(elements):
        if not isinstance(element, dict):
            continue
        element_type = str(element.get("type") or "").strip()
        page = element.get("page")
        if not isinstance(page, int):
            continue
        text = _clean_bookmark_label(element.get("text"))
        if not text:
            continue
        page_number = page + 1
        if page_number <= last_toc_page:
            if element_type in BOOKMARK_HEADING_TYPES:
                all_headings.append({
                    "index": index,
                    "page": page_number,
                    "level": element.get("level"),
                    "raw_text": _normalize_text(element.get("text")),
                    "text": text[:240],
                    "section_key": _bookmark_section_key(text),
                    "parent_section_key": _parent_section_key(text),
                })
            continue
        if element_type in BOOKMARK_HEADING_TYPES:
            all_headings.append({
                "index": index,
                "page": page_number,
                "level": element.get("level"),
                "raw_text": _normalize_text(element.get("text")),
                "text": text[:240],
                "section_key": _bookmark_section_key(text),
                "parent_section_key": _parent_section_key(text),
            })
        if element_type in BOOKMARK_HEADING_TYPES or element_type in BOOKMARK_LANDMARK_TYPES:
            visible_blocks.append({
                "index": index,
                "page": page_number,
                "type": element_type,
                "level": element.get("level"),
                "raw_text": _normalize_text(element.get("text")),
                "text": text[:240],
                "section_key": _bookmark_section_key(text),
                "parent_section_key": _parent_section_key(text),
            })

    heading_candidates: list[dict[str, Any]] = []
    for heading_pos, heading in enumerate(all_headings):
        page = heading["page"]
        if page <= last_toc_page:
            continue
        heading_index = int(heading["index"])
        heading_candidates.append({
            "index": heading_index,
            "page": page,
            "level": heading.get("level"),
            "text": heading["text"],
            "raw_text": heading.get("raw_text"),
            "section_key": heading.get("section_key"),
            "parent_section_key": heading.get("parent_section_key"),
            "previous_heading_text": all_headings[heading_pos - 1]["text"] if heading_pos > 0 else "",
            "next_heading_text": (
                all_headings[heading_pos + 1]["text"]
                if heading_pos + 1 < len(all_headings)
                else ""
            ),
            "previous_body_text": _neighbor_body_text(elements, start_index=heading_index, direction=-1),
            "following_body_text": _neighbor_body_text(elements, start_index=heading_index, direction=1),
        })
    landmark_candidates: list[dict[str, Any]] = []
    for block_pos, block in enumerate(visible_blocks):
        if block["type"] not in BOOKMARK_LANDMARK_TYPES:
            continue
        landmark_candidates.append({
            "index": block["index"],
            "page": block["page"],
            "type": block["type"],
            "text": block["text"],
            "raw_text": block.get("raw_text"),
            "section_key": block.get("section_key"),
            "parent_section_key": block.get("parent_section_key"),
            "previous_visible_text": visible_blocks[block_pos - 1]["text"] if block_pos > 0 else "",
            "next_visible_text": (
                visible_blocks[block_pos + 1]["text"]
                if block_pos + 1 < len(visible_blocks)
                else ""
            ),
            "previous_body_text": _neighbor_body_text(elements, start_index=int(block["index"]), direction=-1),
            "following_body_text": _neighbor_body_text(elements, start_index=int(block["index"]), direction=1),
        })
    heading_entries = [
        {
            "index": heading["index"],
            "text": heading["text"],
            "page_index": heading["page"] - 1,
            "level": heading.get("level"),
            "section_key": heading.get("section_key"),
        }
        for heading in all_headings
        if isinstance(heading.get("page"), int) and heading["page"] > 0
    ]
    for toc_entry in toc_entries:
        target = _select_heading_target(str(toc_entry.get("text") or ""), heading_entries)
        toc_entry["target_page"] = (int(target["page_index"]) + 1) if target is not None else None
        toc_entry["target_index"] = int(target["index"]) if target is not None else None

    candidate_pages = sorted({entry["page"] for entry in heading_candidates if isinstance(entry.get("page"), int)})
    candidate_pages.extend(
        entry["page"] for entry in landmark_candidates if isinstance(entry.get("page"), int)
    )
    preview_pages = sorted(toc_pages)[:3]
    for page in _sample_preview_pages(candidate_pages):
        if page not in preview_pages:
            preview_pages.append(page)

    return {
        "toc_entries": toc_entries,
        "heading_candidates": heading_candidates,
        "landmark_candidates": landmark_candidates,
        "pages": preview_pages,
    }


AUTHOR_OUTLINE_REVIEW_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "task_type": {"type": "string", "enum": ["author_outline_review"]},
        "junk": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "index": {"type": "integer"},
                    "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
                },
                "required": ["index", "confidence"],
            },
        },
    },
    "required": ["task_type", "junk"],
}

AUTHOR_OUTLINE_REVIEW_PROMPT = """You are reviewing the bookmarks (the outline) that came with a PDF, before the PDF is made accessible.

Each entry in the context JSON has an index, a nesting level, its title, the page it opens (page 1 is the first page; null for a web link), and title_on_page: whether the title's words are printed on that page or a page next to it. Images of some of those pages are attached.

Most bookmarks are worth keeping, including labels whose words are not printed on the page, such as "Cover", "Back cover", "Contents" or the name of a section. List an entry as junk only when a reader moving through the document would be better off without it because it names nothing a reader would look for: something an authoring or conversion tool left behind (a container entry, a generic placeholder, a numbered slide or page placeholder), or the name of a source or temporary file (for example "draft_v3_final.pdf" or "scan_0012").

Give each junk entry a confidence: high when it plainly names nothing in the document, medium or low otherwise. Do not list entries to keep. Do not change titles, order or levels. Judge from the titles and the page images; do not copy out the pages' text."""

# Entries per request; a longer outline is reviewed in parts, since the
# model's reasoning grows with the number of entries.
REVIEW_CHUNK_ENTRIES = 100
REVIEW_TITLE_CHARS = 200


def _reviewable_outline_entries(pdf_path) -> list[dict[str, Any]]:
    """The outline entries that work, with whether each title is on its page."""
    with pikepdf.open(pdf_path) as pdf, PdfiumText(pdf_path) as text:
        entries = outline_entries(pdf, lambda index: " ".join(word for word, _ in text.words(index)))
    return [entry for entry in entries if _entry_works(entry)]


async def review_author_outline_with_intelligence(
    *,
    pdf_path,
    structure_json: dict[str, Any],
    original_filename: str,
    llm_client: LlmClient,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Ask the model which of the source outline's entries are junk; record
    the ones it is confident about for the tagger to drop."""
    entries = await to_thread(_reviewable_outline_entries, pdf_path)
    audit: dict[str, Any] = {
        "attempted": False, "applied": False, "entries_reviewed": len(entries), "dropped": [], "unsure": [],
    }
    if not entries:
        return structure_json, {**audit, "reason": "no_author_outline"}
    preview_limit = max(1, int(get_settings().llm_bookmark_preview_pages))
    by_index = {entry["index"]: entry for entry in entries}
    slots = asyncio.Semaphore(max(1, int(get_settings().llm_max_concurrency)))

    async def review(chunk: list[dict[str, Any]]) -> dict[int, str]:
        pages = [entry["page_index"] + 1 for entry in chunk if entry["page_index"] is not None]
        async with slots:
            result = await _request_bookmark_json(
                pdf_path=pdf_path,
                original_filename=original_filename,
                llm_client=llm_client,
                prompt=AUTHOR_OUTLINE_REVIEW_PROMPT,
                context_payload={"entries": [
                    {
                        "index": entry["index"],
                        "level": entry["level"],
                        "title": entry["title"][:REVIEW_TITLE_CHARS],
                        "page": None if entry["page_index"] is None else entry["page_index"] + 1,
                        "title_on_page": entry["on_page"],
                    }
                    for entry in chunk
                ]},
                response_schema=AUTHOR_OUTLINE_REVIEW_SCHEMA,
                preview_pages=_sample_preview_pages(pages, limit=preview_limit) or [1],
            )
        allowed = {entry["index"] for entry in chunk}
        found: dict[int, str] = {}
        for item in result.get("junk") or []:
            index = item.get("index") if isinstance(item, dict) else None
            if isinstance(index, int) and not isinstance(index, bool) and index in allowed:
                found[index] = str(item.get("confidence") or "low")
        return found

    parts = [entries[start:start + REVIEW_CHUNK_ENTRIES] for start in range(0, len(entries), REVIEW_CHUNK_ENTRIES)]
    results = await asyncio.gather(*(review(chunk) for chunk in parts), return_exceptions=True)
    junk: dict[int, str] = {}
    failed: list[str] = []
    for chunk, result in zip(parts, results, strict=True):
        if isinstance(result, BaseException):
            # A part the model could not answer keeps all its entries.
            failed.append(f"entries {chunk[0]['index']}-{chunk[-1]['index']}: {result}")
        else:
            junk.update(result)
    dropped = [{"index": i, "title": by_index[i]["title"]} for i in sorted(junk) if junk[i] == "high"]
    unsure = [{"index": i, "title": by_index[i]["title"]} for i in sorted(junk) if junk[i] != "high"]
    updated = {**structure_json, "author_outline_review": {"drop": dropped}}
    if len(failed) == len(parts):
        raise RuntimeError(f"The outline review failed: {failed[0]}")
    return updated, {**audit, "attempted": True, "applied": bool(dropped), "reason": "reviewed",
                     "dropped": dropped, "unsure": unsure, "failed_parts": failed}
