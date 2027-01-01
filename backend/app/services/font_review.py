"""Ask the model what glyphs with no usable Unicode are, and use a sure answer."""

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.models import Job, ReviewTask
from app.services.document_intelligence import (
    build_document_model,
    collect_structure_fragments,
)
from app.services.font_unicode_override import inspect_context_font_target
from app.services.intelligence_llm_utils import (
    job_pdf_path,
    preferred_cache_breakpoint_index,
    request_llm_json,
)
from app.services.llm_client import LlmClient
from app.services.pdf_preview import (
    render_page_jpeg_data_url,
    render_target_previews_png_data_urls,
)

MAX_REVIEW_PAGES = 2
MAX_STRUCTURE_FRAGMENTS = 10
MAX_FONT_TARGET_PREVIEWS = 3
MAX_AUTO_FONT_MAP_TARGETS = 8
# Recorded font reviews ran to about 1,550 tokens from a model that does not
# think first; the thinking counts too.
FONT_REVIEW_MAX_OUTPUT_TOKENS = 24576
AUTO_FONT_MAP_ACTIONS = {"font_map_candidate", "actualtext_candidate"}
AUTO_FONT_ARTIFACT_ACTIONS = {"artifact_if_decorative"}
AUTO_FONT_RESOLUTION_ACTIONS = AUTO_FONT_MAP_ACTIONS | AUTO_FONT_ARTIFACT_ACTIONS
AUTO_FONT_MAP_CONFIDENCE = {"high"}
VISIBLE_GLYPH_HINT_TO_UNICODE = {
    "right pointing triangle": "►",
    "right pointing triangle bullet": "►",
    "right pointing triangle arrowhead": "►",
    "right pointing triangle arrow": "►",
    "triangle bullet": "►",
    "triangular bullet": "►",
    "bullet": "•",
    "black bullet": "•",
    "round bullet": "•",
    "right arrow": "→",
    "left arrow": "←",
}

FONT_REVIEW_PROMPT = """You are assisting manual PDF accessibility remediation for a PDF/UA workflow.

You will receive:
- one or more full-page images from the PDF
- structured metadata about remaining font/Unicode issues

Your job is NOT to invent a remediation. You must help a human reviewer decide what to do next.

Respond with strict JSON only using this schema:
{
  "task_type": "font_text_fidelity",
  "summary": "short summary",
  "confidence": "high" | "medium" | "low",
  "suggested_action": "manual_only" | "artifact_if_decorative" | "actualtext_candidate" | "font_map_candidate" | "re-run-deterministic-remediation",
  "reason": "short explanation",
  "review_focus": [
    {
      "page": 1,
      "font": "ExampleSymbolFont",
      "operator_index": 17,
      "rule_id": "ISO 14289-1:2014-7.21.7-1",
      "visible_text_hypothesis": "single visible symbol or marker",
      "is_likely_decorative": false,
      "recommended_reviewer_action": "compare visible symbol against spoken/copied text"
    }
  ],
  "actualtext_candidates": [
    {
      "page": 1,
      "operator_index": 17,
      "font": "ExampleSymbolFont",
      "proposed_actualtext": "*",
      "confidence": "medium",
      "reason": "The visible symbol appears to be a single marker glyph."
    }
  ],
  "reviewer_checklist": [
    "bullet one",
    "bullet two"
  ]
}

Rules:
- If the visible meaning is uncertain, set suggested_action to "manual_only".
- Only use "artifact_if_decorative" when the problematic text appears to be purely decorative or a visual ornament.
- Use "font_map_candidate" only when every flagged occurrence appears to be the same localized symbol and a single Unicode character would correctly represent it everywhere that font/code is used.
- Only use "actualtext_candidate" when the visible symbol/text looks semantically important and localized.
- Only include an item in actualtext_candidates when you can tie it to a specific page and operator_index from the provided font_review_targets.
- Leave actualtext_candidates empty if the visible text is uncertain.
- Base any glyph hypothesis on the supplied page images, target crop previews, nearby_text/decoded_text, repeated same-font same-code occurrences, and page_structure_fragments.
- A target's glyph_name is the font's own name for the glyph at that code; glyph_name_source says whether it comes from the PDF's Differences, a named base encoding, or the embedded font program. A descriptive name (for example "epsilonlunatesymbol" or "arrowright") is strong evidence of the character; check it against the glyph images. An opaque identifier (for example "g37", "d102", "glyph00012" or "cid123") says nothing about the character.
- In a zoomed target preview the red circle surrounds the target glyph without covering it; the next image shows that glyph alone. Identify the glyph inside the circle, not its neighbors.
- Do not infer a glyph from the font name alone.
- If the repeated occurrence looks like a list marker or decorative pointer and the surrounding structure already conveys that meaning, prefer "artifact_if_decorative" or "manual_only" over "font_map_candidate".
- Keep summaries concise and factual.
- Do not include markdown fences or commentary outside the JSON object.
"""


def _parse_metadata(task: ReviewTask) -> dict[str, Any]:
    if not task.metadata_json:
        return {}
    try:
        data = json.loads(task.metadata_json)
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def _normalize_text(value: Any) -> str:
    return " ".join(str(value or "").split())


def _single_unicode_text(value: Any) -> str | None:
    text = str(value or "").strip()
    if len(text) != 1 or text.isspace():
        return None
    return text


def _unicode_from_visible_text_hypothesis(value: Any) -> str | None:
    normalized = re.sub(r"[^a-z0-9]+", " ", str(value or "").lower()).strip()
    if not normalized:
        return None
    return VISIBLE_GLYPH_HINT_TO_UNICODE.get(normalized)


def _enrich_font_review_targets(pdf_path: Path, raw_targets: list[Any]) -> list[dict[str, Any]]:
    enriched_targets: list[dict[str, Any]] = []
    for target in raw_targets:
        if not isinstance(target, dict):
            continue
        enriched = dict(target)
        context_path = str(target.get("context_path") or "").strip()
        if context_path:
            try:
                font_target = inspect_context_font_target(
                    pdf_path=pdf_path,
                    context_path=context_path,
                )
            except Exception:
                font_target = None
            if isinstance(font_target, dict):
                enriched.update(font_target)
        enriched_targets.append(enriched)
    return enriched_targets


def _group_font_review_targets(targets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[tuple[str, str, str], dict[str, Any]] = {}
    for target in targets:
        font = _normalize_text(target.get("font") or target.get("font_base_name"))
        font_base = _normalize_text(target.get("font_base_name"))
        font_code_hex = _normalize_text(target.get("font_code_hex"))
        key = (font, font_base, font_code_hex)
        entry = grouped.setdefault(
            key,
            {
                "font": font,
                "font_base_name": font_base,
                "font_code_hex": font_code_hex,
                "occurrences": 0,
                "pages": [],
                "sample_decoded_texts": [],
            },
        )
        entry["occurrences"] += 1
        page = target.get("page")
        if isinstance(page, int) and page > 0 and page not in entry["pages"]:
            entry["pages"].append(page)
        decoded = _normalize_text(target.get("decoded_text"))
        if decoded and decoded not in entry["sample_decoded_texts"]:
            entry["sample_decoded_texts"].append(decoded)

    groups = list(grouped.values())
    groups.sort(
        key=lambda item: (
            -int(item.get("occurrences", 0) or 0),
            str(item.get("font") or "").lower(),
            str(item.get("font_code_hex") or ""),
        ),
    )
    return groups


def _page_structure_fragments(job: Job, page_numbers: list[int]) -> list[dict[str, Any]]:
    fragments = collect_structure_fragments(
        build_document_model(job=job), max_fragments=MAX_STRUCTURE_FRAGMENTS
    )
    return [fragment for fragment in fragments if fragment.get("page") in page_numbers]


def _font_review_content(job: Job, task: ReviewTask) -> list[dict[str, Any]]:
    metadata = _parse_metadata(task)
    pages = metadata.get("pages_to_check")
    page_numbers = [
        int(page)
        for page in (pages if isinstance(pages, list) else [])
        if isinstance(page, int) and page > 0
    ][:MAX_REVIEW_PAGES]
    if not page_numbers:
        page_numbers = [1]

    pdf_path = job_pdf_path(job)
    raw_targets = metadata.get("font_review_targets")
    enriched_targets = _enrich_font_review_targets(
        pdf_path,
        raw_targets if isinstance(raw_targets, list) else [],
    )
    images = []
    for page_number in page_numbers:
        images.append(
            {
                "type": "image_url",
                "image_url": {"url": render_page_jpeg_data_url(pdf_path, page_number)},
            }
        )

    target_previews = []
    if enriched_targets:
        for target in enriched_targets[:MAX_FONT_TARGET_PREVIEWS]:
            if not isinstance(target, dict):
                continue
            context_path = str(target.get("context_path") or "").strip()
            page = target.get("page")
            operator_index = target.get("operator_index")
            if not context_path:
                continue
            try:
                previews = render_target_previews_png_data_urls(pdf_path, context_path)
            except Exception:
                continue
            target_previews.append(
                {
                    "page": page,
                    "operator_index": operator_index,
                    "font": target.get("font"),
                    "images": [description for description, _ in previews],
                }
            )
            images.extend(
                {"type": "image_url", "image_url": {"url": url}} for _, url in previews
            )

    payload = {
        "job_filename": job.original_filename,
        "review_task": {
            "task_type": task.task_type,
            "title": task.title,
            "detail": task.detail,
            "severity": task.severity,
            "source": task.source,
        },
        "font_rule_ids": metadata.get("font_rule_ids", []),
        "pages_to_check": page_numbers,
        "fonts_to_check": metadata.get("fonts_to_check", []),
        "font_review_targets": enriched_targets,
        "font_review_groups": _group_font_review_targets(enriched_targets),
        "target_previews": target_previews,
        "page_structure_fragments": _page_structure_fragments(job, page_numbers),
        "unicode_gate": metadata.get("unicode_gate", {}),
        "font_diagnostics_summary": metadata.get("font_diagnostics_summary", {}),
        "top_font_profiles": metadata.get("top_font_profiles", []),
    }
    prompt_text = (
        f"{FONT_REVIEW_PROMPT}\n\n"
        "Image order: full-page previews first, then each target_previews entry's images, in the order its images field lists them.\n\n"
        "Context JSON:\n"
        f"{json.dumps(payload, indent=2, ensure_ascii=True)}"
    )
    return [{"type": "text", "text": prompt_text}, *images]


async def generate_font_review(
    *, job: Job, task: ReviewTask, llm_client: LlmClient
) -> dict[str, Any]:
    content = _font_review_content(job, task)
    review = await request_llm_json(
        llm_client=llm_client,
        content=content,
        cache_breakpoint_index=preferred_cache_breakpoint_index(content),
        conversation_prefix=[],
        max_tokens=FONT_REVIEW_MAX_OUTPUT_TOKENS,
    )
    review.setdefault("task_type", task.task_type)
    review["generated_at"] = datetime.now(UTC).isoformat()
    review["model"] = llm_client.model
    return review


def select_auto_font_resolution(
    *,
    job: Job,
    task: ReviewTask,
    intelligence: dict[str, Any],
) -> dict[str, Any] | None:
    if task.task_type != "font_text_fidelity":
        return None

    action = str(intelligence.get("suggested_action") or "").strip()
    confidence = str(intelligence.get("confidence") or "").strip().lower()
    if action not in AUTO_FONT_RESOLUTION_ACTIONS or confidence not in AUTO_FONT_MAP_CONFIDENCE:
        return None

    metadata = _parse_metadata(task)
    font_rule_ids = metadata.get("font_rule_ids")
    if isinstance(font_rule_ids, list):
        normalized_rules = {
            str(rule_id).strip() for rule_id in font_rule_ids if str(rule_id).strip()
        }
        if not normalized_rules or normalized_rules != {"ISO 14289-1:2014-7.21.7-1"}:
            return None

    raw_targets = metadata.get("font_review_targets")
    if (
        not isinstance(raw_targets, list)
        or not raw_targets
        or len(raw_targets) > MAX_AUTO_FONT_MAP_TARGETS
    ):
        return None

    raw_candidates = intelligence.get("actualtext_candidates")
    candidates = raw_candidates if isinstance(raw_candidates, list) else []

    pdf_path = job_pdf_path(job)
    enriched_targets = _enrich_font_review_targets(pdf_path, raw_targets)
    if len(enriched_targets) != len(raw_targets):
        return None

    target_by_pair: dict[tuple[int, int], dict[str, Any]] = {}
    font_names: set[str] = set()
    font_base_names: set[str] = set()
    font_codes: set[str] = set()
    for target in enriched_targets:
        page = target.get("page")
        operator_index = target.get("operator_index")
        if not isinstance(page, int) or not isinstance(operator_index, int):
            return None
        target_code = _normalize_text(target.get("font_code_hex"))
        if not target_code:
            return None
        target_by_pair[(page, operator_index)] = target
        font_codes.add(target_code)
        target_font = _normalize_text(target.get("font"))
        if target_font:
            font_names.add(target_font)
        target_font_base = _normalize_text(target.get("font_base_name"))
        if target_font_base:
            font_base_names.add(target_font_base)

    if len(font_codes) != 1 or len(font_names) > 1 or len(font_base_names) > 1:
        return None

    normalized_candidates: list[dict[str, Any]] = []
    seen_pairs: set[tuple[int, int]] = set()
    suggested_texts: set[str] = set()
    artifact_action = action in AUTO_FONT_ARTIFACT_ACTIONS

    for candidate in candidates:
        if not isinstance(candidate, dict):
            if artifact_action:
                continue
            return None
        page = candidate.get("page")
        operator_index = candidate.get("operator_index")
        if not isinstance(page, int) or not isinstance(operator_index, int):
            if artifact_action:
                continue
            return None
        pair = (page, operator_index)
        if pair in seen_pairs:
            if artifact_action:
                continue
            return None

        target = target_by_pair.get(pair)
        if target is None:
            if artifact_action:
                continue
            return None

        candidate_confidence = str(candidate.get("confidence") or "").strip().lower()
        if candidate_confidence and candidate_confidence not in AUTO_FONT_MAP_CONFIDENCE:
            if artifact_action:
                continue
            return None

        proposed_text = _single_unicode_text(candidate.get("proposed_actualtext"))
        if proposed_text is None:
            if artifact_action:
                continue
            return None

        candidate_font = _normalize_text(candidate.get("font"))
        target_font = _normalize_text(target.get("font"))
        if candidate_font and target_font and candidate_font != target_font:
            if artifact_action:
                continue
            return None

        seen_pairs.add(pair)

        suggested_texts.add(proposed_text)
        if target_font:
            font_names.add(target_font)
        target_font_base = _normalize_text(target.get("font_base_name"))
        if target_font_base:
            font_base_names.add(target_font_base)
        target_code = _normalize_text(target.get("font_code_hex"))
        if not target_code:
            return None
        font_codes.add(target_code)

        normalized_candidates.append(
            {
                "page": page,
                "operator_index": operator_index,
                "context_path": str(target.get("context_path") or "").strip(),
                "font": target_font or candidate_font,
                "font_base_name": target_font_base,
                "font_code_hex": target_code,
                "unicode_text": proposed_text,
            }
        )

    decorative_flags: list[bool] = []
    hypothesis_unicode: set[str] = set()
    review_focus = intelligence.get("review_focus")
    if isinstance(review_focus, list):
        for item in review_focus:
            if not isinstance(item, dict):
                continue
            page = item.get("page")
            operator_index = item.get("operator_index")
            if not isinstance(page, int) or not isinstance(operator_index, int):
                continue
            if (page, operator_index) not in target_by_pair:
                continue
            decorative_value = item.get("is_likely_decorative")
            if isinstance(decorative_value, bool):
                decorative_flags.append(decorative_value)
            hinted_unicode = _unicode_from_visible_text_hypothesis(
                item.get("visible_text_hypothesis")
            )
            if hinted_unicode:
                hypothesis_unicode.add(hinted_unicode)

    if action in AUTO_FONT_ARTIFACT_ACTIONS:
        if not decorative_flags or not all(decorative_flags):
            return None
        artifact_targets = [
            {
                "page_number": int(target["page"]),
                "operator_index": int(target["operator_index"]),
                "context_path": str(target.get("context_path") or ""),
            }
            for target in sorted(
                target_by_pair.values(),
                key=lambda item: (int(item["page"]), int(item["operator_index"])),
            )
        ]
        if any(not target["context_path"] for target in artifact_targets):
            return None
        unicode_text = ""
        if seen_pairs == set(target_by_pair) and len(suggested_texts) == 1:
            unicode_text = str(next(iter(suggested_texts)))
        elif len(hypothesis_unicode) == 1:
            unicode_text = str(next(iter(hypothesis_unicode)))
        sample_target = target_by_pair[sorted(target_by_pair.keys())[0]]
        return {
            "resolution_type": "artifact",
            "font": str(sample_target.get("font") or ""),
            "font_base_name": str(sample_target.get("font_base_name") or ""),
            "font_code_hex": str(sample_target.get("font_code_hex") or ""),
            "unicode_text": unicode_text,
            "target_count": len(artifact_targets),
            "targets": artifact_targets,
        }

    if len(candidates) != len(raw_targets):
        return None
    if seen_pairs != set(target_by_pair):
        return None
    if len(suggested_texts) != 1:
        return None

    selected = normalized_candidates[0]
    if any(decorative_flags):
        return None

    return {
        "resolution_type": "font_map",
        "page_number": int(selected["page"]),
        "operator_index": int(selected["operator_index"]),
        "unicode_text": str(selected["unicode_text"]),
        "font": str(selected.get("font") or ""),
        "font_base_name": str(selected.get("font_base_name") or ""),
        "font_code_hex": str(selected.get("font_code_hex") or ""),
        "target_count": len(normalized_candidates),
    }
