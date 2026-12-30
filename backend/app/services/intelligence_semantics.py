from __future__ import annotations

import copy
import json
import logging
from typing import Any

from app.models import Job
from app.services.figure_decisions import normalize_figure_decision
from app.services.intelligence_llm_utils import (
    context_json_part,
    page_preview_parts,
    preferred_cache_breakpoint_index,
    request_llm_json,
)
from app.services.intelligence_normalize import confidence_label, confidence_score
from app.services.llm_client import LlmClient
from app.services.pdf_preview import render_bbox_preview_png_data_url
from app.services.semantic_units import SemanticDecision, SemanticUnit
from app.services.thread_work import to_thread

logger = logging.getLogger(__name__)

SEMANTIC_ADJUDICATION_PROMPT = """You are a PDF accessibility semantic adjudication assistant.

You will receive exactly one semantic unit from a PDF: a figure.

Your goal is to decide the most faithful local accessible interpretation of that region for assistive technology while preserving visible meaning.

Rules:
- Only decide for the provided unit_id and unit_type.
- Preserve visible meaning. Do not invent document content that is not supported by the provided PDF pages, crop preview, and local evidence.
- Use the PDF page evidence, local crop, nearby_context, and metadata together.
- When semantic_unit.metadata.reviewer_feedback is present, treat it as a human correction of previous intelligence output. Use it as high-value context, but only follow it when it still matches the visible evidence and accessibility goal.
- When semantic_unit.metadata.previous_intelligence is present, treat it as the prior intelligence output for this same local unit. Revise it minimally when it still matches the visible evidence, and diverge from it explicitly when the visible evidence or reviewer feedback requires a different interpretation.
- Prefer precision over recall.

Definitions:
- artifact: content that should be hidden from assistive technology because it is purely decorative, redundant, or layout-only and not needed to understand the document.
- form_region: a region that belongs to a larger form/page layout and should not be treated as a standalone figure.
- decorative: visible content that does not add meaning beyond nearby text or structure and should not be announced by assistive technology.
- meaningful: visible content that carries information users need to understand.
- faithful accessible reading: what assistive technology should announce so that a user receives the same meaning as a sighted reader, even if the PDF extraction is imperfect.

Figure rules:
- Use set_alt_text when one concise meaningful description is clearly supported by the image and local context.
- Use mark_decorative only when the image is purely decorative or redundant and should be hidden from assistive technology.
- Use reclassify_region when the current figure candidate is clearly not a standalone figure at all, but rather another content type such as a table, form region, or redundant page region.
- Prefer form_region when the crop is really part of a full form page or widget layout rather than a standalone image.
- Prefer artifact when the crop is just repeated ornament, separator art, or redundant page decoration.
- Use manual_only when the image purpose is unclear or needs a richer human decision.
- Keep alt_text concise and factual. Do not begin with "Image of" or "Picture of".
- When using reclassify_region, set resolved_kind to one of: table, form_region, artifact.
- Do not use a vague catch-all type. If the correct replacement type is not clear enough, use manual_only instead of reclassify_region.
"""


SEMANTIC_DECISION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "task_type": {"type": "string", "enum": ["semantic_unit_adjudication"]},
        "summary": {"type": "string"},
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
        "unit_id": {"type": "string"},
        "unit_type": {
            "type": "string",
            "enum": ["figure"],
        },
        "suggested_action": {
            "type": "string",
            "enum": ["set_alt_text", "mark_decorative", "reclassify_region", "manual_only"],
        },
        "reason": {"type": "string"},
        "alt_text": {"type": "string"},
        "resolved_kind": {"type": "string", "enum": ["table", "form_region", "artifact"]},
        "is_decorative": {"type": "boolean"},
    },
    "required": [
        "task_type",
        "summary",
        "confidence",
        "unit_id",
        "unit_type",
        "suggested_action",
        "reason",
    ],
}


async def _repair_required_payload(
    *,
    llm_client: LlmClient,
    content: list[dict[str, Any]],
    parsed: dict[str, Any],
    schema: dict[str, Any],
) -> dict[str, Any]:
    repair_content = list(content)
    repair_prompt = {
        "type": "text",
        "text": (
            "The previous semantic decision chose an action that requires a non-empty payload field. "
            "Return the same decision again, but populate `alt_text` with a concise non-empty value. "
            "Do not change unit_id, unit_type, or suggested_action unless the action truly cannot be completed. "
            "If the action cannot be completed faithfully, return suggested_action=`manual_only` instead.\n\n"
            "Previous parsed JSON:\n"
            f"{json.dumps(parsed, indent=2, ensure_ascii=True)}"
        ),
    }
    repair_content = [repair_content[0], repair_prompt, *repair_content[1:]]
    return await request_llm_json(
        llm_client=llm_client,
        content=repair_content,
        schema_name="semantic_unit_adjudication",
        response_schema=schema,
    )


async def adjudicate_semantic_unit(
    *,
    job: Job | Any | None,
    unit: SemanticUnit,
    llm_client: LlmClient,
) -> SemanticDecision:
    unit_images: list[dict[str, Any]] = []
    page_images = await to_thread(page_preview_parts, job, [unit.page])
    try:
        if job is not None and unit.bbox:
            from app.services.intelligence_llm_utils import job_pdf_path

            pdf_path = job_pdf_path(job)
            try:
                preview_url = (await to_thread(render_bbox_preview_png_data_url, pdf_path, unit.page, unit.bbox))
            except Exception:
                preview_url = None
            if preview_url:
                unit_images.append({"type": "image_url", "image_url": {"url": preview_url}})
    except Exception:
        logger.debug("Failed to render bbox preview for semantic unit adjudication", exc_info=True)

    extra_image_urls = (
        unit.metadata.get("extra_image_data_urls") if isinstance(unit.metadata, dict) else None
    )
    if isinstance(extra_image_urls, list):
        for url in extra_image_urls:
            if isinstance(url, str) and url.strip():
                unit_images.append({"type": "image_url", "image_url": {"url": url.strip()}})

    payload = {
        "job_filename": getattr(job, "original_filename", "") if job is not None else "",
        "semantic_unit": unit.to_prompt_dict(),
    }
    prompt_text = (
        f"{SEMANTIC_ADJUDICATION_PROMPT}\n"
        "Write descriptions in the language of the document. "
        "Evidence order: PDF page input first, followed by the crop preview for this semantic unit "
        "if available, then any unit-specific image previews."
    )
    content = [
        {"type": "text", "text": prompt_text},
        *page_images,
        *unit_images,
        context_json_part(payload),
    ]
    cache_breakpoint_index = preferred_cache_breakpoint_index(content)
    schema = copy.deepcopy(SEMANTIC_DECISION_SCHEMA)
    schema["properties"]["unit_id"]["enum"] = [unit.unit_id]

    parsed = await request_llm_json(
        llm_client=llm_client,
        content=content,
        schema_name="semantic_unit_adjudication",
        response_schema=schema,
        cache_breakpoint_index=cache_breakpoint_index,
    )
    parsed = normalize_figure_decision(parsed)
    if parsed["suggested_action"] == "set_alt_text" and not parsed["alt_text"]:
        repaired = await _repair_required_payload(
            llm_client=llm_client, content=content, parsed=parsed, schema=schema
        )
        if isinstance(repaired, dict):
            parsed = normalize_figure_decision(repaired)
    return SemanticDecision(
        unit_id=unit.unit_id,
        summary=str(parsed.get("summary") or "").strip(),
        confidence=confidence_label(parsed.get("confidence")),
        confidence_score=confidence_score(parsed.get("confidence")),
        suggested_action=parsed["suggested_action"],
        reason=str(parsed.get("reason") or parsed.get("explanation") or parsed.get("justification") or "").strip(),
        alt_text=str(parsed.get("alt_text") or "").strip() or None,
        resolved_kind=str(parsed.get("resolved_kind") or "").strip() or None,
        is_decorative=bool(parsed.get("is_decorative", False)),
    )
