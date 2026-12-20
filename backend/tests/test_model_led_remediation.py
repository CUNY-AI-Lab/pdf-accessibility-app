"""Unit and integration tests for the model-led PDF remediation harness."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pikepdf
import pytest

from app.config import Settings
from app.services.figure_state import FigureStatus
from app.services.llm_client import ModelAccessRefused
from app.services.model_led_remediation import (
    HarnessSession,
    _compact_coordinator_messages,
    _count_images,
    remediate_with_harness,
    select_worker_batches,
)


def _settings(**overrides: Any) -> Settings:
    return Settings(llm_api_key="test-key", **overrides)


def _make_blank_pdf(path: Path, pages: int = 1) -> Path:
    pdf = pikepdf.Pdf.new()
    for _ in range(pages):
        pdf.add_blank_page(page_size=(612, 792))
    pdf.save(path)
    pdf.close()
    return path


def _sample_structure(page_count: int = 1) -> dict[str, Any]:
    return {
        "page_count": page_count,
        "title": "untitled.pdf",
        "language": "en",
        "elements": [
            {
                "type": "heading",
                "level": 2,
                "text": "Main Title",
                "page": 0,
                "bbox": {"l": 50.0, "b": 700.0, "r": 300.0, "t": 740.0},
            },
            {
                "type": "paragraph",
                "text": "Section One. Body text follows immediately here.",
                "page": 0,
                "bbox": {"l": 50.0, "b": 600.0, "r": 500.0, "t": 680.0},
            },
            {
                "type": "figure",
                "text": "",
                "page": 0,
                "bbox": {"l": 50.0, "b": 400.0, "r": 250.0, "t": 550.0},
            },
            {
                "type": "table",
                "text": "",
                "page": 0,
                "bbox": {"l": 50.0, "b": 200.0, "r": 500.0, "t": 350.0},
                "num_rows": 2,
                "num_cols": 2,
                "cells": [
                    {"row": 0, "col": 0, "text": "Name", "column_header": False, "row_header": False},
                    {"row": 0, "col": 1, "text": "Score", "column_header": False, "row_header": False},
                    {"row": 1, "col": 0, "text": "Alice", "column_header": False, "row_header": False},
                    {"row": 1, "col": 1, "text": "98", "column_header": False, "row_header": False},
                ],
            },
        ],
    }


def test_reorder_enforces_exact_permutation(tmp_path: Path) -> None:
    pdf_path = _make_blank_pdf(tmp_path / "doc.pdf")
    session = HarnessSession(pdf_path, _sample_structure(), "doc.pdf", _settings())

    bad = session.handle_reorder_page(0, [0, 1, 2])
    assert bad["ok"] is False

    dup = session.handle_reorder_page(0, [0, 0, 1, 2])
    assert dup["ok"] is False

    good = session.handle_reorder_page(0, [1, 0, 3, 2])
    assert good["ok"] is True
    assert [eid for eid, _ in session.page_elements(0)] == [1, 0, 3, 2]


@pytest.mark.asyncio
async def test_split_and_merge_elements(tmp_path: Path) -> None:
    pdf_path = _make_blank_pdf(tmp_path / "doc.pdf")
    session = HarnessSession(pdf_path, _sample_structure(), "doc.pdf", _settings())

    res = await session.handle_split_element(
        1, "Body text follows", first_type="heading", second_type="paragraph", first_level=2
    )
    assert res["ok"] is True
    assert res["first"]["text"] == "Section One."
    assert res["second"]["text"] == "Body text follows immediately here."
    second_id = res["second"]["id"]

    # Now merge them back
    merged = session.handle_merge_elements([1, second_id], new_type="paragraph")
    assert merged["ok"] is True
    assert merged["merged_id"] == 1
    assert all(e["_id"] != second_id for e in session.elements)


def test_table_bookmark_bulk_and_checkpoint_tools(tmp_path: Path) -> None:
    pdf_path = _make_blank_pdf(tmp_path / "doc.pdf", pages=2)
    struct = _sample_structure(page_count=2)
    struct["elements"].append(
        {"type": "paragraph", "text": "Running Header", "page": 0, "bbox": {"l": 0, "b": 760, "r": 100, "t": 780}}
    )
    struct["elements"].append(
        {"type": "paragraph", "text": "Running Header", "page": 1, "bbox": {"l": 0, "b": 760, "r": 100, "t": 780}}
    )
    session = HarnessSession(pdf_path, struct, "doc.pdf", _settings())

    # Table headers
    t_res = session.handle_update_table(3, header_rows=1, header_cols=0, caption="Results")
    assert t_res["ok"] is True
    cells = session._by_id()[3]["cells"]
    assert cells[0]["column_header"] is True and cells[0]["is_header"] is True
    assert cells[2]["column_header"] is False and cells[2]["is_header"] is False
    assert session._by_id()[3]["caption"] == "Results"

    # Bookmarks
    bm = session.handle_set_bookmark_plan(
        [
            {"title": "Cover", "page": 0, "level": 1},
            {"title": "Out of range", "page": 99, "level": 2},
        ]
    )
    assert bm["count"] == 1

    # Checkpoint + bulk update + revert
    session.handle_save_checkpoint("before-bulk")
    bulk = session.handle_bulk_update({"text_exact": "Running Header"}, {"type": "artifact"})
    assert bulk["matched_count"] == 2
    assert all(e["type"] == "artifact" for e in session.elements if e.get("text") == "Running Header")

    rev = session.handle_revert_checkpoint()
    assert rev["ok"] is True
    assert all(e["type"] == "paragraph" for e in session.elements if e.get("text") == "Running Header")


def test_finish_gates_and_compaction(tmp_path: Path) -> None:
    pdf_path = _make_blank_pdf(tmp_path / "doc.pdf")
    session = HarnessSession(pdf_path, _sample_structure(), "doc.pdf", _settings())

    # Unverified -> rejected
    assert session.check_finish_gates()

    # Simulate dirty / failing sensors
    session.dirty_since_verify = False
    session.last_verify = {
        "verapdf": {"non_font_failed_checks": 2},
        "visual_fidelity": {"zero_diff": False, "diff_pages": [0]},
        "screen_reader": {"skipped_heading_levels": ["H1->H3"], "undescribed_figures": 1},
    }
    blockers = session.check_finish_gates()
    assert len(blockers) == 4

    # Clean sensors -> passes
    session.last_verify = {
        "verapdf": {"non_font_failed_checks": 0},
        "visual_fidelity": {"zero_diff": True, "diff_pages": []},
        "screen_reader": {"skipped_heading_levels": [], "undescribed_figures": 0},
    }
    assert session.check_finish_gates() == []

    # Compaction resets image count
    msgs = [
        {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:..."}}] * 18}
    ]
    assert _count_images(msgs) == 18
    compacted = _compact_coordinator_messages(session, "compact")
    assert _count_images(compacted) == 0


def test_select_worker_batches_for_multipage(tmp_path: Path) -> None:
    pdf_path = _make_blank_pdf(tmp_path / "long.pdf", pages=6)
    struct = _sample_structure(page_count=6)
    for p in range(1, 6):
        struct["elements"].append(
            {"type": "figure", "text": "", "page": p, "bbox": {"l": 10, "b": 10, "r": 100, "t": 100}}
        )
    session = HarnessSession(pdf_path, struct, "long.pdf", _settings())
    batches = select_worker_batches(session)
    assert batches == [[0, 1, 2, 3], [4, 5]]


@pytest.mark.asyncio
async def test_remediate_with_harness_critic_revise_and_approve(tmp_path: Path) -> None:
    pdf_path = _make_blank_pdf(tmp_path / "doc.pdf")
    settings = _settings(use_model_led_harness=True, llm_harness_critic_enabled=True)

    # Sequence of mocked LLM responses:
    # 1. Coordinator updates metadata + heading + figure alt text
    # 2. Coordinator calls compile_and_verify
    # 3. Coordinator calls finish
    # 4. Critic #1 returns revise
    # 5. Coordinator revision calls compile_and_verify
    # 6. Coordinator revision calls finish
    # 7. Critic #2 returns approve
    responses = [
        {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "tc1",
                                "type": "function",
                                "function": {
                                    "name": "set_document_metadata",
                                    "arguments": json.dumps({"title": "Clean Report", "language": "en"}),
                                },
                            },
                            {
                                "id": "tc2",
                                "type": "function",
                                "function": {
                                    "name": "update_elements",
                                    "arguments": json.dumps(
                                        {
                                            "edits": [
                                                {"id": 0, "type": "heading", "level": 1},
                                                {"id": 2, "alt_text": "Bar chart of enrollment"},
                                            ]
                                        }
                                    ),
                                },
                            },
                        ],
                    }
                }
            ]
        },
        {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {"id": "tc3", "type": "function", "function": {"name": "compile_and_verify", "arguments": "{}"}}
                        ],
                    }
                }
            ]
        },
        {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "tc4",
                                "type": "function",
                                "function": {"name": "finish", "arguments": json.dumps({"summary": "Done v1"})},
                            }
                        ],
                    }
                }
            ]
        },
        {"choices": [{"message": {"role": "assistant", "content": json.dumps({"verdict": "revise", "issues": ["Refine title"]})}}]},
        {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "tc5",
                                "type": "function",
                                "function": {
                                    "name": "set_document_metadata",
                                    "arguments": json.dumps({"title": "Annual Enrollment Report"}),
                                },
                            },
                            {"id": "tc6", "type": "function", "function": {"name": "compile_and_verify", "arguments": "{}"}},
                        ],
                    }
                }
            ]
        },
        {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "tc7",
                                "type": "function",
                                "function": {"name": "finish", "arguments": json.dumps({"summary": "Fixed title"})},
                            }
                        ],
                    }
                }
            ]
        },
        {"choices": [{"message": {"role": "assistant", "content": json.dumps({"verdict": "approve", "issues": []})}}]},
    ]

    mock_client = AsyncMock()
    mock_client.chat_completion = AsyncMock(side_effect=responses)

    fake_verify = {
        "ok": True,
        "verapdf": {"compliant": True, "non_font_failed_checks": 0, "failed_rules": []},
        "visual_fidelity": {"zero_diff": True, "checked_pages": [0], "diff_pages": []},
        "screen_reader": {"skipped_heading_levels": [], "undescribed_figures": 0, "headings": [], "figures": []},
    }

    async def _fake_compile(self: HarnessSession) -> dict[str, Any]:
        self.last_verify = fake_verify
        self.dirty_since_verify = False
        return fake_verify

    with patch.object(HarnessSession, "handle_compile_and_verify", _fake_compile):
        result = await remediate_with_harness(
            pdf_path, _sample_structure(), "doc.pdf", settings, llm_client=mock_client
        )

    assert result.structure_json["title"] == "Annual Enrollment Report"
    assert all("_id" not in e for e in result.structure_json["elements"])
    assert len(result.alt_texts) == 1
    assert result.alt_texts[0].status == FigureStatus.DESCRIPTION
    assert result.alt_texts[0].generated_text == "Bar chart of enrollment"
    assert [c["verdict"] for c in result.audit["critic_history"]] == ["revise", "approve"]


@pytest.mark.asyncio
async def test_remediate_with_harness_propagates_model_access_refused(tmp_path: Path) -> None:
    pdf_path = _make_blank_pdf(tmp_path / "doc.pdf")
    mock_client = AsyncMock()
    mock_client.chat_completion = AsyncMock(
        side_effect=ModelAccessRefused(401, "unauthorized", "bad token")
    )
    with pytest.raises(ModelAccessRefused):
        await remediate_with_harness(
            pdf_path, _sample_structure(), "doc.pdf", _settings(), llm_client=mock_client
        )
