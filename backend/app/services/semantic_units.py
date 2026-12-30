from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(slots=True)
class SemanticUnit:
    unit_id: str
    unit_type: str
    page: int
    accessibility_goal: str
    bbox: dict[str, float] | None = None
    nearby_context: list[dict[str, Any]] = field(default_factory=list)
    current_semantics: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_prompt_dict(self) -> dict[str, Any]:
        data = asdict(self)
        if not self.bbox:
            data.pop("bbox", None)
        # Images go to the model as image parts; as text, one figure's data
        # URL alone can fill the model's context.
        data["metadata"] = {
            key: value for key, value in data["metadata"].items() if key != "extra_image_data_urls"
        }
        return data


@dataclass(slots=True)
class SemanticDecision:
    unit_id: str
    summary: str
    confidence: str
    confidence_score: float
    suggested_action: str
    reason: str
    alt_text: str | None = None
    resolved_kind: str | None = None
    is_decorative: bool = False
