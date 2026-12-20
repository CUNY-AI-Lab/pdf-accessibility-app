"""The model-led loop: fixers change the plan, two reviewers check the real file.

Models are scripted here; tagging, veraPDF's stand-in and reading back are real.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pikepdf
import pytest

from app.config import Settings
from app.pipeline.validator import ValidationResult
from app.services import model_led_plan
from app.services.figure_state import FigureStatus
from app.services.llm_client import ModelAccessRefused
from app.services.model_led_plan import RemediationPlan
from app.services.model_led_remediation import remediate_with_harness
from app.services.model_led_review import (
    Problem,
    is_false_alarm,
    merge_problems,
    parse_problems,
)
from app.services.model_led_tools import ToolError, run_tool
from app.services.unspoken_text import UnspokenLine

TITLE, BODY, NOTICE = (
    "Harbor Survey Report",
    "The survey counted forty boats in the harbor.",
    "Contact the library for permission to reuse.",
)


def _settings(**overrides: Any) -> Settings:
    return Settings(llm_api_key="test-key", **overrides)


def _pdf(path: Path, pages: list[list[tuple[str, int, int]]], *, shapes: str = "") -> Path:
    """Pages of text lines, each (text, size, height on the page)."""
    pdf = pikepdf.Pdf.new()
    for lines in pages:
        page = pdf.add_blank_page(page_size=(612, 792))
        page.Resources = pikepdf.Dictionary(
            Font=pikepdf.Dictionary(
                F1=pikepdf.Dictionary(
                    Type=pikepdf.Name.Font,
                    Subtype=pikepdf.Name.Type1,
                    BaseFont=pikepdf.Name.Helvetica,
                    Encoding=pikepdf.Name.WinAnsiEncoding,
                )
            )
        )
        drawn = "".join(f"BT /F1 {size} Tf 72 {y} Td ({text}) Tj ET\n" for text, size, y in lines)
        page.Contents = pdf.make_stream((drawn + shapes).encode())
    pdf.save(path)
    return path


def _element(kind: str, text: str, y: int, *, page: int = 0, size: int = 12, **more: Any) -> dict[str, Any]:
    return {
        "type": kind,
        "text": text,
        "page": page,
        "bbox": {"l": 70.0, "b": y - 4.0, "r": 500.0, "t": y + size + 0.0},
        **more,
    }


def _structure(elements: list[dict[str, Any]], pages: int = 1) -> dict[str, Any]:
    return {"page_count": pages, "title": "draft.pdf", "language": "en", "elements": elements}


def _report(tmp_path: Path) -> tuple[Path, dict[str, Any]]:
    """A one-page report. A layout step called its notice a page footer."""
    path = _pdf(tmp_path / "report.pdf", [[(TITLE, 24, 700), (BODY, 12, 600), (NOTICE, 12, 400)]])
    return path, _structure(
        [
            _element("heading", TITLE, 700, size=24, level=1),
            _element("paragraph", BODY, 600),
            _element("artifact", NOTICE, 400, artifact_type="page_footer"),
        ]
    )


@pytest.fixture(autouse=True)
def _standard_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """veraPDF's own behavior is tested elsewhere; here it finds nothing."""

    async def passes(**_: Any) -> ValidationResult:
        return ValidationResult(compliant=True, violations=[], raw_report={})

    monkeypatch.setattr(model_led_plan, "validate_pdf", passes)


def _say(text: str) -> dict[str, Any]:
    return {"choices": [{"message": {"role": "assistant", "content": text}}]}


def _call(*calls: tuple[str, dict[str, Any]]) -> dict[str, Any]:
    return {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": f"call{i}",
                            "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args)},
                        }
                        for i, (name, args) in enumerate(calls)
                    ],
                }
            }
        ]
    }


def _found(*problems: dict[str, Any]) -> dict[str, Any]:
    return _say(json.dumps({"problems": list(problems)}))


def _shown(messages: list[dict[str, Any]]) -> str:
    """Everything a model was sent as words."""
    parts = []
    for message in messages:
        content = message.get("content")
        if isinstance(content, str):
            parts.append(content)
        for block in content if isinstance(content, list) else []:
            if block.get("type") == "text":
                parts.append(block["text"])
    return "\n".join(parts)


class Model:
    """A model whose answer is worked out from what it was sent."""

    def __init__(self, name: str, answer: Callable[[str], dict[str, Any]]):
        self.model = name
        self.answer = answer
        self.sent: list[str] = []

    async def chat_completion(self, messages: list[dict[str, Any]], **_: Any) -> dict[str, Any]:
        self.sent.append(_shown(messages))
        return self.answer(self.sent[-1])

    async def close(self) -> None: ...


def _is_document_review(text: str) -> bool:
    return "Heading outline:" in text


def _is_arbiter(text: str) -> bool:
    return "The reported problem" in text


def _content_with(name: str, problem: dict[str, Any], while_spoken: str) -> Model:
    """A reviewer that reports one problem for as long as the page says something."""

    def answer(text: str) -> dict[str, Any]:
        if _is_arbiter(text):
            return _say(json.dumps({"real": True, "why": "a listener would miss it"}))
        if _is_document_review(text) or while_spoken not in text:
            return _found()
        return _found(problem)

    return Model(name, answer)


def _happy(name: str) -> Model:
    return Model(name, lambda text: _found())


async def _run(path: Path, structure: dict[str, Any], fixer: Model, reviewers: list[Model], **settings: Any) -> Any:
    return await remediate_with_harness(
        path,
        structure,
        path.name,
        _settings(**settings),
        llm_client=fixer,  # type: ignore[arg-type]
        review_clients=reviewers,  # type: ignore[arg-type]
    )


def _script(*replies: dict[str, Any]) -> Callable[[str], dict[str, Any]]:
    """These replies in order, and then nothing more to do."""
    queue = list(replies)
    return lambda text: queue.pop(0) if queue else _say("Nothing more to do.")


# The plan and its tools


async def _compiled(path: Path, structure: dict[str, Any], **more: Any) -> RemediationPlan:
    plan = RemediationPlan(path, structure, path.name, _settings(), **more)
    await plan.handle_compile_and_verify(adopt=True)
    return plan


async def test_hidden_text_is_reported_until_it_is_spoken(tmp_path: Path) -> None:
    plan = await _compiled(*_report(tmp_path))
    [problem] = plan.found_by_checks()
    assert (problem.kind, problem.quote) == ("missing_text", NOTICE)

    [line] = plan.undecided_lines()
    assert plan.handle_speak_text([line], "paragraph")["ok"]
    assert not plan.found_by_checks()
    await plan.handle_compile_and_verify()

    assert not plan.found_by_checks()
    assert plan.reading(0).index(BODY) < plan.reading(0).index(NOTICE)


async def test_text_kept_silent_needs_a_reason_that_reviewers_see(tmp_path: Path) -> None:
    plan = await _compiled(*_report(tmp_path))
    [line] = plan.undecided_lines()

    assert not plan.handle_keep_silent([line], "decoration")["ok"]
    assert plan.handle_keep_silent([line], "This repeats the notice on the cover.")["ok"]

    assert not plan.found_by_checks()
    assert "This repeats the notice on the cover." in plan.silent_note(0)


async def test_words_drawn_as_shapes_can_be_spoken(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "shapes.pdf", [[(BODY, 12, 600)]], shapes="300 100 80 20 re f\n")
    plan = await _compiled(path, _structure([_element("paragraph", BODY, 600)]))
    over_the_shape = [480, 840, 640, 880]

    assert not plan.handle_add_picture(0, [0, 0, 100, 100], "Nothing is here")["ok"]
    assert plan.handle_add_picture(0, over_the_shape, "Office hours: Monday")["ok"]
    assert not plan.handle_add_picture(0, over_the_shape, "The same thing again")["ok"]
    await plan.handle_compile_and_verify()

    assert "Office hours: Monday" in plan.reading(0)


async def test_each_picture_keeps_its_own_description(tmp_path: Path) -> None:
    path = _pdf(
        tmp_path / "pictures.pdf", [[(BODY, 12, 700)]], shapes="80 500 90 90 re f\n80 300 90 90 re f\n"
    )
    boxes = [{"l": 78.0, "b": b, "r": 172.0, "t": b + 94.0} for b in (498.0, 298.0)]
    plan = await _compiled(
        path,
        _structure(
            [
                _element("paragraph", BODY, 700),
                {"type": "figure", "text": "", "page": 0, "bbox": boxes[0], "figure_index": 4},
                {"type": "figure", "text": "", "page": 0, "bbox": boxes[1], "figure_index": 7},
            ]
        ),
        existing_alt_texts=[
            {"figure_index": 4, "text": "The upper square", "status": "approved"},
            {"figure_index": 7, "text": "The lower square", "status": "approved"},
        ],
    )
    text, upper, lower = [eid for eid, _ in plan.page_elements(0)]
    plan.handle_reorder_page(0, [lower, upper, text])
    plan.handle_update_elements([{"id": upper, "decorative": True}])
    _, _, results = plan.export_clean_plan()

    assert {r.figure_index: (r.status, r.generated_text) for r in results} == {
        7: (FigureStatus.DESCRIPTION, "The lower square"),
        4: (FigureStatus.DECORATIVE, ""),
    }
    await plan.handle_compile_and_verify()
    assert "The lower square" in plan.reading(0) and "The upper square" not in plan.reading(0)


async def test_the_fixers_order_title_and_levels_are_final(tmp_path: Path) -> None:
    path, structure = _report(tmp_path)
    plan = await _compiled(path, structure)
    title, body, notice = [eid for eid, _ in plan.page_elements(0)]
    # Drawn and laid out the other way round, which the tagger's own vote would follow.
    plan.handle_reorder_page(0, [body, title, notice])
    plan.handle_set_metadata("What the Harbor Holds", "en")
    await plan.handle_compile_and_verify()

    assert plan.reading(0).index(BODY) < plan.reading(0).index(TITLE)
    out, _, _ = plan.export_clean_plan()
    assert out["title_decided"] == "What the Harbor Holds"


async def test_an_order_that_leaves_an_element_out_keeps_it_in_place(tmp_path: Path) -> None:
    plan = await _compiled(*_report(tmp_path))
    title, body, notice = [eid for eid, _ in plan.page_elements(0)]

    assert plan.handle_reorder_page(0, [body, title])["order"] == [body, notice, title]
    assert not plan.handle_reorder_page(0, [99])["ok"]


async def test_split_then_merge(tmp_path: Path) -> None:
    joined = "Findings The survey counted forty boats."
    path = _pdf(tmp_path / "joined.pdf", [[(joined, 12, 600)]])
    plan = await _compiled(path, _structure([_element("paragraph", joined, 600)]))
    [(only, _)] = plan.page_elements(0)

    split = await plan.handle_split_element(only, "The survey", "heading", "paragraph", 2)
    await plan.handle_compile_and_verify()
    assert [h["text"] for h in plan.outline()] == ["Findings"]

    merged = plan.handle_merge_elements([split["first"]["id"], split["second"]["id"]], "paragraph")
    assert merged["ok"]
    await plan.handle_compile_and_verify()
    assert plan.outline() == []
    assert joined in plan.reading(0)


async def test_restoring_a_page_leaves_the_others_alone(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "two.pdf", [[(TITLE, 24, 700), (BODY, 12, 600)], [(NOTICE, 12, 600)]])
    plan = await _compiled(
        path,
        _structure(
            [
                _element("heading", TITLE, 700, size=24, level=1),
                _element("paragraph", BODY, 600),
                _element("paragraph", NOTICE, 600, page=1),
            ],
            pages=2,
        ),
    )
    before = plan.page_snapshot(0)
    unchanged = plan.plan_digest([0])
    title, body = [eid for eid, _ in plan.page_elements(0)]
    [(notice, _)] = plan.page_elements(1)
    plan.handle_merge_elements([title, body])
    plan.handle_update_elements([{"id": notice, "type": "note"}])
    assert plan.plan_digest([0]) != unchanged

    plan.restore_page(0, before)
    assert plan.plan_digest([0]) == unchanged
    assert plan.page_elements(1)[0][1]["type"] == "note"


async def test_a_fixer_cannot_touch_another_fixers_page(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "two.pdf", [[(BODY, 12, 600)], [(NOTICE, 12, 600)]])
    plan = await _compiled(
        path,
        _structure([_element("paragraph", BODY, 600), _element("paragraph", NOTICE, 600, page=1)], pages=2),
    )
    [(other, _)] = plan.page_elements(1)
    with pytest.raises(ToolError):
        await run_tool(plan, "update_elements", {"edits": [{"id": other, "type": "note"}]}, pages=[0])


async def test_header_cells_and_layout_tables(tmp_path: Path) -> None:
    rows = [("Name", 72, 700), ("Score", 272, 700), ("Alice", 72, 680), ("98", 272, 680)]
    pdf_path = tmp_path / "table.pdf"
    _pdf(pdf_path, [[]])
    with pikepdf.open(pdf_path, allow_overwriting_input=True) as pdf:
        drawn = "".join(f"BT /F1 12 Tf {x} {y} Td ({text}) Tj ET\n" for text, x, y in rows)
        pdf.pages[0].Contents = pdf.make_stream(drawn.encode())
        pdf.save(pdf_path)
    cells = [
        {
            "row": i // 2,
            "col": i % 2,
            "text": text,
            "bbox": {"l": x - 2.0, "b": y - 4.0, "r": x + 60.0, "t": y + 12.0},
        }
        for i, (text, x, y) in enumerate(rows)
    ]
    table = {
        "type": "table",
        "page": 0,
        "bbox": {"l": 70.0, "b": 676.0, "r": 340.0, "t": 712.0},
        "num_rows": 2,
        "num_cols": 2,
        "cells": cells,
    }
    plan = await _compiled(pdf_path, _structure([table]))
    [(table_id, _)] = plan.page_elements(0)

    assert plan.handle_update_table(table_id, header_rows=1)["ok"]
    await plan.handle_compile_and_verify()
    assert "<th" in plan.reading(0) and "Alice" in plan.reading(0)

    assert plan.handle_update_table(table_id, is_layout_table=True)["ok"]
    await plan.handle_compile_and_verify()
    assert "<th" not in plan.reading(0) and "Alice" in plan.reading(0)


async def test_labels_reach_the_link_and_field_they_were_written_for(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "form.pdf", [[(BODY, 12, 600)]])
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        link = pikepdf.Dictionary(
            Type=pikepdf.Name.Annot,
            Subtype=pikepdf.Name.Link,
            Rect=[72, 596, 200, 612],
            A=pikepdf.Dictionary(S=pikepdf.Name.URI, URI=pikepdf.String("https://example.edu/boats")),
        )
        fields = [
            pikepdf.Dictionary(
                Type=pikepdf.Name.Annot,
                Subtype=pikepdf.Name.Widget,
                FT=pikepdf.Name.Tx,
                T=pikepdf.String(name),
                Rect=[72, y, 200, y + 16],
            )
            for name, y in (("first", 500), ("second", 450))
        ]
        annots = [pdf.make_indirect(a) for a in (link, *fields)]
        pdf.pages[0].Annots = pikepdf.Array(annots)
        pdf.Root.AcroForm = pdf.make_indirect(pikepdf.Dictionary(Fields=pikepdf.Array(annots[1:])))
        pdf.save(path)
    plan = await _compiled(path, _structure([_element("paragraph", BODY, 600)]))
    assert [link["target"] for link in plan.annotations[0]["links"]] == ["https://example.edu/boats"]

    assert plan.handle_set_link_labels([{"page": 0, "index": 0, "label": "Boat counts"}])["ok"]
    assert plan.handle_set_form_field_labels([{"page": 0, "index": 1, "tooltip": "Boat name"}])["ok"]
    assert not plan.handle_set_form_field_labels([{"page": 0, "index": 9, "tooltip": "None"}])["ok"]
    await plan.handle_compile_and_verify()

    assert plan.annotations[0]["links"][0]["label"] == "Boat counts"
    assert plan.annotations[0]["fields"][1]["label"] == "Boat name"
    assert plan.annotations[0]["fields"][0]["label"] != "Boat name"


# What reviewers say


def _problem(**more: Any) -> Problem:
    return Problem(
        **{"page": 0, "kind": "missing_text", "quote": NOTICE, "problem": "Never spoken", "fix": "", **more}
    )


def test_an_answer_that_cannot_be_read_is_not_a_pass() -> None:
    assert parse_problems("Looks good to me!", pages=[0], model="a") is None
    assert parse_problems('{"verdict": "approve"}', pages=[0], model="a") is None
    assert parse_problems('{"problems": ["order"]}', pages=[0], model="a") is None
    assert parse_problems('Here: {"problems": []}', pages=[0], model="a") == []


def test_a_claim_the_file_disproves_is_dropped() -> None:
    page_number = UnspokenLine(0, "Page 12", {}, "page_number")
    assert is_false_alarm(_problem(), f"# {TITLE}\n{NOTICE}", [])
    assert is_false_alarm(_problem(quote="Page 12"), BODY, [page_number])
    assert not is_false_alarm(_problem(), BODY, [page_number])
    # Being spoken says nothing about where, or as what.
    assert not is_false_alarm(_problem(kind="order"), NOTICE, [])


def test_two_reviewers_on_the_same_words_are_one_problem() -> None:
    merged = merge_problems(
        [
            _problem(models={"a"}),
            _problem(models={"b"}, quote=f"{NOTICE} Thank you."),
            _problem(models={"b"}, page=1),
        ]
    )
    assert [p.models for p in merged] == [{"a", "b"}, {"b"}]


# The loop


async def test_a_problem_goes_back_until_the_page_passes(tmp_path: Path) -> None:
    path, structure = _report(tmp_path)
    structure["elements"].pop()  # the notice is not in question here
    path = _pdf(path, [[(TITLE, 24, 700), (BODY, 12, 600)]])
    problem = {"page": 1, "kind": "heading", "quote": BODY, "problem": "Should be a heading"}

    def review(text: str) -> dict[str, Any]:
        if _is_arbiter(text):
            return _say('{"real": true, "why": "it is one"}')
        return _found() if _is_document_review(text) or f"## {BODY}" in text else _found(problem)

    fixer = Model(
        "fixer",
        _script(
            _say("The page looks right."),
            _call(("update_elements", {"edits": [{"id": 1, "type": "note"}]})),
            _say("Made it a note."),
            _call(("update_elements", {"edits": [{"id": 1, "type": "heading", "level": 2}]})),
            _say("Made it a heading."),
        ),
    )
    result = await _run(path, structure, fixer, [Model("a", review), _happy("b")])

    assert result.audit["review"] == "passed"
    assert result.audit["rounds"] == 2
    assert [e["type"] for e in result.structure_json["elements"]] == ["heading", "heading"]
    # The second fixer is told what the first one tried.
    assert "Made it a note." in fixer.sent[-1]


async def test_a_fixer_may_take_as_many_turns_as_it_needs(tmp_path: Path) -> None:
    path, structure = _report(tmp_path)
    plan_calls = [
        _call(("set_document_metadata", {"title": f"{TITLE}, draft {n}"})) for n in range(40)
    ]
    fixer = Model("fixer", _script(*plan_calls, _call(("keep_silent", {"line_ids": ["0:0"], "reason": "It is a repeated notice."}))))
    result = await _run(path, structure, fixer, [_happy("a"), _happy("b")])

    assert result.audit["fixers"][0]["turns"] == 42
    assert result.structure_json["title"] == f"{TITLE}, draft 39"


async def test_a_fixer_that_only_repeats_itself_is_ended(tmp_path: Path) -> None:
    path, structure = _report(tmp_path)
    again = _call(("zoom_element", {"id": 1}))
    fixer = Model("fixer", lambda text: again)
    result = await _run(path, structure, fixer, [_happy("a")])

    assert {run["ended"] for run in result.audit["fixers"]} == {"repeating"}
    assert max(run["turns"] for run in result.audit["fixers"]) == 3


async def test_what_cannot_be_fixed_is_left_for_a_person_by_name(tmp_path: Path) -> None:
    path, structure = _report(tmp_path)
    problem = {"page": 1, "kind": "order", "quote": BODY, "problem": "Read too late"}
    speak = _call(("speak_text", {"line_ids": ["0:0"], "type": "paragraph"}))
    fixer = Model("fixer", _script(speak))
    result = await _run(path, structure, fixer, [_content_with("a", problem, BODY), _happy("b")])

    assert result.audit["review"] == "unresolved"
    assert [(p["page"], p["problem"]) for p in result.audit["unresolved"]] == [(1, "Read too late")]


async def test_a_reviewers_mistake_does_not_hold_a_document(tmp_path: Path) -> None:
    path, structure = _report(tmp_path)
    problem = {"page": 1, "kind": "order", "quote": BODY, "problem": "Read too late"}
    speak = _call(("speak_text", {"line_ids": ["0:0"], "type": "paragraph"}))
    fresh = Model(
        "b",
        lambda text: _say('{"real": false, "why": "it is read in order"}') if _is_arbiter(text) else _found(),
    )
    result = await _run(path, structure, Model("fixer", _script(speak)), [_content_with("a", problem, BODY), fresh])

    assert result.audit["review"] == "passed"
    assert [p["problem"] for p in result.audit["settled"]] == ["Read too late"]


async def test_a_fixer_can_dispute_a_problem(tmp_path: Path) -> None:
    path, structure = _report(tmp_path)
    problem = {"page": 1, "kind": "order", "quote": BODY, "problem": "Read too late"}
    speak = _call(("speak_text", {"line_ids": ["0:0"], "type": "paragraph"}))

    def fix(text: str) -> dict[str, Any]:
        if "Problems to fix or dispute" not in text:
            return speak if "never spoken:" in text and '"ok": true' not in text else _say("Done.")
        if "still_a_problem" in text:
            return _say("It was not a problem.")
        listed = json.loads(text.rsplit("Problems to fix or dispute:\n", 1)[1].splitlines()[0])
        return _call(("dispute_problem", {"problem_id": listed[0]["id"], "reason": "It follows the title."}))

    heard = []

    def fresh(text: str) -> dict[str, Any]:
        if not _is_arbiter(text):
            return _found()
        heard.append(text)
        return _say('{"real": false, "why": "it is in order"}')

    result = await _run(
        path, structure, Model("fixer", fix), [_content_with("a", problem, BODY), Model("b", fresh)]
    )
    assert result.audit["review"] == "passed"
    assert result.audit["rounds"] == 1
    assert "It follows the title." in heard[0]


async def test_a_change_that_makes_a_page_worse_is_undone(tmp_path: Path) -> None:
    path, structure = _report(tmp_path)
    structure["elements"][2] = _element("paragraph", NOTICE, 400)

    def review(text: str) -> dict[str, Any]:
        if _is_arbiter(text):
            return _say('{"real": true, "why": "yes"}')
        if _is_document_review(text):
            return _found()
        order = {"page": 1, "kind": "order", "quote": BODY, "problem": "Read too late"}
        if f"# {NOTICE}" in text:
            return _found(order, {"page": 1, "kind": "heading", "quote": NOTICE, "problem": "Not a heading"})
        return _found(order)

    fixer = Model(
        "fixer",
        _script(
            _say("Looks right."),
            _call(("update_elements", {"edits": [{"id": 2, "type": "heading", "level": 2}]})),
            _say("Made the notice a heading."),
        ),
    )
    result = await _run(path, structure, fixer, [Model("a", review), _happy("b")])

    assert result.structure_json["elements"][2]["type"] == "paragraph"
    assert [p["kind"] for p in result.audit["unresolved"]] == ["order"]


async def test_only_pages_that_changed_are_read_again(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "two.pdf", [[(TITLE, 24, 700), (BODY, 12, 600)], [(NOTICE, 12, 600)]])
    structure = _structure(
        [
            _element("heading", TITLE, 700, size=24, level=1),
            _element("paragraph", BODY, 600),
            _element("paragraph", NOTICE, 600, page=1),
        ],
        pages=2,
    )
    problem = {"page": 2, "kind": "heading", "quote": NOTICE, "problem": "Should be a heading"}

    def review(text: str) -> dict[str, Any]:
        wrong = "Page 2, as a screen reader" in text and f"# {NOTICE}" not in text
        return _found(problem) if wrong else _found()

    fixer = Model(
        "fixer",
        _script(
            _say("Looks right."), _call(("update_elements", {"edits": [{"id": 2, "type": "heading"}]}))
        ),
    )
    reviewer = Model("a", review)
    result = await _run(path, structure, fixer, [reviewer])

    assert result.audit["review"] == "passed"
    read = ["Page 1, as a screen reader" in t for t in reviewer.sent if not _is_document_review(t)]
    assert (read.count(True), read.count(False)) == (1, 2)


async def test_a_review_nobody_gave_holds_the_document(tmp_path: Path) -> None:
    path, structure = _report(tmp_path)
    silence = _call(("keep_silent", {"line_ids": ["0:0"], "reason": "It is a repeated notice."}))
    broken = Model("a", lambda text: _say("I am unable to help with that."))
    result = await _run(path, structure, Model("fixer", _script(silence)), [broken])
    assert result.audit["review"] == "incomplete"
    assert result.audit["unreviewed_pages"] == [1]

    one_works = await _run(
        path, _report(tmp_path)[1], Model("fixer", _script(silence)), [broken, _happy("b")]
    )
    assert one_works.audit["review"] == "passed"
    assert one_works.audit["read_by_one_reviewer"] == [1]


async def test_a_fixer_that_fails_leaves_its_pages_to_review(tmp_path: Path) -> None:
    path, structure = _report(tmp_path)
    calls = iter([RuntimeError("service down")])

    def fix(text: str) -> dict[str, Any]:
        for error in calls:
            raise error
        return (
            _say("Done.")
            if '"ok": true' in text
            else _call(("speak_text", {"line_ids": ["0:0"], "type": "paragraph"}))
        )

    result = await _run(path, structure, Model("fixer", fix), [_happy("a")])
    assert result.audit["fixers"][0]["ended"] == "failed"
    assert result.audit["review"] == "passed"


async def test_refused_model_access_stops_the_job(tmp_path: Path) -> None:
    path, structure = _report(tmp_path)

    def refuse(text: str) -> dict[str, Any]:
        raise ModelAccessRefused(401, "unauthorized", "bad token")

    with pytest.raises(ModelAccessRefused):
        await _run(path, structure, Model("fixer", refuse), [_happy("a")])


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
