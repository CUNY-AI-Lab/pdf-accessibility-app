"""Step 4: what the models decided about each figure."""

from dataclasses import dataclass
from typing import Any

from app.pipeline.structure import FigureInfo
from app.services.figure_state import FigureStatus

# A figure the app could not describe: it has no alt text and waits for a
# person. Nothing is approved or written in its place.
NEEDS_DESCRIPTION = FigureStatus.NEEDS_DESCRIPTION


@dataclass
class AltTextResult:
    figure_index: int
    generated_text: str
    status: FigureStatus = FigureStatus.DESCRIPTION
    suggested_action: str = "set_alt_text"
    confidence: str = "medium"
    reviewable: bool = False

    def __post_init__(self) -> None:
        self.status = FigureStatus(self.status)


def figure_applied_change_specs(
    *,
    figures: list[FigureInfo],
    alt_texts: list[AltTextResult],
) -> list[dict[str, Any]]:
    specs: list[dict[str, Any]] = []
    figure_by_index = {figure.index: figure for figure in figures}
    for result in alt_texts:
        figure = figure_by_index.get(result.figure_index)
        if figure is None:
            continue

        if result.status == "rejected":
            title = f"Image {result.figure_index + 1} is decorative"
            detail = "The AI found that this image adds nothing, so screen readers skip it."
        elif result.status == NEEDS_DESCRIPTION:
            title = f"Image {result.figure_index + 1} needs a description"
            detail = (
                "The app could not describe this image, so a screen reader can't say what it shows. "
                "Write a description for it."
            )
        else:
            title = f"Image {result.figure_index + 1} is described"
            detail = "The AI wrote its description."

        metadata: dict[str, Any] = {
            "figure_index": result.figure_index,
            "confidence": result.confidence,
            "suggested_action": result.suggested_action,
        }
        if figure.page is not None:
            metadata["page"] = int(figure.page) + 1
        if isinstance(figure.caption, str) and figure.caption.strip():
            metadata["caption"] = figure.caption.strip()
        if isinstance(figure.bbox, dict):
            metadata["bbox"] = figure.bbox

        specs.append(
            {
                "task_type": "figure_semantics",
                "title": title,
                "detail": detail,
                "importance": "medium",
                "reviewable": result.reviewable,
                "metadata": metadata,
                "before": {
                    "generated_text": None,
                    "edited_text": None,
                    "status": None,
                },
                "after": {
                    "generated_text": result.generated_text,
                    "edited_text": None,
                    "status": result.status,
                },
            }
        )
    return specs
