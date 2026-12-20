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
    pdf_path = _make_blank_pdf(tmp_path / "long.pdf", pages=8)
    struct = _sample_structure(page_count=8)
    for p in range(1, 8):
        struct["elements"].append(
            {"type": "figure", "text": "", "page": p, "bbox": {"l": 10, "b": 10, "r": 100, "t": 100}}
        )
    session = HarnessSession(pdf_path, struct, "long.pdf", _settings())
    assert select_worker_batches(session) == [[0, 1, 2, 3, 4, 5], [6, 7]]
    assert select_worker_batches(session, batch_size=4) == [[0, 1, 2, 3], [4, 5, 6, 7]]


@pytest.mark.asyncio
async def test_shared_model_rpm_pacer_spaces_requests_across_jobs() -> None:
    import asyncio

    from app.services.llm_client import _pacer_for, reset_model_pacers

    reset_model_pacers()
    p1 = _pacer_for("https://gw.example/v1", "deepseek-v4.1-flash-1214")
    p2 = _pacer_for("https://gw.example/v1", "deepseek-v4.1-flash-1214")
    p_other = _pacer_for("https://gw.example/v1", "inkling-2-small")
    assert p1 is p2
    assert p1 is not p_other

    # Pausing p1 blocks p2 on the same model
    p1.pause(0.05)
    t0 = asyncio.get_running_loop().time()
    await p2.acquire(18)
    elapsed = asyncio.get_running_loop().time() - t0
    assert elapsed >= 0.04
    reset_model_pacers()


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


def test_annotations_page_labels_and_layout_table_tools(tmp_path: Path) -> None:
    from app.pipeline.tagger import _apply_harness_pdf_overrides

    pdf_path = tmp_path / "annotated.pdf"
    pdf = pikepdf.Pdf.new()
    pdf.add_blank_page(page_size=(612, 792))
    pdf.add_blank_page(page_size=(612, 792))
    link = pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name("/Annot"),
            Subtype=pikepdf.Name("/Link"),
            Rect=pikepdf.Array([10, 10, 100, 30]),
            A=pikepdf.Dictionary(S=pikepdf.Name("/URI"), URI=pikepdf.String("https://cuny.edu")),
        )
    )
    widget = pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name("/Annot"),
            Subtype=pikepdf.Name("/Widget"),
            FT=pikepdf.Name("/Tx"),
            T=pikepdf.String("student_name"),
            Rect=pikepdf.Array([10, 50, 200, 70]),
        )
    )
    pdf.pages[0]["/Annots"] = pikepdf.Array([link, widget])
    pdf.save(pdf_path)
    pdf.close()

    session = HarnessSession(pdf_path, _sample_structure(page_count=2), "annotated.pdf", _settings())

    inspected = session.handle_inspect_annotations(0)
    assert inspected["ok"] is True
    assert len(inspected["links"]) == 1 and inspected["links"][0]["uri"] == "https://cuny.edu"
    assert len(inspected["widgets"]) == 1 and inspected["widgets"][0]["field_name"] == "student_name"

    assert session.handle_set_link_labels([{"page": 0, "index": 0, "label": "CUNY Homepage"}])["updated"] == 1
    assert session.handle_set_form_field_labels([{"page": 0, "index": 0, "tooltip": "Student full name"}])["updated"] == 1
    assert session.handle_set_page_labels(
        [
            {"start_page": 0, "style": "roman_lower", "start_num": 1},
            {"start_page": 1, "style": "decimal", "start_num": 10},
        ]
    )["ranges_count"] == 2

    # Layout table flag clears headers and emits reclassify_region
    lt = session.handle_update_table(3, is_layout_table=True)
    assert lt["is_layout_table"] is True
    assert session._by_id()[3]["table_llm_decisions"][0]["suggested_action"] == "reclassify_region"

    # Verify tagger compiler writes /PageLabels, /Contents, and /TU onto the real PDF
    clean_structure, _, _ = session.export_clean_plan()
    with pikepdf.open(pdf_path) as out_pdf:
        _apply_harness_pdf_overrides(out_pdf, clean_structure)
        assert "/PageLabels" in out_pdf.Root
        nums = list(out_pdf.Root["/PageLabels"]["/Nums"])
        assert nums[0] == 0 and str(nums[1]["/S"]) == "/r"
        assert nums[2] == 1 and str(nums[3]["/S"]) == "/D" and int(nums[3]["/St"]) == 10
        annots = out_pdf.pages[0]["/Annots"]
        assert str(annots[0]["/Contents"]) == "CUNY Homepage"
        assert str(annots[1]["/TU"]) == "Student full name"


def test_inspect_bookmarks_actual_text_lang_and_page_reading_preview(tmp_path: Path) -> None:
    pdf_path = tmp_path / "outlined.pdf"
    pdf = pikepdf.Pdf.new()
    pdf.add_blank_page(page_size=(612, 792))
    pdf.add_blank_page(page_size=(612, 792))
    with pdf.open_outline() as outline:
        outline.root.append(pikepdf.OutlineItem("Cover", 0))
        outline.root.append(pikepdf.OutlineItem("Chapter 1", 1))
    pdf.save(pdf_path)
    pdf.close()

    session = HarnessSession(pdf_path, _sample_structure(page_count=2), "outlined.pdf", _settings())
    bm = session.handle_inspect_bookmarks()
    assert bm["ok"] is True and bm["count"] == 2
    assert bm["entries"][0] == {"title": "Cover", "page": 0, "level": 1, "broken_destination": False}
    assert bm["entries"][1]["page"] == 1

    # Update actual_text, lang, and figure alt_text, then preview linear reading
    upd = session.handle_update_elements(
        [
            {"id": 0, "type": "heading", "level": 1, "actual_text": "Spoken Title", "lang": "fr"},
            {"id": 2, "alt_text": "Diagram of cell"},
        ]
    )
    assert upd["ok"] is True
    preview = session.handle_preview_page_reading(0)
    assert preview["ok"] is True
    assert preview["speech_outline"][0] == "[0] H1 [lang=fr]: Spoken Title"
    assert any("Figure: Diagram of cell" in line for line in preview["speech_outline"])
