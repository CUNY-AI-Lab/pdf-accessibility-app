from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import re
from collections import defaultdict
from contextlib import asynccontextmanager
from contextvars import ContextVar
from io import BytesIO
from pathlib import Path
from typing import Any

from PIL import Image

from app.config import get_settings
from app.models import Job
from app.pipeline.qr_codes import qr_destinations
from app.pipeline.structure import FigureInfo
from app.services.alt_text_cache import AltTextCache, request_input_hash, usable_description
from app.services.figure_decisions import normalize_figure_decision
from app.services.intelligence_llm_utils import (
    context_json_part,
    page_preview_parts,
    request_llm_json,
)
from app.services.intelligence_normalize import confidence_label, confidence_score
from app.services.intelligence_semantics import adjudicate_semantic_unit
from app.services.llm_client import LlmClient, model_service_failure, raise_if_model_access_refused
from app.services.semantic_units import SemanticUnit
from app.services.thread_work import to_thread

logger = logging.getLogger(__name__)

MAX_FIGURES_PER_BATCH = 4
_ALT_TEXT_GLOBAL_GATE_DEPTH: ContextVar[int] = ContextVar(
    "alt_text_global_gate_depth",
    default=0,
)
_ALT_TEXT_GLOBAL_SEMAPHORE: asyncio.Semaphore | None = None
_ALT_TEXT_GLOBAL_SEMAPHORE_LIMIT = 0
_ALT_TEXT_GLOBAL_SEMAPHORE_LOOP: asyncio.AbstractEventLoop | None = None

FIGURE_DESCRIPTION_RULES = """Descriptions must be grounded only in visible crop content.
Use page context and captions to decide semantics, but never copy document-only
context, captions, filenames or inferred identities into alt_text. Follow each
candidate's description_guidance. Describe only legible values; never invent them.
A captioned or explicitly referenced image must not be marked decorative.
"""


def figure_description_guidance(
    classification: str | None, qr_destinations: tuple[str, ...] = (),
) -> str:
    if qr_destinations:
        return (
            "QR code: the app decoded the code in this crop, which leads to "
            + ", ".join(qr_destinations)
            + ". Say that it is a QR code and where it leads, and give each address exactly. "
            "A QR code is not decorative."
        )
    kind = str(classification or "").lower().replace("_", " ").replace("-", " ")
    if "flow" in kind or "diagram" in kind or "drawing" in kind or "structure" in kind:
        return "Diagram: identify the components and their relationships, flow or sequence."
    if any(word in kind.split() for word in ("chart", "graph", "plot", "heatmap")):
        return "Chart: give the chart type, axes and units, main trend, and legible key values."
    if "screenshot" in kind:
        return "Screenshot: describe the relevant interface, visible state and legible controls or message."
    if "photo" in kind or "natural image" in kind:
        return "Photo: describe visible subjects, actions and setting; do not infer identities."
    if "logo" in kind:
        return "Logo: give the visible name and distinguishing design; do not infer an organization."
    if "equation" in kind or "formula" in kind:
        return "Equation image: transcribe the legible expression in speakable mathematical order."
    return "Describe the visible information concisely and factually."


FIGURE_BATCH_PROMPT = """You are reviewing multiple figure candidates from the same PDF page for accessibility.

For each candidate, decide whether it should:
- keep figure semantics with short alt text
- be marked decorative
- be reclassified because it is actually a table, form region, or artifact
- fall back to manual follow-up

Rules:
- Decide each figure candidate independently.
- Use the PDF page as the primary evidence.
- Use each candidate's bbox, caption, and page-local context to locate it on the page.
- Preserve visible meaning.
- Prefer reclassification when the crop is clearly not a standalone figure.
- When the same page also contains a much larger parent image that appears to contain the same visual context, treat a small crop as a standalone figure only when the crop has independent meaning not already conveyed by surrounding content.
- Prefer `mark_decorative` for redundant child image details only when hiding them would not remove meaning.
- Do not create separate alt text for child image details when the larger parent image already conveys the same content.
- Use `resolved_kind` only when `suggested_action` is `reclassify_region`.
- `resolved_kind` must be one of: `table`, `form_region`, `artifact`.
- Use `set_alt_text` only when one concise factual description is clearly supported.
- Use `mark_decorative` only when the crop is decorative or redundant.
- Use `manual_only` when the image purpose is unclear.
- Do not start alt text with "Image of" or "Picture of".
"""

FIGURE_BATCH_PROMPT += "\n" + FIGURE_DESCRIPTION_RULES

FIGURE_DESCRIPTION_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "suggested_action": {"type": "string", "enum": ["set_alt_text", "mark_decorative", "manual_only"]},
        "alt_text": {"type": "string"},
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
        "reason": {"type": "string"},
    },
    "required": ["suggested_action", "alt_text", "confidence", "reason"],
}


FIGURE_BATCH_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "task_type": {"type": "string", "enum": ["figure_batch_intelligence"]},
        "decisions": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "figure_index": {"type": "integer", "minimum": 0},
                    "summary": {"type": "string"},
                    "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
                    "suggested_action": {
                        "type": "string",
                        "enum": [
                            "set_alt_text",
                            "mark_decorative",
                            "reclassify_region",
                            "manual_only",
                        ],
                    },
                    "reason": {"type": "string"},
                    "alt_text": {"type": "string"},
                    "resolved_kind": {
                        "type": "string",
                        "enum": ["table", "form_region", "artifact"],
                    },
                    "is_decorative": {"type": "boolean"},
                },
                "required": [
                    "figure_index",
                    "summary",
                    "confidence",
                    "suggested_action",
                    "reason",
                ],
            },
        },
    },
    "required": ["task_type", "decisions"],
}


# The long side of a figure image sent to the model. Docling saves figures at
# twice page resolution, and a few at that size exceed provider request limits.
FIGURE_IMAGE_MAX_SIDE = 1600


def _image_data_url(path: Path) -> str:
    """The figure image as a JPEG data URL, no larger than FIGURE_IMAGE_MAX_SIDE."""
    with Image.open(path) as image:
        figure = image.convert("RGB")
    figure.thumbnail((FIGURE_IMAGE_MAX_SIDE, FIGURE_IMAGE_MAX_SIDE))
    buffer = BytesIO()
    figure.save(buffer, format="JPEG", quality=85)
    return "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def _normalize_figure_result(*, figure_index: int, raw: dict[str, Any]) -> dict[str, object]:
    raw = normalize_figure_decision(raw)
    confidence = confidence_label(raw.get("confidence"))
    suggested_action = str(raw.get("suggested_action") or "manual_only").strip() or "manual_only"
    resolved_kind = str(raw.get("resolved_kind") or "").strip() or None
    if suggested_action == "reclassify_region" and resolved_kind not in {
        "table",
        "form_region",
        "artifact",
    }:
        suggested_action = "manual_only"
        resolved_kind = None
    return {
        "task_type": "figure_intelligence",
        "summary": str(raw.get("summary") or "Figure review required.").strip()
        or "Figure review required.",
        "confidence": confidence,
        "confidence_score": confidence_score(confidence),
        "suggested_action": suggested_action,
        "reason": str(raw.get("reason") or "").strip(),
        "figure_index": figure_index,
        "alt_text": str(raw.get("alt_text") or "").strip(),
        "resolved_kind": resolved_kind,
        "is_decorative": bool(raw.get("is_decorative", False)),
    }


def _manual_only_figure_result(
    *, figure_index: int, reason: str, service_failure: dict[str, object] | None = None,
) -> dict[str, object]:
    result: dict[str, object] = {
        "task_type": "figure_intelligence",
        "summary": "Figure review required.",
        "confidence": "low",
        "confidence_score": confidence_score("low"),
        "suggested_action": "manual_only",
        "reason": reason,
        "figure_index": figure_index,
        "alt_text": "",
        "resolved_kind": None,
        "is_decorative": False,
    }
    if service_failure is not None:
        # No model saw the figure; this is not a judgment about it.
        result["service_failure"] = service_failure
    return result


class _CachedFigureRequest:
    """Match cache entries against the request the JSON transport actually sends.

    Only one-candidate batches use this adapter. Multi-candidate prompts and
    semantic follow-ups have shared context and are never cached. Repaired
    or format-fallback responses are not stored either.
    """

    def __init__(
        self, client: LlmClient, cache: AltTextCache, figure: FigureInfo | list[FigureInfo], prompt_version: str,
    ):
        self.client = client
        self.model = client.model
        self.base_url = getattr(client, "base_url", "")
        # The JSON transport reads these from whatever client it is given.
        self.capability_scope = getattr(client, "capability_scope", "")
        self.json_schema = getattr(client, "json_schema", True)
        self.cache = cache
        self.cache_breakpoints = getattr(client, "cache_breakpoints", False)
        self.image_hashes = {}
        for item in figure if isinstance(figure, list) else [figure]:
            with item.path.open("rb") as image:
                self.image_hashes[item.index] = hashlib.file_digest(image, "sha256").hexdigest()
        self.prompt_version = prompt_version
        self.input_hash: str | None = None
        self.request_count = 0
        self.cached = False

    def _entry_hash(self, request_hash: str, index: int) -> str:
        if len(self.image_hashes) == 1:
            return request_hash
        return hashlib.sha256(f"{request_hash}:{index}".encode()).hexdigest()

    async def chat_completion(self, messages: list[dict], **kwargs) -> dict:
        self.request_count += 1
        request = await self.client.prepare_request(messages, **kwargs)
        request.pop("model")
        self.input_hash = await to_thread(request_input_hash, request)
        if self.input_hash:
            decisions = []
            for index, digest in self.image_hashes.items():
                description = await to_thread(self.cache.get, digest, self.model, self.prompt_version, self._entry_hash(self.input_hash, index))
                if not description:
                    break
                decisions.append({
                    "figure_index": index, "suggested_action": "set_alt_text", "alt_text": description,
                    "confidence": "medium", "summary": "Reused a description with identical model inputs.",
                    "reason": "Image, request payload, model and prompt version match the cache.",
                })
            if len(decisions) == len(self.image_hashes):
                self.cached = True
                return {"choices": [{"message": {"content": json.dumps({"task_type": "figure_batch_intelligence", "decisions": decisions})}}]}
        return await self.client.chat_completion(**request)

    def store(self, decision: dict[str, object]) -> None:
        text = str(decision.get("alt_text") or "").strip()
        if (
            self.request_count == 1 and not self.cached and self.input_hash
            and decision.get("suggested_action") == "set_alt_text"
            and decision.get("confidence") == "high" and not decision.get("is_decorative")
            and usable_description(text)
        ):
            index = decision.get("figure_index")
            if index is None and len(self.image_hashes) == 1:
                index = next(iter(self.image_hashes))
            if isinstance(index, int) and index in self.image_hashes:
                self.cache.put(self.image_hashes[index], self.model, self.prompt_version, self._entry_hash(self.input_hash, index), text)


def _bbox_area(bbox: dict[str, Any] | None) -> float:
    if not isinstance(bbox, dict):
        return 0.0
    try:
        width = max(0.0, float(bbox.get("r", 0.0)) - float(bbox.get("l", 0.0)))
        height = max(0.0, float(bbox.get("t", 0.0)) - float(bbox.get("b", 0.0)))
    except Exception:
        return 0.0
    return width * height


def _figure_page_context(page_figures: list[FigureInfo]) -> dict[int, dict[str, Any]]:
    areas = {figure.index: _bbox_area(figure.bbox) for figure in page_figures}
    page_max_area = max(areas.values(), default=0.0)
    context: dict[int, dict[str, Any]] = {}
    for figure in page_figures:
        area = areas.get(figure.index, 0.0)
        larger_siblings = [
            sibling
            for sibling in page_figures
            if sibling.index != figure.index and areas.get(sibling.index, 0.0) > area * 8.0
        ]
        likely_child_ui = bool(
            figure.caption in (None, "")
            and area > 0.0
            and page_max_area > 0.0
            and area / page_max_area <= 0.02
            and larger_siblings
        )
        context[figure.index] = {
            "bbox_area": round(area, 2),
            "relative_area": round(area / page_max_area, 4) if page_max_area > 0.0 else 0.0,
            "likely_child_ui_figure": likely_child_ui,
            "larger_sibling_indexes": [sibling.index for sibling in larger_siblings[:4]],
        }
    return context


_GENERIC_CHILD_DETAIL_ALT_RE = re.compile(
    r"\b(icon|button|symbol|glyph|marker|control|arrow)\b",
    re.IGNORECASE,
)


def _should_suppress_child_ui_alt(
    *, raw: dict[str, Any], figure_context: dict[str, Any] | None
) -> bool:
    if not isinstance(figure_context, dict) or not figure_context.get("likely_child_ui_figure"):
        return False
    if str(raw.get("suggested_action") or "").strip() != "set_alt_text":
        return False
    alt_text = str(raw.get("alt_text") or "").strip()
    if not alt_text:
        return False
    normalized = " ".join(alt_text.split())
    if len(normalized) > 80:
        return False
    if normalized.lower().startswith("screenshot of"):
        return False
    if normalized.lower().startswith("dialog showing"):
        return False
    if _GENERIC_CHILD_DETAIL_ALT_RE.search(normalized) is None:
        return False
    return True


def _finalize_figure_result(
    *,
    figure_index: int,
    raw: dict[str, Any],
    figure_context: dict[str, Any] | None = None,
) -> dict[str, object]:
    raw = normalize_figure_decision(raw)
    if _should_suppress_child_ui_alt(raw=raw, figure_context=figure_context):
        raw = {
            **raw,
            "summary": str(raw.get("summary") or "").strip()
            or "Redundant child image detail inside a larger parent image.",
            "suggested_action": "mark_decorative",
            "reason": str(raw.get("reason") or "").strip()
            or "Small child image detail is redundant with the larger parent image on the page.",
            "alt_text": "",
            "is_decorative": True,
        }
    return _normalize_figure_result(figure_index=figure_index, raw=raw)


def _confirmed_alone(result: dict[str, object]) -> bool:
    """A confident batch decision to hide or replace a figure, which the
    single-figure review confirms before it stands. The batch prompt favours
    hiding "redundant child details" and has hidden charts and text headings
    that the single-figure prompt describes."""
    suggested_action = str(result.get("suggested_action") or "").strip()
    return confidence_label(result.get("confidence")) != "low" and (
        suggested_action in {"mark_decorative", "reclassify_region"}
        or bool(result.get("is_decorative"))
    )


def _requires_single_figure_followup(result: dict[str, object]) -> bool:
    suggested_action = str(result.get("suggested_action") or "").strip() or "manual_only"
    confidence = confidence_label(result.get("confidence"))
    alt_text = str(result.get("alt_text") or "").strip()
    if confidence == "low":
        return True
    if suggested_action == "manual_only":
        return True
    if _confirmed_alone(result):
        return True
    if suggested_action == "set_alt_text" and not usable_description(alt_text):
        return True
    return False


def _alt_text_max_concurrency() -> int:
    settings = get_settings()
    try:
        value = int(getattr(settings, "alt_text_max_concurrency", 8))
    except (TypeError, ValueError):
        value = 8
    return max(1, value)


def _alt_text_global_max_concurrency() -> int:
    settings = get_settings()
    try:
        value = int(getattr(settings, "alt_text_global_max_concurrency", 12))
    except (TypeError, ValueError):
        value = 12
    return max(1, value)


def _alt_text_global_semaphore() -> asyncio.Semaphore:
    global _ALT_TEXT_GLOBAL_SEMAPHORE
    global _ALT_TEXT_GLOBAL_SEMAPHORE_LIMIT
    global _ALT_TEXT_GLOBAL_SEMAPHORE_LOOP

    loop = asyncio.get_running_loop()
    limit = _alt_text_global_max_concurrency()
    if (
        _ALT_TEXT_GLOBAL_SEMAPHORE is None
        or _ALT_TEXT_GLOBAL_SEMAPHORE_LIMIT != limit
        or _ALT_TEXT_GLOBAL_SEMAPHORE_LOOP is not loop
    ):
        _ALT_TEXT_GLOBAL_SEMAPHORE = asyncio.Semaphore(limit)
        _ALT_TEXT_GLOBAL_SEMAPHORE_LIMIT = limit
        _ALT_TEXT_GLOBAL_SEMAPHORE_LOOP = loop
    return _ALT_TEXT_GLOBAL_SEMAPHORE


@asynccontextmanager
async def _alt_text_global_slot():
    depth = _ALT_TEXT_GLOBAL_GATE_DEPTH.get()
    if depth > 0:
        token = _ALT_TEXT_GLOBAL_GATE_DEPTH.set(depth + 1)
        try:
            yield
        finally:
            _ALT_TEXT_GLOBAL_GATE_DEPTH.reset(token)
        return

    async with _alt_text_global_semaphore():
        token = _ALT_TEXT_GLOBAL_GATE_DEPTH.set(1)
        try:
            yield
        finally:
            _ALT_TEXT_GLOBAL_GATE_DEPTH.reset(token)


async def generate_figure_intelligence(
    *,
    figure: FigureInfo,
    llm_client: LlmClient,
    job: Job | Any | None = None,
    original_filename: str = "",
    reviewer_feedback: str | None = None,
    previous_intelligence: dict[str, Any] | None = None,
    figure_context: dict[str, Any] | None = None,
    description_only: bool = False,
) -> dict[str, object]:
    destinations = await to_thread(qr_destinations, figure.path)
    unit = SemanticUnit(
        unit_id=f"figure-{figure.index}",
        unit_type="figure",
        page=int(figure.page) + 1 if isinstance(figure.page, int) and figure.page >= 0 else 1,
        accessibility_goal=(
            "Decide whether this candidate region is a meaningful standalone figure, decorative content, "
            "or not really a figure at all for assistive technology. "
            + FIGURE_DESCRIPTION_RULES
        ),
        bbox=figure.bbox,
        nearby_context=[
            {"type": "caption", "text": str(figure.caption or "").strip()},
        ]
        if figure.caption
        else [],
        current_semantics={"caption": str(figure.caption or "").strip()},
        metadata={
            "extra_image_data_urls": [_image_data_url(figure.path)] if figure.path.exists() else [],
            "figure_index": figure.index,
            "classification": figure.classification,
            "description_guidance": figure_description_guidance(figure.classification, destinations),
            "reviewer_feedback": reviewer_feedback or "",
            "previous_intelligence": previous_intelligence or {},
        },
    )
    if job is None and original_filename:
        from types import SimpleNamespace

        job = SimpleNamespace(original_filename=original_filename)
    try:
        async with _alt_text_global_slot():
            if description_only:
                # The ordinary semantic prompt permits reclassification. That
                # decision has already failed its coverage check; a screenshot
                # of controls is still an image, not an interactive PDF form.
                raw = await request_llm_json(
                    llm_client=llm_client,
                    content=[
                        {"type": "text", "text": (
                            "Describe this retained figure for a screen reader. A screenshot of "
                            "a form, toolbar or palette is a static image. No tagged replacement "
                            "carries its information, so text, a list, code or a form control "
                            "in it is described too: what it is, its subject and its key "
                            "content. Return set_alt_text with a grounded description, "
                            "mark_decorative only for decoration, or manual_only only if the "
                            "crop is illegible. Do not propose reclassification.\n"
                            + FIGURE_DESCRIPTION_RULES
                        )},
                        context_json_part(unit.to_prompt_dict()),
                        {"type": "image_url", "image_url": {"url": _image_data_url(figure.path)}},
                    ],
                    schema_name="figure_description",
                    response_schema=FIGURE_DESCRIPTION_SCHEMA,
                )
                return _normalize_figure_result(figure_index=figure.index, raw=raw)
            decision = await adjudicate_semantic_unit(job=job, unit=unit, llm_client=llm_client)
    except Exception as exc:
        raise_if_model_access_refused()
        logger.warning("Figure %s semantics failed: %s", figure.index, exc)
        failure = model_service_failure(exc)
        if failure is not None:
            status = f" {failure['status']}" if failure["status"] is not None else ""
            return _manual_only_figure_result(
                figure_index=figure.index,
                reason=f"The model service did not answer ({failure['error']}{status}).",
                service_failure=failure,
            )
        return _manual_only_figure_result(
            figure_index=figure.index,
            reason=f"Figure semantics fallback: {exc}",
        )
    return _finalize_figure_result(
        figure_index=figure.index,
        figure_context=figure_context,
        raw={
            "summary": decision.summary,
            "confidence": decision.confidence,
            "suggested_action": decision.suggested_action,
            "reason": decision.reason,
            "alt_text": decision.alt_text or decision.resolved_text or "",
            "resolved_kind": decision.resolved_kind,
            "is_decorative": decision.is_decorative,
        },
    )


async def generate_figures_intelligence(
    *,
    figures: list[FigureInfo],
    llm_client: LlmClient,
    job: Job | Any | None = None,
    original_filename: str = "",
    description_cache: AltTextCache | None = None,
    prompt_version: str = "",
) -> list[dict[str, object]]:
    if not figures:
        return []

    grouped: dict[int, list[FigureInfo]] = defaultdict(list)
    for figure in figures:
        page = int(figure.page) + 1 if isinstance(figure.page, int) and figure.page >= 0 else 1
        grouped[page].append(figure)

    semaphore = asyncio.Semaphore(_alt_text_max_concurrency())
    job_filename = getattr(job, "original_filename", original_filename) if job is not None else original_filename

    language = None
    if job is not None and isinstance(getattr(job, "structure_json", None), str):
        try:
            language = json.loads(job.structure_json).get("language")
        except (ValueError, AttributeError):
            pass

    async def _generate_page_results(page: int) -> dict[int, dict[str, object]]:
        async with semaphore, _alt_text_global_slot():
            page_results: dict[int, dict[str, object]] = {}
            page_figures = sorted(grouped[page], key=lambda fig: fig.index)
            page_context = _figure_page_context(page_figures)
            for start in range(0, len(page_figures), MAX_FIGURES_PER_BATCH):
                chunk = page_figures[start : start + MAX_FIGURES_PER_BATCH]
                destinations = await to_thread(
                    lambda chunk=chunk: {figure.index: qr_destinations(figure.path) for figure in chunk}
                )
                context_payload = {
                    "job_filename": job_filename,
                    "description_language": language or "Use the language of the document.",
                    "page": page,
                    "candidates": [
                        {
                            "figure_index": figure.index,
                            "caption": str(figure.caption or "").strip(),
                            "page": page,
                            "bbox": figure.bbox,
                            "classification": figure.classification,
                            "description_guidance": figure_description_guidance(
                                figure.classification, destinations[figure.index],
                            ),
                            **page_context.get(figure.index, {}),
                        }
                        for figure in chunk
                    ],
                }
                page_images = await to_thread(page_preview_parts, job, [page])
                content: list[dict[str, Any]] = [
                    {"type": "text", "text": FIGURE_BATCH_PROMPT},
                    *page_images,
                    context_json_part(context_payload),
                ]
                for figure in chunk:
                    if figure.path.exists():
                        content.extend(
                            [
                                {"type": "text", "text": f"Figure candidate {figure.index} crop:"},
                                {"type": "image_url", "image_url": {"url": _image_data_url(figure.path)}},
                            ]
                        )
                # A multi-candidate batch exposes every candidate to all the
                # others, so its context cannot be separated per figure.
                cached_request = None
                if description_cache is not None:
                    try:
                        cached_request = await to_thread(
                            _CachedFigureRequest, llm_client, description_cache, chunk, prompt_version,
                        )
                    except OSError:
                        pass
                parsed: dict[str, Any] | None
                try:
                    parsed = await request_llm_json(
                        llm_client=cached_request or llm_client,
                        content=content,
                        schema_name="figure_batch_intelligence",
                        response_schema=FIGURE_BATCH_SCHEMA,
                        cache_breakpoint_index=len(page_images) if page_images else 0,
                    )
                except Exception as exc:
                    raise_if_model_access_refused()
                    logger.warning("Figure batch on page %s failed: %s", page, exc)
                    parsed = None

                chunk_index_set = {figure.index for figure in chunk}
                seen: set[int] = set()
                provisional: dict[int, dict[str, object]] = {}
                items = (parsed or {}).get("decisions") or []
                # Some providers return a single decision despite the array schema.
                # Accept it only when it names a candidate in this request.
                if not items and isinstance((parsed or {}).get("figure_index"), int):
                    items = [parsed]
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    figure_index = item.get("figure_index")
                    if not isinstance(figure_index, int) or figure_index not in chunk_index_set:
                        continue
                    finalized = _finalize_figure_result(
                        figure_index=figure_index,
                        figure_context=page_context.get(figure_index),
                        raw=item,
                    )
                    if _requires_single_figure_followup(finalized):
                        provisional[figure_index] = finalized
                        continue
                    if cached_request is not None and cached_request.cached:
                        finalized.update({
                            "source": "cache", "cached": True, "prompt_version": prompt_version,
                        })
                    page_results[figure_index] = finalized
                    seen.add(figure_index)

                if cached_request is not None:
                    for index in seen:
                        await to_thread(cached_request.store, page_results[index])
                for figure in chunk:
                    if figure.index in seen:
                        continue
                    followup = await generate_figure_intelligence(
                        figure=figure,
                        llm_client=llm_client,
                        job=job,
                        original_filename=original_filename,
                        figure_context=page_context.get(figure.index),
                    )
                    previous = provisional.get(figure.index)
                    if (
                        previous is not None
                        and usable_description(str(previous.get("alt_text") or ""))
                        and followup.get("suggested_action") in {"set_alt_text", "manual_only"}
                        and not usable_description(str(followup.get("alt_text") or ""))
                    ):
                        followup = previous
                    if (
                        previous is not None
                        and _confirmed_alone(previous)
                        and followup.get("suggested_action") in {"set_alt_text", "manual_only"}
                        and not usable_description(str(followup.get("alt_text") or ""))
                    ):
                        # The single review describes what the batch would hide;
                        # when it cannot describe the figure, the batch's decision
                        # to hide or replace it stands (its kind may be one the
                        # review cannot name, such as text or code).
                        followup = previous
                    if (
                        previous is not None
                        and usable_description(str(previous.get("alt_text") or ""))
                        and followup.get("suggested_action") == "reclassify_region"
                        and followup.get("resolved_kind") in {"table", "form_region"}
                        and not usable_description(str(followup.get("alt_text") or ""))
                    ):
                        # Coverage is checked later. Keep the crop description in
                        # case the proposed replacement carries no actual content.
                        followup = {**followup, "alt_text": previous["alt_text"],
                                    "description_source": "batch"}
                    page_results[figure.index] = followup
            return page_results

    results: dict[int, dict[str, object]] = {}
    for page_results in await asyncio.gather(*[_generate_page_results(page) for page in sorted(grouped)]):
        results.update(page_results)
    return [results[figure.index] for figure in sorted(figures, key=lambda fig: fig.index)]
