from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

from app.config import Settings
from app.models import Job
from app.pipeline.fidelity import FIDELITY_THRESHOLDS
from app.pipeline.llm_operations import (
    await_llm_operation,
    empty_llm_usage,
    llm_usage_snapshot,
    make_pretag_llm_client,
    pretag_llm_operation_timeout_seconds,
)
from app.pipeline.reading_order import (
    DECIDED_STATUSES,
    READING_ORDER_REVIEW_KEY,
    page_layout_orders,
    text_order_difference,
)
from app.services.intelligence_llm_utils import (
    context_json_part,
    page_preview_parts,
    preferred_cache_breakpoint_index,
    request_llm_json,
)
from app.services.intelligence_normalize import confidence_label, confidence_score
from app.services.llm_client import LlmClient, raise_if_model_access_refused, track_llm_usage
from app.services.structure_intelligence_apply import apply_reading_order_change
from app.services.thread_work import to_thread

READING_ORDER_INTELLIGENCE_PROMPT = """You are a PDF accessibility reading-order assistant.

You will receive:
- one PDF page image
- the page's blocks in their current order, each with a review_id, type, text and box
  (PDF points, origin at the bottom left of the page)
- when present, layout_order: the same blocks in the order a layout method (XY-Cut++)
  reads them. The current order and layout_order disagree on this page, and either can
  be wrong.
- nearby structure fragments
- suspicious text interpretations when available

Your goal is to decide the logical reading order and block roles so assistive technology
reads the page as a sighted reader would.

Respond with strict JSON only using this schema:
{
  "task_type": "reading_order_intelligence",
  "summary": "short summary",
  "confidence": "high" | "medium" | "low",
  "suggested_action": "confirm_current_order" | "reorder_review" | "artifact_headers_footers" | "manual_only",
  "reason": "short explanation",
  "page": 1,
  "ordered_review_ids": ["review-3", "review-4"],
  "element_updates": [
    {
      "review_id": "review-5",
      "new_type": "artifact" | "heading" | "paragraph" | "list_item" | "code" | "formula",
      "new_level": 1,
      "reason": "short explanation"
    }
  ]
}

Reading order:
- Read a column to its end before the next column, a heading before the text it
  introduces, and a block continued from the previous page first.
- Keep a caption next to its figure or table.

Sidebars, callouts, boxed notes, margin notes and pull quotes are asides: content outside
the main flow (Well-Tagged PDF 1.0, 8.2.5.9 Aside). The standard ties an aside to the part
of the document it relates to, not to one position in it. Reading it just before or just
after the passage or section it relates to, or at the next break between sections, are
all acceptable. Never place it inside a sentence or paragraph of the main text.

Block roles:
- A block is a heading only if the page shows it as a heading that introduces the
  content after it. Bold or large words inside running text and labels are paragraphs.
  Sidebar or callout titles that do not fit the document's heading hierarchy are
  paragraphs (Tagged PDF Best Practice Guide: Syntax, 4.2.2.3).
- Give a heading the level from 1-6 that fits the document's hierarchy as the page
  shows it.
- Never change what a block says.

Rules:
- Use only the provided review_id values from page_blocks.
- When reviewer_feedback is present, treat it as a human correction of the previous intelligence output. Follow it when it matches the visible page evidence and accessibility goal.
- If you provide ordered_review_ids, include every page block exactly once.
- Use `artifact_headers_footers` only for repeated running heads, page numbers, or purely decorative side material.
- Use `reorder_review` when the main issue is block order or block role.
- Use `manual_only` when the visual evidence is ambiguous.
- Confidence: when more than one order is acceptable, choose one; a choice between
  acceptable placements is not uncertainty. Answer "medium" or "low" only when every order
  you can see would break the reading, such as a sentence split, columns read out of
  order, or a caption away from its figure.
- Prefer minimal edits. If only one element needs to be hidden or relabeled, keep ordered_review_ids empty and use element_updates.
- If you set `new_type` to `heading`, provide `new_level` from 1-6. Otherwise omit new_level.
- Keep summaries concise and factual.
- Do not include markdown fences or commentary outside the JSON object.
"""


def _normalize_reading_order_intelligence(
    parsed: dict[str, Any], *, page_number: int
) -> dict[str, Any]:
    ordered_review_ids = (
        [
            str(review_id).strip()
            for review_id in parsed.get("ordered_review_ids", [])
            if str(review_id).strip()
        ]
        if isinstance(parsed.get("ordered_review_ids"), list)
        else []
    )

    element_updates: list[dict[str, Any]] = []
    raw_updates = parsed.get("element_updates")
    if isinstance(raw_updates, list):
        for raw_update in raw_updates:
            if not isinstance(raw_update, dict):
                continue
            review_id = str(raw_update.get("review_id") or "").strip()
            new_type = str(raw_update.get("new_type") or "").strip()
            if not review_id or not new_type:
                continue
            normalized = {
                "review_id": review_id,
                "new_type": new_type,
                "reason": str(raw_update.get("reason") or "").strip(),
            }
            if isinstance(raw_update.get("new_level"), int):
                normalized["new_level"] = int(raw_update["new_level"])
            element_updates.append(normalized)

    return {
        "task_type": "reading_order_intelligence",
        "summary": str(parsed.get("summary") or "").strip(),
        "confidence": confidence_label(parsed.get("confidence")),
        "confidence_score": confidence_score(parsed.get("confidence")),
        "suggested_action": str(parsed.get("suggested_action") or "manual_only").strip()
        or "manual_only",
        "reason": str(parsed.get("reason") or "").strip(),
        "page": page_number,
        "ordered_review_ids": ordered_review_ids,
        "element_updates": element_updates,
    }


async def generate_reading_order_intelligence(
    *,
    job: Job,
    page_number: int,
    page_blocks: dict[str, Any],
    page_structure_fragments: list[dict[str, Any]],
    page_text_intelligence_blocks: list[dict[str, Any]],
    llm_client: LlmClient,
    reviewer_feedback: str | None = None,
    previous_intelligence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload = {
        "job_filename": job.original_filename,
        "accessibility_goal": (
            "Decide what page reading order and block roles best preserve meaning for "
            "assistive technology users."
        ),
        "page_number": page_number,
        "page_blocks": page_blocks,
        "page_structure_fragments": page_structure_fragments,
        "page_text_intelligence_blocks": page_text_intelligence_blocks,
        "reviewer_feedback": reviewer_feedback or "",
        "previous_intelligence": previous_intelligence or {},
    }
    content = [
        {
            "type": "text",
            "text": (
                f"{READING_ORDER_INTELLIGENCE_PROMPT}\n\nEvidence order: one PDF page input only."
            ),
        },
        *(await to_thread(page_preview_parts, job, [page_number])),
        context_json_part(payload),
    ]

    parsed = await request_llm_json(
        llm_client=llm_client,
        content=content,
        cache_breakpoint_index=preferred_cache_breakpoint_index(content),
    )
    return _normalize_reading_order_intelligence(parsed, page_number=page_number)


REVIEW_TEXT_CHARS = 300
# Role changes the review applies: heading versus paragraph. One page does not
# show the document's heading hierarchy, so existing headings keep their level.
# It never hides content or changes what a block says.
REVIEW_RETYPES = frozenset({"heading", "paragraph"})


def _review_model_settings(settings: Any) -> Any:
    """The settings with llm_review_model in place of llm_model, or None."""
    model = str(getattr(settings, "llm_review_model", "") or "").strip()
    if not model or model == str(getattr(settings, "llm_model", "")).strip():
        return None
    if hasattr(settings, "model_copy"):
        return settings.model_copy(update={"llm_model": model})
    return SimpleNamespace(**{**vars(settings), "llm_model": model})


def _review_id(elements: list, index: int) -> str:
    return str(elements[index].get("review_id") or f"review-{index}").strip()


def reading_order_review_targets(elements: list) -> list[dict[str, Any]]:
    """Pages where the structure's text order and XY-Cut++'s disagree.

    Neither order is trusted over the other: a disagreement is the doubt a
    person, or the model, must settle from the page image. It counts when it
    moves at least as much text as the fidelity checks treat as a meaningful
    fragment; a stray bullet or page label read elsewhere does not.
    """
    targets = []
    for page, (current, layout) in page_layout_orders(elements).items():
        difference = text_order_difference(elements, current, layout)
        if difference["moved_chars"] >= FIDELITY_THRESHOLDS.structure_fragment_min_len:
            targets.append({"page": page, "current": current, "layout": layout, **difference})
    return targets


def reading_order_page_blocks(elements: list, target: dict[str, Any]) -> dict[str, Any]:
    items = []
    for index in target["current"]:
        element = elements[index]
        item: dict[str, Any] = {
            "review_id": _review_id(elements, index),
            "type": element.get("type"),
            "text": " ".join(str(element.get("text") or "").split())[:REVIEW_TEXT_CHARS],
        }
        if element.get("type") == "heading" and isinstance(element.get("level"), int):
            item["level"] = element["level"]
        bbox = element.get("bbox")
        if isinstance(bbox, dict):
            item["bbox"] = {
                key: round(float(bbox[key]), 1)
                for key in "lbrt"
                if isinstance(bbox.get(key), (int, float))
            }
        items.append(item)
    return {
        "page": target["page"] + 1,
        "review_items": items,
        "layout_order": [_review_id(elements, index) for index in target["layout"]],
    }


def decide_reading_order_page(
    elements: list, target: dict[str, Any], intelligence: dict[str, Any] | None
) -> dict[str, Any]:
    """What one page's answer settles. Only a confident, complete answer
    counts; anything else leaves the structure as it was."""
    ids = [_review_id(elements, index) for index in target["current"]]
    record: dict[str, Any] = {
        "page": target["page"] + 1,
        "text_blocks": target["text_blocks"],
        "total_chars": target["total_chars"],
        "moved_chars": target["moved_chars"],
        "status": "failed",
    }
    if intelligence is None:
        return record
    record.update(
        confidence=intelligence.get("confidence"),
        suggested_action=intelligence.get("suggested_action"),
        reason=intelligence.get("reason") or intelligence.get("summary") or "",
    )
    ordered = list(intelligence.get("ordered_review_ids") or [])
    # Kept whatever the outcome, for a reviewer to start from.
    record["proposed_review_ids"] = ordered
    record["proposed_element_updates"] = list(intelligence.get("element_updates") or [])
    if ordered and sorted(ordered) != sorted(ids):
        return record  # not every block exactly once: not an answer
    if intelligence.get("confidence") != "high" or intelligence.get("suggested_action") == "manual_only":
        record["status"] = "uncertain"
        return record
    order = ordered or ids
    types = {_review_id(elements, index): elements[index].get("type") for index in target["current"]}
    updates = []
    for update in intelligence.get("element_updates") or []:
        review_id = update.get("review_id")
        new_type = update.get("new_type")
        if types.get(review_id) not in REVIEW_RETYPES or new_type not in REVIEW_RETYPES:
            continue
        if new_type == types[review_id]:
            continue  # a heading's level belongs to the document's hierarchy, not one page's
        level = update.get("new_level")
        level = level if isinstance(level, int) and 1 <= level <= 6 else None
        updates.append({"page": target["page"] + 1, "review_id": review_id, "new_type": new_type, "new_level": level})
    record["status"] = "applied" if order != ids or updates else "confirmed"
    record["ordered_review_ids"] = order
    record["element_updates"] = updates
    return record


def apply_reading_order_decisions(
    structure: dict[str, Any],
    targets: list[dict[str, Any]],
    records: list[dict[str, Any]],
    *,
    hold_unsettled: bool = True,
) -> dict[str, Any]:
    """Apply the decided pages through the review applier, mark them so the
    tagger keeps their order, and record every reviewed page."""
    elements = structure["elements"]
    page_orders, updates = [], []
    for target, record in zip(targets, records, strict=True):
        if record["status"] not in DECIDED_STATUSES:
            continue
        for index in target["current"]:
            elements[index]["reading_order_source"] = "model"
        if record["status"] != "applied":
            continue
        # The applier orders every element on the page; artifacts keep their slots.
        decided = iter(record["ordered_review_ids"])
        current = set(target["current"])
        page_orders.append({
            "page": target["page"] + 1,
            "ordered_review_ids": [
                next(decided) if index in current else _review_id(elements, index)
                for index, element in enumerate(elements)
                if isinstance(element, dict) and element.get("page") == target["page"]
            ],
        })
        updates.extend(record["element_updates"])
    if page_orders or updates:
        applied = apply_reading_order_change(
            structure, {"proposed_page_orders": page_orders, "proposed_element_updates": updates}
        )
        if applied is None:
            raise ValueError("reading-order decisions could not be applied")
        structure = applied
    return {**structure, READING_ORDER_REVIEW_KEY: {"pages": records, "hold_unsettled": hold_unsettled}}


async def apply_pretag_reading_order_review(
    *, job: Job, settings: Settings, structure_json: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Ask the model to settle each page where two reading orders disagree."""
    audit: dict[str, Any] = {
        "enabled": False,
        "attempted": False,
        "reason": "",
        "candidate_count": 0,
        "status_counts": {},
        "pages": [],
        "llm_usage": empty_llm_usage(),
    }
    elements = structure_json.get("elements") if isinstance(structure_json, dict) else None
    if not isinstance(elements, list):
        audit["reason"] = "missing_structure"
        return structure_json, audit
    elements = [dict(element) if isinstance(element, dict) else element for element in elements]
    structure = {**structure_json, "elements": elements}
    targets = reading_order_review_targets(elements)
    audit["candidate_count"] = len(targets)
    if not targets:
        audit["reason"] = "no_candidates"
        return structure_json, audit
    audit["enabled"] = bool(settings.auto_apply_reading_order)
    if not audit["enabled"]:
        # The fidelity check still compares these pages with the layout order.
        audit["reason"] = "disabled"
        return structure_json, audit
    audit["attempted"] = True

    timeout = pretag_llm_operation_timeout_seconds(settings)
    slots = asyncio.Semaphore(max(1, settings.llm_max_concurrency))

    async def ask(model_settings: Any, pages: list[dict[str, Any]]) -> tuple[list, dict]:
        llm_client = make_pretag_llm_client(model_settings)

        async def review(target: dict[str, Any]) -> dict[str, Any] | None:
            try:
                async with slots:
                    return await await_llm_operation(
                        settings=settings,
                        label=f"reading_order_review[{target['page'] + 1}]",
                        timeout_seconds=timeout,
                        awaitable=generate_reading_order_intelligence(
                            job=job,
                            page_number=target["page"] + 1,
                            page_blocks=reading_order_page_blocks(elements, target),
                            page_structure_fragments=[],
                            page_text_intelligence_blocks=[],
                            llm_client=llm_client,
                        ),
                    )
            except Exception:
                raise_if_model_access_refused()
                return None

        with track_llm_usage() as usage:
            try:
                async with asyncio.TaskGroup() as group:
                    tasks = [group.create_task(review(target)) for target in pages]
            finally:
                await llm_client.close()
        return [task.result() for task in tasks], llm_usage_snapshot(usage)

    answers, usage = await ask(settings, targets)
    audit["llm_usage"] = usage
    records = [
        decide_reading_order_page(elements, target, answer)
        for target, answer in zip(targets, answers, strict=True)
    ]
    # A second, stronger model looks at the pages the first could not settle.
    review_settings = _review_model_settings(settings)
    unsettled = [i for i, record in enumerate(records) if record["status"] not in DECIDED_STATUSES]
    if review_settings is not None and unsettled:
        second, usage = await ask(review_settings, [targets[i] for i in unsettled])
        audit["review_model_llm_usage"] = usage
        for key, value in usage.items():
            audit["llm_usage"][key] += value
        for i, answer in zip(unsettled, second, strict=True):
            record = decide_reading_order_page(elements, targets[i], answer)
            if record["status"] == "failed":
                records[i]["review_model_status"] = "failed"
                continue
            records[i] = {**record, "first_status": records[i]["status"], "decided_by": "review_model"}
    structure = apply_reading_order_decisions(
        structure, targets, records,
        hold_unsettled=bool(getattr(settings, "reading_order_hold_unsettled", True)),
    )
    audit["pages"] = records
    for record in records:
        audit["status_counts"][record["status"]] = audit["status_counts"].get(record["status"], 0) + 1
    return structure, audit
