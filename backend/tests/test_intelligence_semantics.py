import asyncio
import json
from types import SimpleNamespace

import pikepdf

from app.services import intelligence_semantics
from app.services.intelligence_semantics import adjudicate_semantic_unit
from app.services.semantic_units import SemanticUnit


class _FakeLlmClient:
    cache_breakpoints = True
    model = "test-model"

    def __init__(self, payloads):
        self.payloads = list(payloads)
        self.calls: list[dict] = []

    async def chat_completion(self, messages, **kwargs):
        payload = self.payloads.pop(0)
        self.calls.append({"messages": messages, "kwargs": kwargs})
        return {"choices": [{"message": {"content": json.dumps(payload)}}]}


def _job(tmp_path):
    pdf_path = tmp_path / "sample.pdf"
    pdf = pikepdf.Pdf.new()
    pdf.add_blank_page(page_size=(200, 200))
    pdf.add_blank_page(page_size=(200, 200))
    pdf.save(str(pdf_path))
    return SimpleNamespace(
        original_filename="sample.pdf",
        input_path=str(pdf_path),
        output_path=str(pdf_path),
    )


def test_adjudicate_semantic_unit_repairs_missing_required_payload(monkeypatch, tmp_path):
    monkeypatch.setattr(
        intelligence_semantics,
        "page_preview_parts",
        lambda job, page_numbers: [
            {
                "type": "image_url",
                "image_url": {"url": f"data:image/jpeg;base64:page-{next(iter(page_numbers), 1)}"},
            }
        ],
    )
    llm = _FakeLlmClient(
        [
            {
                "task_type": "semantic_unit_adjudication",
                "summary": "The chart can be described.",
                "confidence": "high",
                "unit_id": "figure-1",
                "unit_type": "figure",
                "suggested_action": "set_alt_text",
                "reason": "The bars are clear.",
                "alt_text": "",
            },
            {
                "task_type": "semantic_unit_adjudication",
                "summary": "The chart can be described.",
                "confidence": "high",
                "unit_id": "figure-1",
                "unit_type": "figure",
                "suggested_action": "set_alt_text",
                "reason": "The bars are clear.",
                "alt_text": "Three bars rising from left to right.",
            },
        ]
    )

    unit = SemanticUnit(
        unit_id="figure-1",
        unit_type="figure",
        page=1,
        accessibility_goal="Describe the figure.",
        bbox={"l": 10, "t": 20, "r": 50, "b": 40},
    )
    decision = asyncio.run(adjudicate_semantic_unit(job=_job(tmp_path), unit=unit, llm_client=llm))

    assert decision.suggested_action == "set_alt_text"
    assert decision.alt_text == "Three bars rising from left to right."
    assert len(llm.calls) == 2
    repair_prompt = llm.calls[1]["messages"][0]["content"][1]["text"]
    assert "populate `alt_text`" in repair_prompt


def test_unit_images_are_not_repeated_as_prompt_text():
    from app.services.semantic_units import SemanticUnit

    data_url = "data:image/png;base64," + "A" * 100_000
    unit = SemanticUnit(
        unit_id="figure-0",
        unit_type="figure",
        page=1,
        accessibility_goal="Describe the figure.",
        metadata={"extra_image_data_urls": [data_url], "figure_index": 0},
    )

    prompt = unit.to_prompt_dict()

    assert prompt["metadata"] == {"figure_index": 0}
    assert unit.metadata["extra_image_data_urls"] == [data_url]
