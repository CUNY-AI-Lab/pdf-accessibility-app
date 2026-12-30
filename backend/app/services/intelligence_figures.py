from __future__ import annotations

import base64
import logging
from io import BytesIO
from pathlib import Path
from typing import Any

from PIL import Image

from app.models import Job
from app.pipeline.qr_codes import qr_destinations
from app.pipeline.structure import FigureInfo
from app.services.figure_decisions import normalize_figure_decision
from app.services.intelligence_normalize import confidence_label, confidence_score
from app.services.intelligence_semantics import adjudicate_semantic_unit
from app.services.llm_client import LlmClient, model_service_failure, raise_if_model_access_refused
from app.services.semantic_units import SemanticUnit
from app.services.thread_work import to_thread

logger = logging.getLogger(__name__)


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


async def generate_figure_intelligence(
    *,
    figure: FigureInfo,
    llm_client: LlmClient,
    job: Job,
    reviewer_feedback: str | None = None,
    previous_intelligence: dict[str, Any] | None = None,
) -> dict[str, object]:
    """Ask about one figure again, with what a person said of the last answer."""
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
    try:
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
    return _normalize_figure_result(
        figure_index=figure.index,
        raw={
            "summary": decision.summary,
            "confidence": decision.confidence,
            "suggested_action": decision.suggested_action,
            "reason": decision.reason,
            "alt_text": decision.alt_text or "",
            "resolved_kind": decision.resolved_kind,
            "is_decorative": decision.is_decorative,
        },
    )
