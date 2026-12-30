from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(slots=True)
class BBoxModel:
    l: float
    t: float
    r: float
    b: float

    def to_dict(self) -> dict[str, float]:
        return {
            "l": float(self.l),
            "t": float(self.t),
            "r": float(self.r),
            "b": float(self.b),
        }


@dataclass(slots=True)
class BlockModel:
    review_id: str
    page: int
    order: int
    role: str
    text: str = ""
    native_text_candidate: str = ""
    resolved_text: str | None = None
    level: int | None = None
    bbox: BBoxModel | None = None
    provenance: str = "legacy_structure"
    confidence: float = 0.5
    source_ids: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        if self.bbox is not None:
            data["bbox"] = self.bbox.to_dict()
        return data


@dataclass(slots=True)
class FieldModel:
    field_review_id: str
    page: int
    order: int
    field_type: str
    field_name: str = ""
    accessible_name: str = ""
    value_text: str = ""
    bbox: BBoxModel | None = None
    provenance: str = "pdf_widgets"
    confidence: float = 0.5
    label_quality: str = "missing"
    source_ids: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        if self.bbox is not None:
            data["bbox"] = self.bbox.to_dict()
        return data


@dataclass(slots=True)
class PageModel:
    page_number: int
    blocks: list[BlockModel] = field(default_factory=list)
    fields: list[FieldModel] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "page_number": self.page_number,
            "blocks": [block.to_dict() for block in self.blocks],
            "fields": [field.to_dict() for field in self.fields],
        }


@dataclass(slots=True)
class DocumentModel:
    title: str = ""
    pages: list[PageModel] = field(default_factory=list)
    provenance: str = "legacy_structure"

    def page(self, page_number: int) -> PageModel | None:
        for page in self.pages:
            if page.page_number == page_number:
                return page
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "provenance": self.provenance,
            "pages": [page.to_dict() for page in self.pages],
        }
