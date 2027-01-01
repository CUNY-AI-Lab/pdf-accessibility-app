import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from app.services import font_review
from app.services.font_review import (
    _font_review_content,
    generate_font_review,
    select_auto_font_resolution,
)
from app.services.intelligence_llm_utils import (
    DEFAULT_MAX_OUTPUT_TOKENS,
    extract_json_object,
    job_pdf_path,
)


def _job(tmp_path, *, structure: dict | None = None, ocr_language: str | None = None):
    pdf_path = tmp_path / "sample.pdf"
    pdf_path.write_bytes(b"%PDF-1.4\n% test\n")
    return SimpleNamespace(
        original_filename="sample.pdf",
        input_path=str(pdf_path),
        output_path=str(pdf_path),
        structure_json=json.dumps(structure or {}),
        ocr_language=ocr_language,
    )


def _task(task_type: str, *, metadata: dict | None = None):
    return SimpleNamespace(
        task_type=task_type,
        title=f"{task_type} task",
        detail=f"{task_type} detail",
        severity="high",
        source="fidelity",
        metadata_json=json.dumps(metadata or {}),
    )


class _FakeLlmClient:
    def __init__(self, payload: dict):
        self.payload = payload
        self.model = "qwen3-vl-235b-a22b-instruct"
        self.calls: list[dict] = []

    async def chat_completion(self, messages, **kwargs):
        if isinstance(self.payload, list):
            if not self.payload:
                raise AssertionError("No fake LLM payloads left")
            payload = self.payload.pop(0)
        else:
            payload = self.payload
        self.calls.append({"messages": messages, "kwargs": kwargs})
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(payload),
                    }
                }
            ]
        }


def test_extract_json_object_accepts_fenced_json():
    parsed = extract_json_object(
        """```json
        {"summary":"ok","confidence":"high"}
        ```"""
    )

    assert parsed == {"summary": "ok", "confidence": "high"}


def test_extract_json_object_accepts_trailing_text_after_first_json_object():
    parsed = extract_json_object('{"summary":"ok"}\n{"ignored":true}')

    assert parsed == {"summary": "ok"}


def test_job_pdf_path_falls_back_to_input_when_output_missing(tmp_path):
    job = _job(tmp_path)
    missing_output = tmp_path / "missing-output.pdf"
    job.output_path = str(missing_output)

    pdf_path = job_pdf_path(job)

    assert pdf_path == Path(job.input_path)


def test_font_review_uses_review_targets_and_page_structure_context(monkeypatch, tmp_path):
    monkeypatch.setattr(
        font_review,
        "render_page_jpeg_data_url",
        lambda pdf_path, page_number: f"data:image/jpeg;base64,page-{page_number}",
    )
    monkeypatch.setattr(
        font_review,
        "render_target_previews_png_data_urls",
        lambda pdf_path, context_path: [
            ("target region", f"data:image/png;base64,target-{hash(context_path) % 10}")
        ],
    )

    content = _font_review_content(
        _job(
            tmp_path,
            structure={
                "elements": [
                    {
                        "type": "list_item",
                        "page": 1,
                        "text": "Arrow marker precedes this list entry in the source.",
                    },
                    {
                        "type": "paragraph",
                        "page": 1,
                        "text": "The same marker repeats before multiple entries.",
                    },
                ]
            },
        ),
        _task(
            "font_text_fidelity",
            metadata={
                "pages_to_check": [2, 5],
                "fonts_to_check": ["MathematicalPi-Six"],
                "font_rule_ids": ["ISO 14289-1:2014-7.21.7-1"],
                "font_review_targets": [
                    {
                        "page": 2,
                        "font": "MathematicalPi-Six",
                        "operator_index": 132,
                        "context_path": "root/document[0]/pages[1]/contentStream[0]/operators[132]/usedGlyphs[0](Font Font 1 0 0 0 true)",
                    }
                ],
            },
        ),
    )

    prompt_text = content[0]["text"]
    assert '"pages_to_check": [\n    2,\n    5\n  ]' in prompt_text
    assert "MathematicalPi-Six" in prompt_text
    assert '"target_previews": [' in prompt_text
    assert '"page_structure_fragments": [' in prompt_text
    assert "Arrow marker precedes this list entry in the source." in prompt_text
    assert len(content) == 4
    assert content[1]["image_url"]["url"] == "data:image/jpeg;base64,page-2"
    assert content[2]["image_url"]["url"] == "data:image/jpeg;base64,page-5"
    assert content[3]["image_url"]["url"].startswith("data:image/png;base64,target-")


def test_font_review_keeps_font_actualtext_candidates(monkeypatch, tmp_path):
    monkeypatch.setattr(
        font_review,
        "render_page_jpeg_data_url",
        lambda pdf_path, page_number: f"data:image/jpeg;base64,page-{page_number}",
    )

    fake_llm = _FakeLlmClient(
        {
            "task_type": "font_text_fidelity",
            "summary": "Single symbol likely needs manual ActualText.",
            "confidence": "medium",
            "suggested_action": "actualtext_candidate",
            "reason": "The remaining font issue is localized to one operator.",
            "review_focus": [
                {
                    "page": 2,
                    "font": "MathematicalPi-Six",
                    "operator_index": 132,
                    "recommended_reviewer_action": "compare the visible symbol and apply ActualText if it matches",
                }
            ],
            "actualtext_candidates": [
                {
                    "page": 2,
                    "operator_index": 132,
                    "font": "MathematicalPi-Six",
                    "proposed_actualtext": "bullet",
                    "confidence": "medium",
                    "reason": "Appears to be a single bullet-like glyph.",
                }
            ],
            "reviewer_checklist": ["Verify the symbol visually before applying."],
        }
    )

    suggestion = asyncio.run(
        generate_font_review(
            job=_job(tmp_path),
            task=_task(
                "font_text_fidelity",
                metadata={
                    "pages_to_check": [2],
                    "fonts_to_check": ["MathematicalPi-Six"],
                    "font_rule_ids": ["ISO 14289-1:2014-7.21.7-1"],
                    "font_review_targets": [
                        {"page": 2, "font": "MathematicalPi-Six", "operator_index": 132}
                    ],
                },
            ),
            llm_client=fake_llm,
        )
    )

    candidates = suggestion.get("actualtext_candidates")
    assert isinstance(candidates, list)
    assert candidates[0]["operator_index"] == 132
    assert candidates[0]["proposed_actualtext"] == "bullet"
    assert fake_llm.calls[0]["kwargs"]["temperature"] == 0
    # A font review lists every target, so it may run longer than other answers.
    assert fake_llm.calls[0]["kwargs"]["max_tokens"] > DEFAULT_MAX_OUTPUT_TOKENS


def test_select_auto_font_resolution_accepts_high_confidence_single_glyph(monkeypatch, tmp_path):
    monkeypatch.setattr(
        font_review,
        "inspect_context_font_target",
        lambda pdf_path, context_path: {
            "font_code": 1,
            "font_code_hex": "01",
            "font_base_name": "ExampleSymbolFont",
            "target_operator": "Tj",
        },
    )

    selected = select_auto_font_resolution(
        job=_job(tmp_path),
        task=_task(
            "font_text_fidelity",
            metadata={
                "font_rule_ids": ["ISO 14289-1:2014-7.21.7-1"],
                "font_review_targets": [
                    {
                        "page": 2,
                        "font": "ExampleSymbolFont",
                        "operator_index": 132,
                        "context_path": "ctx-1",
                    },
                    {
                        "page": 2,
                        "font": "ExampleSymbolFont",
                        "operator_index": 194,
                        "context_path": "ctx-2",
                    },
                ],
            },
        ),
        intelligence={
            "task_type": "font_text_fidelity",
            "confidence": "high",
            "suggested_action": "font_map_candidate",
            "actualtext_candidates": [
                {
                    "page": 2,
                    "operator_index": 132,
                    "font": "ExampleSymbolFont",
                    "proposed_actualtext": "►",
                    "confidence": "high",
                },
                {
                    "page": 2,
                    "operator_index": 194,
                    "font": "ExampleSymbolFont",
                    "proposed_actualtext": "►",
                    "confidence": "high",
                },
            ],
        },
    )

    assert selected == {
        "resolution_type": "font_map",
        "page_number": 2,
        "operator_index": 132,
        "unicode_text": "►",
        "font": "ExampleSymbolFont",
        "font_base_name": "ExampleSymbolFont",
        "font_code_hex": "01",
        "target_count": 2,
    }


def test_select_auto_font_resolution_rejects_divergent_or_low_confidence_candidates(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(
        font_review,
        "inspect_context_font_target",
        lambda pdf_path, context_path: {
            "font_code": 1,
            "font_code_hex": "01",
            "font_base_name": "ExampleSymbolFont",
            "target_operator": "Tj",
        },
    )

    task = _task(
        "font_text_fidelity",
        metadata={
            "font_rule_ids": ["ISO 14289-1:2014-7.21.7-1"],
            "font_review_targets": [
                {
                    "page": 2,
                    "font": "ExampleSymbolFont",
                    "operator_index": 132,
                    "context_path": "ctx-1",
                }
            ],
        },
    )

    low_confidence = select_auto_font_resolution(
        job=_job(tmp_path),
        task=task,
        intelligence={
            "task_type": "font_text_fidelity",
            "confidence": "medium",
            "suggested_action": "font_map_candidate",
            "actualtext_candidates": [
                {
                    "page": 2,
                    "operator_index": 132,
                    "font": "ExampleSymbolFont",
                    "proposed_actualtext": "►",
                    "confidence": "medium",
                }
            ],
        },
    )
    assert low_confidence is None

    divergent = select_auto_font_resolution(
        job=_job(tmp_path),
        task=_task(
            "font_text_fidelity",
            metadata={
                "font_rule_ids": ["ISO 14289-1:2014-7.21.7-1"],
                "font_review_targets": [
                    {
                        "page": 2,
                        "font": "ExampleSymbolFont",
                        "operator_index": 132,
                        "context_path": "ctx-1",
                    },
                    {
                        "page": 2,
                        "font": "ExampleSymbolFont",
                        "operator_index": 194,
                        "context_path": "ctx-2",
                    },
                ],
            },
        ),
        intelligence={
            "task_type": "font_text_fidelity",
            "confidence": "high",
            "suggested_action": "font_map_candidate",
            "actualtext_candidates": [
                {
                    "page": 2,
                    "operator_index": 132,
                    "font": "ExampleSymbolFont",
                    "proposed_actualtext": "►",
                    "confidence": "high",
                },
                {
                    "page": 2,
                    "operator_index": 194,
                    "font": "ExampleSymbolFont",
                    "proposed_actualtext": "•",
                    "confidence": "high",
                },
            ],
        },
    )
    assert divergent is None


def test_select_auto_font_resolution_accepts_actualtext_action_when_candidates_are_safe(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(
        font_review,
        "inspect_context_font_target",
        lambda pdf_path, context_path: {
            "font_code": 1,
            "font_code_hex": "01",
            "font_base_name": "ExampleSymbolFont",
            "target_operator": "Tj",
        },
    )

    selected = select_auto_font_resolution(
        job=_job(tmp_path),
        task=_task(
            "font_text_fidelity",
            metadata={
                "font_rule_ids": ["ISO 14289-1:2014-7.21.7-1"],
                "font_review_targets": [
                    {
                        "page": 2,
                        "font": "ExampleSymbolFont",
                        "operator_index": 132,
                        "context_path": "ctx-1",
                    }
                ],
            },
        ),
        intelligence={
            "task_type": "font_text_fidelity",
            "confidence": "high",
            "suggested_action": "actualtext_candidate",
            "review_focus": [
                {
                    "page": 2,
                    "operator_index": 132,
                    "is_likely_decorative": False,
                }
            ],
            "actualtext_candidates": [
                {
                    "page": 2,
                    "operator_index": 132,
                    "font": "ExampleSymbolFont",
                    "proposed_actualtext": "►",
                    "confidence": "high",
                }
            ],
        },
    )

    assert selected == {
        "resolution_type": "font_map",
        "page_number": 2,
        "operator_index": 132,
        "unicode_text": "►",
        "font": "ExampleSymbolFont",
        "font_base_name": "ExampleSymbolFont",
        "font_code_hex": "01",
        "target_count": 1,
    }


def test_select_auto_font_resolution_rejects_decorative_actualtext_action(monkeypatch, tmp_path):
    monkeypatch.setattr(
        font_review,
        "inspect_context_font_target",
        lambda pdf_path, context_path: {
            "font_code": 1,
            "font_code_hex": "01",
            "font_base_name": "ExampleSymbolFont",
            "target_operator": "Tj",
        },
    )

    selected = select_auto_font_resolution(
        job=_job(tmp_path),
        task=_task(
            "font_text_fidelity",
            metadata={
                "font_rule_ids": ["ISO 14289-1:2014-7.21.7-1"],
                "font_review_targets": [
                    {
                        "page": 2,
                        "font": "ExampleSymbolFont",
                        "operator_index": 132,
                        "context_path": "ctx-1",
                    }
                ],
            },
        ),
        intelligence={
            "task_type": "font_text_fidelity",
            "confidence": "high",
            "suggested_action": "actualtext_candidate",
            "review_focus": [
                {
                    "page": 2,
                    "operator_index": 132,
                    "is_likely_decorative": True,
                }
            ],
            "actualtext_candidates": [
                {
                    "page": 2,
                    "operator_index": 132,
                    "font": "ExampleSymbolFont",
                    "proposed_actualtext": "►",
                    "confidence": "high",
                }
            ],
        },
    )

    assert selected is None


def test_select_auto_font_resolution_accepts_decorative_artifact_action(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(
        font_review,
        "inspect_context_font_target",
        lambda pdf_path, context_path: {
            "font_code": 1,
            "font_code_hex": "01",
            "font_base_name": "ExampleSymbolFont",
            "target_operator": "Tj",
        },
    )

    selected = select_auto_font_resolution(
        job=_job(tmp_path),
        task=_task(
            "font_text_fidelity",
            metadata={
                "font_rule_ids": ["ISO 14289-1:2014-7.21.7-1"],
                "font_review_targets": [
                    {
                        "page": 2,
                        "font": "ExampleSymbolFont",
                        "operator_index": 132,
                        "context_path": "ctx-1",
                    },
                    {
                        "page": 2,
                        "font": "ExampleSymbolFont",
                        "operator_index": 194,
                        "context_path": "ctx-2",
                    },
                ],
            },
        ),
        intelligence={
            "task_type": "font_text_fidelity",
            "confidence": "high",
            "suggested_action": "artifact_if_decorative",
            "review_focus": [
                {
                    "page": 2,
                    "operator_index": 132,
                    "is_likely_decorative": True,
                },
                {
                    "page": 2,
                    "operator_index": 194,
                    "is_likely_decorative": True,
                },
            ],
            "actualtext_candidates": [
                {
                    "page": 2,
                    "operator_index": 132,
                    "font": "ExampleSymbolFont",
                    "proposed_actualtext": "►",
                    "confidence": "high",
                },
                {
                    "page": 2,
                    "operator_index": 194,
                    "font": "ExampleSymbolFont",
                    "proposed_actualtext": "►",
                    "confidence": "high",
                },
            ],
        },
    )

    assert selected == {
        "resolution_type": "artifact",
        "font": "ExampleSymbolFont",
        "font_base_name": "ExampleSymbolFont",
        "font_code_hex": "01",
        "unicode_text": "►",
        "target_count": 2,
        "targets": [
            {"page_number": 2, "operator_index": 132, "context_path": "ctx-1"},
            {"page_number": 2, "operator_index": 194, "context_path": "ctx-2"},
        ],
    }


def test_select_auto_font_resolution_accepts_decorative_artifact_without_actualtext_candidates(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(
        font_review,
        "inspect_context_font_target",
        lambda pdf_path, context_path: {
            "font_code": 1,
            "font_code_hex": "01",
            "font_base_name": "ExampleSymbolFont",
            "target_operator": "Tj",
        },
    )

    selected = select_auto_font_resolution(
        job=_job(tmp_path),
        task=_task(
            "font_text_fidelity",
            metadata={
                "font_rule_ids": ["ISO 14289-1:2014-7.21.7-1"],
                "font_review_targets": [
                    {
                        "page": 2,
                        "font": "ExampleSymbolFont",
                        "operator_index": 132,
                        "context_path": "ctx-1",
                    }
                ],
            },
        ),
        intelligence={
            "task_type": "font_text_fidelity",
            "confidence": "high",
            "suggested_action": "artifact_if_decorative",
            "review_focus": [
                {
                    "page": 2,
                    "operator_index": 132,
                    "is_likely_decorative": True,
                }
            ],
            "actualtext_candidates": [],
        },
    )

    assert selected == {
        "resolution_type": "artifact",
        "font": "ExampleSymbolFont",
        "font_base_name": "ExampleSymbolFont",
        "font_code_hex": "01",
        "unicode_text": "",
        "target_count": 1,
        "targets": [
            {"page_number": 2, "operator_index": 132, "context_path": "ctx-1"},
        ],
    }


def test_select_auto_font_resolution_ignores_low_confidence_actualtext_candidates_for_artifact(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(
        font_review,
        "inspect_context_font_target",
        lambda pdf_path, context_path: {
            "font_code": 1,
            "font_code_hex": "01",
            "font_base_name": "ExampleSymbolFont",
            "target_operator": "Tj",
        },
    )

    selected = select_auto_font_resolution(
        job=_job(tmp_path),
        task=_task(
            "font_text_fidelity",
            metadata={
                "font_rule_ids": ["ISO 14289-1:2014-7.21.7-1"],
                "font_review_targets": [
                    {
                        "page": 2,
                        "font": "ExampleSymbolFont",
                        "operator_index": 132,
                        "context_path": "ctx-1",
                    },
                    {
                        "page": 2,
                        "font": "ExampleSymbolFont",
                        "operator_index": 194,
                        "context_path": "ctx-2",
                    },
                ],
            },
        ),
        intelligence={
            "task_type": "font_text_fidelity",
            "confidence": "high",
            "suggested_action": "artifact_if_decorative",
            "review_focus": [
                {
                    "page": 2,
                    "operator_index": 132,
                    "is_likely_decorative": True,
                },
                {
                    "page": 2,
                    "operator_index": 194,
                    "is_likely_decorative": True,
                },
            ],
            "actualtext_candidates": [
                {
                    "page": 2,
                    "operator_index": 132,
                    "font": "ExampleSymbolFont",
                    "proposed_actualtext": "►",
                    "confidence": "medium",
                },
                {
                    "page": 2,
                    "operator_index": 194,
                    "font": "ExampleSymbolFont",
                    "proposed_actualtext": "►",
                    "confidence": "medium",
                },
            ],
        },
    )

    assert selected is not None
    assert selected["resolution_type"] == "artifact"
    assert selected["unicode_text"] == ""


def test_select_auto_font_resolution_uses_visible_hint_for_artifact_fallback(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(
        font_review,
        "inspect_context_font_target",
        lambda pdf_path, context_path: {
            "font_code": 1,
            "font_code_hex": "01",
            "font_base_name": "ExampleSymbolFont",
            "target_operator": "Tj",
        },
    )

    selected = select_auto_font_resolution(
        job=_job(tmp_path),
        task=_task(
            "font_text_fidelity",
            metadata={
                "font_rule_ids": ["ISO 14289-1:2014-7.21.7-1"],
                "font_review_targets": [
                    {
                        "page": 2,
                        "font": "ExampleSymbolFont",
                        "operator_index": 132,
                        "context_path": "ctx-1",
                    }
                ],
            },
        ),
        intelligence={
            "task_type": "font_text_fidelity",
            "confidence": "high",
            "suggested_action": "artifact_if_decorative",
            "review_focus": [
                {
                    "page": 2,
                    "operator_index": 132,
                    "is_likely_decorative": True,
                    "visible_text_hypothesis": "right-pointing triangle",
                }
            ],
            "actualtext_candidates": [
                {
                    "page": 2,
                    "operator_index": 132,
                    "font": "ExampleSymbolFont",
                    "proposed_actualtext": "",
                    "confidence": "high",
                }
            ],
        },
    )

    assert selected is not None
    assert selected["resolution_type"] == "artifact"
    assert selected["unicode_text"] == "►"
