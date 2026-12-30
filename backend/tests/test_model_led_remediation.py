"""The model-led loop: fixers change the plan, two reviewers check the real file.

Models are scripted here; tagging, veraPDF's stand-in and reading back are real.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import re
import time
from collections.abc import Callable
from dataclasses import replace
from itertools import pairwise
from pathlib import Path
from typing import Any, cast

import httpx
import pikepdf
import pytest
from PIL import Image

from app.config import Settings
from app.pipeline.page_glyphs import MeasuredGlyph, PdfGlyphReader
from app.pipeline.tagger import tag_pdf
from app.pipeline.tagger_geometry import ContentTarget
from app.pipeline.tagger_ownership import _parted_by_passages
from app.pipeline.validator import ValidationResult
from app.services import (
    llm_client,
    model_led_plan,
    model_led_remediation,
    model_led_review,
    unspoken_text,
)
from app.services.changed_numbers import changed_numbers
from app.services.figure_state import FigureStatus
from app.services.llm_client import ModelAccessRefused, make_llm_client_with_overrides
from app.services.model_led_plan import RemediationPlan, words_by_language
from app.services.model_led_remediation import (
    PUT_TOGETHER,
    Fixers,
    Reviewers,
    _difference,
    remediate_with_harness,
)
from app.services.model_led_review import (
    NO_MEANING,
    SECOND_READING,
    Problem,
    merge_problems,
    parse_problems,
    without_marks,
)
from app.services.model_led_tools import ToolError, run_tool
from app.services.structure_text import (
    CONTINUED,
    CONTINUES,
    LIST_CONTINUED,
    NEW_LIST,
    _by_page,
    screen_reader_page_markdown,
)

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
        # The conversation that each of them was sent in.
        self.conversations: list[str | None] = []

    async def chat_completion(
        self, messages: list[dict[str, Any]], *, conversation: str | None = None, **_: Any
    ) -> dict[str, Any]:
        self.sent.append(_shown(messages))
        self.conversations.append(conversation)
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


async def _run(
    path: Path,
    structure: dict[str, Any],
    fixer: Model,
    reviewers: list[Model],
    judge: Model | None = None,
    **settings: Any,
) -> Any:
    return await remediate_with_harness(
        path,
        structure,
        path.name,
        _settings(**settings),
        llm_client=fixer,  # type: ignore[arg-type]
        review_clients=reviewers,  # type: ignore[arg-type]
        judge_client=judge,  # type: ignore[arg-type]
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


async def test_whoever_silences_a_line_as_repeated_is_told_when_it_is_not(tmp_path: Path) -> None:
    """A layout step calls a letterhead a page header in a one-page file too."""
    why = "It is a running header, repeated on every page."
    notice = (NOTICE, 12, 740)
    once, twice = (
        _pdf(tmp_path / f"{len(more)}.pdf", [[notice, (BODY, 12, 600)], [*more, (TITLE, 12, 600)]])
        for more in ([], [(f"{NOTICE} 2", 12, 740)])
    )
    for path, alone in ((once, True), (twice, False)):
        header = _element("artifact", NOTICE, 740, artifact_type="page_header")
        plan = await _compiled(
            path, _structure([header, _element("paragraph", BODY, 600), _element("paragraph", TITLE, 600, page=1)], pages=2)
        )
        [found] = plan.undecided_note(0)
        [(line_id, text)] = found["lines"].items()
        assert text == NOTICE and found["printed_on_no_other_page"] == alone
        done = plan.handle_keep_silent([line_id], why)
        assert done.get("printed_on_no_other_page", []) == ([NOTICE] if alone else [])
        [noted] = [note for note in plan.silent_note(0).splitlines() if NOTICE in note]
        assert why in noted and ("on no other page" in noted) == alone


async def _page_of_numbers(tmp_path: Path, *, sideways: bool = False) -> tuple[RemediationPlan, list[list[str]]]:
    """A page a layout step called an artifact: a table of numbers, printed cell by cell."""
    rows = [[str(100 * row + col) for col in range(6)] for row in range(1, 25)]
    drawn = "".join(
        f"BT /F1 9 Tf {f'0 1 -1 0 {80 + 18 * down} {90 + 70 * across}' if sideways else f'1 0 0 1 {90 + 70 * across} {600 - 18 * down}'}"
        f" Tm ({text}) Tj ET\n"
        for down, row in enumerate(rows)
        for across, text in enumerate(row)
    )
    path = _pdf(tmp_path / "numbers.pdf", [[(TITLE, 24, 700)]], shapes=drawn)
    table = {"type": "artifact", "text": "", "page": 0, "bbox": {"l": 60.0, "b": 60.0, "r": 560.0, "t": 640.0}}
    return await _compiled(path, _structure([_element("heading", TITLE, 700, size=24, level=1), table])), rows


@pytest.mark.parametrize("sideways", [False, True])
async def test_a_page_of_numbers_never_spoken_is_shown_once_and_row_by_row(tmp_path: Path, sideways: bool) -> None:
    """Each number was a record, a problem and a sentence of its own: 200,000
    tokens for one page, and more after every change."""
    plan, rows = await _page_of_numbers(tmp_path, sideways=sideways)
    fixers = Fixers(plan, cast(Any, None), Reviewers(plan, [], "low"), "", "low")
    [note] = plan.undecided_note(0)
    assert list(note["lines"].values()) == [" | ".join(row) for row in rows]
    [problem] = plan.found_by_checks()
    [left] = plan.unfinished([0])
    words = " ".join(" ".join(row) for row in rows)
    assert problem.quote == words
    sent = "".join([fixers._now(0), json.dumps(problem.as_dict()), left])
    assert len(sent) < 5 * len(words)
    # A person who gets this problem reads how it begins.
    assert len(problem.as_dict()["quote"]) < len(words)


async def test_cells_a_file_draws_late_are_listed_where_they_are_printed(tmp_path: Path) -> None:
    """A row of 17 numbers was listed as one of 15 and one of 2, and a fixer
    wrote a number in the wrong column."""
    late = {(3, 2), (3, 4), (5, 1)}
    cells = {(row, col): str(100 * row + col) for row in range(1, 9) for col in range(6)}
    order = [cell for cell in cells if cell not in late] + sorted(late)
    drawn = "".join(
        f"BT /F1 9 Tf {90 + 70 * col} {600 - 18 * row} Td ({cells[row, col]}) Tj ET\n" for row, col in order
    )
    path = _pdf(tmp_path / "late.pdf", [[(TITLE, 24, 700)]], shapes=drawn + "72 440 480 160 re S\n")
    picture = {"type": "figure", "text": "", "page": 0, "figure_index": 0,
               "bbox": {"l": 60.0, "b": 430.0, "r": 560.0, "t": 610.0}}
    heading = _element("heading", TITLE, 700, size=24, level=1)
    printed = [" | ".join(cells[row, col] for col in range(6)) for row in range(1, 9)]
    plan = await _compiled(path, _structure([heading, picture]))
    assert list(plan.serialize_page_elements(0)[1]["text_inside"].values()) == printed
    silent = await _compiled(path, _structure([heading, picture | {"type": "artifact"}]))
    [note] = silent.undecided_note(0)
    assert list(note["lines"].values()) == printed


async def test_columns_of_text_never_spoken_are_listed_one_after_the_other(tmp_path: Path) -> None:
    left, right = ([f"{side} line {n} of a column" for n in range(5)] for side in ("Left", "Right"))
    drawn = "".join(
        f"BT /F1 9 Tf {x} {600 - 14 * n} Td ({text}) Tj ET\n"
        for x, column in ((90, left), (320, right)) for n, text in enumerate(column)
    )
    path = _pdf(tmp_path / "columns.pdf", [[(TITLE, 24, 700)]], shapes=drawn)
    both = {"type": "artifact", "text": "", "page": 0, "bbox": {"l": 60.0, "b": 510.0, "r": 560.0, "t": 625.0}}
    plan = await _compiled(path, _structure([_element("heading", TITLE, 700, size=24, level=1), both]))
    [note] = plan.undecided_note(0)
    assert list(note["lines"].values()) == left + right


async def test_lines_can_be_named_as_a_run(tmp_path: Path) -> None:
    plan, rows = await _page_of_numbers(tmp_path)
    [note] = plan.undecided_note(0)
    shown = list(note["lines"])
    first, last = shown[1].split("-")[0], shown[-1].split("-")[1]
    why = "The same numbers are in the table on the next page."
    done, _ = await run_tool(plan, "keep_silent", {"line_ids": [f"{first}-{last}"], "reason": why}, pages=[0])
    assert done["ok"] and done["silent"] == sum(map(len, rows[1:]))
    [problem] = plan.found_by_checks()
    assert problem.quote == " ".join(rows[0])
    # Those of another page are not this fixer's, and a run of none is refused.
    refused, _ = await run_tool(plan, "keep_silent", {"line_ids": ["1:900-1:950"], "reason": why}, pages=[0])
    assert not refused["ok"] and "1:900-1:950" in refused["error"]

    assert (await run_tool(plan, "keep_silent", {"line_ids": [shown[0]], "reason": why}, pages=[0]))[0]["ok"]
    assert not plan.found_by_checks()
    assert why in plan.silent_note(0) and " | ".join(rows[3]) in plan.silent_note(0)


async def test_a_numbered_title_is_not_shown_as_a_line_that_repeats(tmp_path: Path) -> None:
    pages = [[("Lab manual", 10, 740), (f"EXERCISE #{n}", 18, 700), (BODY, 12, 600)] for n in (1, 2, 3)]
    path = _pdf(tmp_path / "lab.pdf", pages)
    elements = [
        elem
        for page in range(3)
        for elem in (
            _element("artifact", f"EXERCISE #{page + 1}", 700, page=page, size=18, artifact_type="page_header"),
            _element("paragraph", BODY, 600, page=page),
        )
    ]
    plan = await _compiled(path, _structure(elements, pages=3))

    told = {line.split('"')[1]: line.split('"')[2] for line in plan.silent_note(1).splitlines()}
    assert told["EXERCISE #2"] != told["Lab manual"]


@pytest.mark.parametrize(("line", "is_one"), [("xiv", True), ("Page 12", True), ("CIVIL", False), ("mix", False), ("- 3 -", True)])
def test_a_word_of_roman_letters_is_no_page_number(line: str, is_one: bool) -> None:
    assert bool(unspoken_text._PAGE_NUMBER.fullmatch(line)) is is_one


async def test_a_number_kept_silent_leaves_the_others_to_decide(tmp_path: Path) -> None:
    plan, rows = await _page_of_numbers(tmp_path)
    line = next(key for key, line in plan.undecided_lines().items() if line.text == rows[2][0])
    assert plan.handle_keep_silent([line], "It is the number of the row.")["ok"]
    assert len(plan.undecided_lines()) == sum(map(len, rows)) - 1


async def test_one_reason_accounts_for_all_a_silent_element_holds(tmp_path: Path) -> None:
    plan, _ = await _page_of_numbers(tmp_path)
    why = "The same numbers are in the table on the next page."
    assert plan.handle_update_elements([{"id": 1, "silent_because": why}])["ok"]
    assert not plan.found_by_checks() and not plan.unfinished([0])
    assert why in plan.silent_note(0)


async def test_the_words_in_a_picture_are_not_sent_again_when_it_is_described(tmp_path: Path) -> None:
    plan, rows = await _page_of_numbers(tmp_path)
    assert plan.handle_update_elements([{"id": 1, "type": "figure"}])["ok"]
    await plan.read_back()
    fixers = Fixers(plan, cast(Any, None), Reviewers(plan, [], "low"), "", "low")
    was = fixers._now(0)
    assert all(" | ".join(row) in was for row in rows)
    assert plan.handle_update_elements([{"id": 1, "alt_text": "Numbers in 24 rows."}])["ok"]
    changed = _difference("page 1", was, fixers._now(0))
    assert "Numbers in 24 rows." in changed and " | ".join(rows[3]) not in changed


async def test_a_reviewer_sees_the_whole_row_a_description_leaves_a_number_out_of(tmp_path: Path) -> None:
    """A description said "all other counts are 0" of a table with a 5 in it.
    The reviewers were shown the words it left out, once each and run together,
    and passed it."""
    plan, rows = await _page_of_numbers(tmp_path)
    left_out, others = rows[7], [row for row in rows if row != rows[7]]
    said = " ".join(word for row in others for word in row)
    assert plan.handle_update_elements([{"id": 1, "type": "figure"}])["ok"]
    await plan.read_back()
    described = {"id": 1, "alt_text": f"A table of numbers. {said}", "text_in_description": True}
    [told] = plan.handle_update_elements([described])["no_longer_heard"]
    await plan.read_back()
    for shown in (told, plan.silent_note(0)):
        assert " | ".join(left_out) in shown
        assert not any(" | ".join(row) in shown for row in others)

    # Once that row is spoken on its own, nothing is left out.
    inside = plan.serialize_page_elements(0)[1]["text_inside"]
    speak = {"line_ids": [ids for ids, text in inside.items() if text == " | ".join(left_out)], "type": "paragraph"}
    assert (await run_tool(plan, "add_element", speak))[0]["ok"]
    assert "leaves out" not in plan.silent_note(0)


async def test_a_reviewer_is_told_that_the_file_has_the_words_a_description_stands_for(tmp_path: Path) -> None:
    """A table in a screenshot was heard as one long description. That left no
    word out, so nothing told the reviewers that the file had the words of its
    cells, and they passed it."""
    plan, rows = await _page_of_numbers(tmp_path)
    said = f"A table of numbers. {' '.join(word for row in rows for word in row)}"
    described = {"id": 1, "type": "figure", "alt_text": said}

    async def times_shown() -> int:
        await plan.read_back()
        content = await Reviewers(plan, [], "low").page_content(0)
        return " ".join(str(part.get("text")) for part in content).count(said[:80])

    assert plan.handle_update_elements([described])["ok"]
    assert await times_shown() == 0
    assert plan.handle_update_elements([{"id": 1, "text_in_description": True}])["ok"]
    # Once where it is spoken, and once beside the words it stands for.
    assert await times_shown() == 2

    cells = "".join(f"<tr>{''.join(f'<td>{word}</td>' for word in row)}</tr>" for row in rows)
    assert (await run_tool(plan, "write_table", {"ids": [1], "html": f"<table>{cells}</table>"}))[0]["ok"]
    assert await times_shown() == 0


async def test_a_fixer_is_asked_how_to_hear_a_picture_until_it_has_decided(tmp_path: Path) -> None:
    """A picture with a table inside came with an empty description to fill in,
    and that is what nearly every fixer did first."""
    for decide in ("description", "table", "nothing to hear"):
        plan, rows = await _page_of_numbers(tmp_path)
        assert plan.pictures_with_words(0) == []
        assert plan.handle_update_elements([{"id": 1, "type": "figure"}])["ok"]
        await plan.read_back()
        assert plan.pictures_with_words(0) == [1]
        # A description alone leaves the words inside to be spoken after it.
        assert plan.handle_update_elements([{"id": 1, "alt_text": "A table of numbers."}])["ok"]
        await plan.read_back()
        assert plan.pictures_with_words(0) == [1]
        if decide == "description":
            assert plan.handle_update_elements([{"id": 1, "text_in_description": True}])["ok"]
        elif decide == "table":
            cells = "".join(f"<tr>{''.join(f'<td>{word}</td>' for word in row)}</tr>" for row in rows)
            assert (await run_tool(plan, "write_table", {"ids": [1], "html": f"<table>{cells}</table>"}))[0]["ok"]
        else:
            assert plan.handle_update_elements([{"id": 1, "silent_because": "It repeats the table above."}])["ok"]
        assert plan.pictures_with_words(0) == []


async def test_text_kept_silent_needs_a_reason_that_reviewers_see(tmp_path: Path) -> None:
    plan = await _compiled(*_report(tmp_path))
    [line] = plan.undecided_lines()

    assert not plan.handle_keep_silent([line], "decoration")["ok"]
    assert plan.handle_keep_silent([line], "This repeats the notice on the cover.")["ok"]

    assert not plan.found_by_checks()
    assert "This repeats the notice on the cover." in plan.silent_note(0)


async def test_an_element_can_be_silenced_with_its_reason(tmp_path: Path) -> None:
    plan = await _compiled(*_report(tmp_path))
    footer = next(e["_id"] for e in plan.elements if e["type"] == "artifact")
    [problem] = plan.found_by_checks()
    assert problem.quote == NOTICE

    reason = "It is on every page of the paper copy."
    assert plan.handle_update_elements([{"id": footer, "silent_because": reason}])["ok"]
    assert not plan.found_by_checks()
    assert reason in plan.silent_note(0)

    # The reason goes when the element is spoken after all.
    plan.handle_update_elements([{"id": footer, "type": "paragraph"}])
    plan.handle_update_elements([{"id": footer, "type": "artifact"}])
    assert plan.found_by_checks()


async def test_a_number_a_fixer_changes_is_listed_for_a_person(tmp_path: Path) -> None:
    fee = "The fee is 450 dollars."
    path = _pdf(tmp_path / "fee.pdf", [[(TITLE, 24, 700), (fee, 12, 600)]])
    structure = _structure([_element("heading", TITLE, 700, size=24, level=1), _element("paragraph", fee, 600)])
    changes = _call(
        ("replace_words", {"id": 1, "words": "450", "spoken": "540"}),
        ("replace_words", {"id": 1, "words": "dollars", "spoken": "euros"}),
        ("finish", {"summary": "Corrected the fee."}),
    )
    out = await _run(path, structure, Model("fixer", _script(changes)), [Model("a", lambda text: _found())])
    [change] = out.audit["changed_numbers"]
    assert (change["page"], change["was"], change["now"], change["before"]) == (1, "450", "540", "The fee is")


async def test_a_changed_number_is_still_known_once_its_paragraph_is_joined_to_another(tmp_path: Path) -> None:
    lines = ["The fee is 450 dollars.", "It is due in Mav."]
    path = _pdf(tmp_path / "fee.pdf", [[(line, 12, 600 - 20 * i) for i, line in enumerate(lines)]])
    plan = await _compiled(path, _structure([_element("paragraph", line, 600 - 20 * i) for i, line in enumerate(lines)]))
    await _replace(plan, 0, "450", "540")
    assert plan.handle_update_elements([{"id": 1, "actual_text": "It is due in May."}])["ok"]
    assert plan.handle_merge_elements([0, 1])["ok"]
    await plan.handle_compile_and_verify()
    assert plan.reading(0).strip() == "The fee is 540 dollars. It is due in May."
    [change] = changed_numbers(plan.elements)
    assert (change["was"], change["now"]) == ("450", "540")


async def test_a_reviewer_is_told_of_drawn_words_left_silent(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "drawn.pdf", [[(BODY, 12, 600)]], shapes="72 500 80 20 re f\n")
    plan = await _compiled(path, _structure([_element("paragraph", BODY, 600)]))
    drawn = plan.handle_speak_drawn_words(0, [100, 320, 270, 380], "Your Rights", "heading", 2)
    assert drawn["ok"]
    plan.handle_update_elements([{"id": drawn["id"], "type": "artifact"}])
    await plan.read_back()
    assert "Your Rights" not in plan.reading(0)
    assert "Your Rights" in plan.silent_note(0)


async def test_a_page_is_read_knowing_what_is_a_heading_on_the_others(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "steps.pdf", [[("Plan", 12, 700), (BODY, 12, 600)], [("Conclude", 12, 700)]])
    plan = await _compiled(
        path,
        _structure(
            [
                _element("heading", "Plan", 700, level=2),
                _element("paragraph", BODY, 600),
                {**_element("paragraph", "Conclude", 700), "page": 1},
            ]
        ),
    )
    reviewers = Reviewers(plan, [cast(Any, Model("a", lambda text: _found()))], "low")
    told = json.dumps(await reviewers.page_content(1))
    outline = told.partition("How page 1 ends")[0]
    assert "Plan (page 1)" in outline and BODY not in outline


async def test_words_given_to_an_element_are_heard_or_reported(tmp_path: Path) -> None:
    """The layout step finds a formula where the file has only a drawing, and
    another where it has nothing."""
    path = _pdf(tmp_path / "formula.pdf", [[(BODY, 12, 600)]], shapes="72 500 80 20 re f\n")
    drawn = _element("formula", "", 500) | {"bbox": {"l": 70.0, "b": 498.0, "r": 154.0, "t": 522.0}}
    plan = await _compiled(
        path, _structure([_element("paragraph", BODY, 600), drawn, _element("formula", "", 300)])
    )
    given = [{"id": 1, "actual_text": "x equals 2"}, {"id": 2, "actual_text": "y equals 3"}]
    assert plan.handle_update_elements(given)["ok"]
    await plan.handle_compile_and_verify()
    assert plan.reading(0).count("x equals 2") == 1 and "y equals 3" not in plan.reading(0)
    [unheard] = plan.found_by_checks()
    assert unheard.quote == "y equals 3" and unheard.page == 0
    assert any("Element 2" in left for left in plan.unfinished([0]))

    # Its type can change later without its words.
    assert plan.handle_update_elements([{"id": 1, "type": "paragraph"}, {"id": 2, "type": "artifact"}])["ok"]
    await plan.handle_compile_and_verify()
    assert plan.reading(0).count("x equals 2") == 1 and not plan.found_by_checks()


async def test_a_missed_picture_can_be_added(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "shapes.pdf", [[(BODY, 12, 600)]], shapes="300 100 80 20 re f\n")
    plan = await _compiled(path, _structure([_element("paragraph", BODY, 600)]))
    over_the_shape = [480, 840, 640, 880]

    assert not plan.handle_add_picture(0, [0, 0, 100, 100], "Nothing is here")["ok"]
    assert plan.handle_add_picture(0, over_the_shape, "Office hours: Monday")["ok"]
    assert not plan.handle_add_picture(0, over_the_shape, "The same thing again")["ok"]
    await plan.handle_compile_and_verify()

    assert "Office hours: Monday" in plan.reading(0)


async def test_words_drawn_as_shapes_get_a_heading_that_says_them(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "words.pdf", [[(TITLE, 24, 700), (BODY, 12, 600)]], shapes="72 500 80 20 re f\n")
    plan = await _compiled(
        path,
        _structure([_element("heading", TITLE, 700, size=24, level=1), _element("paragraph", BODY, 600)]),
    )
    around = [100, 320, 270, 380]

    wrong = plan.handle_speak_text(["OFFICE HOURS"], "heading", 2)
    assert not wrong["ok"] and "add_drawn_element" in wrong["error"]
    assert not plan.handle_speak_drawn_words(0, [0, 0, 90, 90], "OFFICE HOURS", "heading", 2)["ok"]
    assert plan.handle_speak_drawn_words(0, around, "OFFICE HOURS", "heading", 2)["ok"]
    assert not plan.handle_speak_drawn_words(0, around, "OFFICE HOURS", "heading", 2)["ok"]
    verify = await plan.handle_compile_and_verify()

    assert plan.reading(0).endswith("## OFFICE HOURS")
    assert verify["visual_fidelity"]["zero_diff"]


async def test_added_sidebar_text_stays_with_the_sidebar(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "sidebar.pdf", [[]], shapes="72 560 100 12 re f")
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        pdf.pages[0].Contents = pdf.make_stream(
            b"BT /F1 12 Tf 72 600 Td (Web links) Tj ET 72 560 100 12 re f\n"
            b"BT /F1 12 Tf 300 600 Td (About the survey) Tj ET\n"
            b"BT /F1 12 Tf 300 580 Td (Boats are counted.) Tj ET\n"
        )
        pdf.save(path)

    def at(text: str, left: float, y: int) -> dict[str, Any]:
        element = _element("paragraph", text, y)
        element["bbox"] = {"l": left - 2, "b": y - 4.0, "r": left + 120, "t": y + 12.0}
        return element

    elements = [at("Web links", 72, 600), at("About the survey", 300, 600), at("Boats are counted.", 300, 580)]
    plan = await _compiled(path, _structure(elements))
    [box] = [plan._box_shown(0, {"l": 70.0, "b": 558.0, "r": 174.0, "t": 574.0})]
    assert plan.handle_speak_drawn_words(0, box, "example.edu", "paragraph")["ok"]
    await plan.read_back()
    spoken = [line.strip() for line in plan.reading(0).splitlines() if line.strip()]
    assert spoken == ["Web links", "example.edu", "About the survey", "Boats are counted."]


async def test_text_in_a_picture_is_spoken_unless_the_description_covers_it(tmp_path: Path) -> None:
    label = "Axis 1 2 3"
    path = _pdf(
        tmp_path / "chart.pdf", [[(BODY, 12, 700), (label, 8, 420)]], shapes="72 300 250 180 re S\n"
    )
    chart = {"type": "figure", "text": "", "page": 0, "figure_index": 0,
             "bbox": {"l": 70.0, "b": 298.0, "r": 324.0, "t": 482.0}}
    plan = await _compiled(path, _structure([_element("paragraph", BODY, 700), chart]))
    described = {"id": 1, "alt_text": "Line chart of boats by month."}

    plan.handle_update_elements([described])
    await plan.read_back()
    assert label in plan.reading(0)

    told = plan.handle_update_elements([{"id": 1, "text_in_description": True}])
    assert told["ok"] and label in told["no_longer_heard"][0]
    await plan.handle_compile_and_verify()
    assert label not in plan.reading(0)
    assert "Line chart of boats by month." in plan.reading(0)
    # The description accounts for it, so nobody is asked about it.
    assert not plan.found_by_checks()
    # A reviewer is told which of its words the description leaves out.
    [told] = [note for note in plan.silent_note(0).split("\n") if label in note]
    assert "Line chart of boats by month." in told
    [shown] = [e for e in plan.serialize_page_elements(0) if e["id"] == 1]
    assert list(shown["text_inside"].values()) == [label]

    # It has them whatever punctuation is around them there.
    for said in (label, f'It is labeled "{label}".'):
        both = {"alt_text": f"Line chart of boats by month. {said}", "text_in_description": True}
        assert "no_longer_heard" not in plan.handle_update_elements([{"id": 1} | both])
        assert label not in plan.silent_note(0)


async def test_a_table_taken_for_a_picture_can_be_written_as_a_table(tmp_path: Path) -> None:
    """The fixer was told only that the picture had no description, and the
    reviewers never heard that the words of a whole table were in it."""
    rows = [("Year", "Boats", 600), ("2024", "31", 580), ("2025", "48", 560)]
    path = _pdf(
        tmp_path / "poster.pdf",
        [[(TITLE, 24, 700)] + [(a, 12, y) for a, _, y in rows]],
        shapes="".join(f"BT /F1 12 Tf 240 {y} Td ({b}) Tj ET\n" for _, b, y in rows)
        + "0.2 0.4 0.8 rg 72 420 300 120 re f\n0 0 0 rg\n",
    )
    picture = {"type": "figure", "text": "", "page": 0, "figure_index": 0,
               "bbox": {"l": 70.0, "b": 418.0, "r": 374.0, "t": 616.0}}
    plan = await _compiled(path, _structure([_element("heading", TITLE, 700, size=24, level=1), picture]))
    [shown] = [e for e in plan.serialize_page_elements(0) if e["type"] == "figure"]
    inside = shown["text_inside"]
    assert list(inside.values()) == ["Year | Boats", "2024 | 31", "2025 | 48"]
    refused = plan.handle_keep_silent(plan.lines_named([next(iter(inside))]), "It is part of the picture")
    assert not refused["ok"] and str(shown["id"]) in refused["error"]
    parts = [{"starts_with": "Year", "type": "paragraph"}, {"starts_with": "2024", "type": "paragraph"}]
    assert "write_table" in (await plan.handle_split_element(shown["id"], parts))["error"]

    html = "<table>" + "".join(f"<tr><td>{a}</td><td>{b}</td></tr>" for a, b, _ in rows) + "</table>"
    made = await plan.handle_write_table([shown["id"]], html)
    assert made["ok"], made
    assert str(shown["id"]) in made["was_a_picture"]
    await plan.read_back()
    assert re.sub(r"\s+", "", plan.reading(0)).endswith(re.sub(r"\s+", "", html))
    assert not plan.lines_behind_pictures


@pytest.mark.parametrize("undo", [{"id": 0, "continues_on_next_page": False}, {"id": 1, "continued_from_page_before": False}])
async def test_undoing_a_join_makes_a_heading_a_heading_again(tmp_path: Path, undo: dict[str, Any]) -> None:
    """A sentence the author left unfinished was joined to the next page's title."""
    path = _pdf(tmp_path / "cut.pdf", [[("If it slides", 12, 100)], [(TITLE, 24, 700), (BODY, 12, 500)]])
    item, title = _element("list_item", "If it slides", 100), _element("heading", TITLE, 700, page=1, size=24, level=3)
    plan = await _compiled(path, _structure([item, title, _element("paragraph", BODY, 500, page=1)], pages=2))

    def is_now() -> tuple[Any, ...]:
        return tuple(plan.elements[1].get(key) for key in ("type", "level", "list_level"))

    join = {"id": 0, "continues_on_next_page": True}
    was = is_now()
    assert plan.handle_update_elements([join])["ok"] and is_now() != was
    assert plan.handle_update_elements([undo])["ok"] and is_now() == was
    # What it is said to be, in the same breath or since, stands.
    assert plan.handle_update_elements([join])["ok"]
    assert plan.handle_update_elements([{"id": 1, "type": "heading", "level": 2}, undo])["ok"]
    assert is_now() == ("heading", 2, None)


async def test_a_stray_mark_inside_a_picture_can_be_silenced(tmp_path: Path) -> None:
    """The words in a picture are no element's until they are made one."""
    path = _pdf(tmp_path / "icon.pdf", [[("~ Follow us online", 12, 600), (BODY, 12, 200)]], shapes="72 560 300 60 re S\n")
    icon = {"type": "figure", "text": "", "page": 0, "figure_index": 0,
            "bbox": {"l": 70.0, "b": 558.0, "r": 374.0, "t": 622.0}}
    plan = await _compiled(path, _structure([icon, _element("paragraph", BODY, 200)]))
    [picture] = [e for e in plan.serialize_page_elements(0) if e["type"] == "figure"]
    [line] = picture["text_inside"]
    refused = await plan.handle_replace_words(picture["id"], "~", "")
    assert not refused["ok"] and line in refused["error"] and "add_element" in refused["error"]

    made = plan.handle_speak_text([line], "paragraph")
    assert (await plan.handle_replace_words(made["id"], "~", ""))["ok"]
    await plan.read_back()
    assert "Follow us online" in plan.reading(0) and "~" not in plan.reading(0)
    assert "alt_text" in (await plan.handle_replace_words(picture["id"], "~", ""))["error"]


async def test_text_left_in_a_decorative_picture_can_be_kept_silent(tmp_path: Path) -> None:
    """The words of a screenshot had elements of their own, and the picture was
    decorative. What text recognition had made of its arrows was still spoken,
    whatever the fixer set, and the tools said that all was well."""
    path = _pdf(tmp_path / "screen.pdf", [[("5 a 4 ay", 12, 600), ("Save the rubric", 12, 580), (BODY, 12, 200)]],
                shapes="72 540 300 90 re S\n")
    screen = {"type": "figure", "text": "", "page": 0, "figure_index": 0,
              "bbox": {"l": 70.0, "b": 538.0, "r": 374.0, "t": 632.0}}
    plan = await _compiled(path, _structure([screen, _element("paragraph", BODY, 200)]))
    [picture] = [e for e in plan.serialize_page_elements(0) if e["type"] == "figure"]
    marks, words = picture["text_inside"]
    assert plan.handle_speak_text([words], "paragraph")["ok"]
    for edit in ({"decorative": True}, {"text_in_description": True}):
        told = plan.handle_update_elements([{"id": picture["id"]} | edit])
        assert "5 a 4 ay" in str(told["still_heard"]) and "Save" not in str(told["still_heard"])
        await plan.read_back()
        assert "5 a 4 ay" in plan.reading(0)

    reason = "These are arrows, misread as letters."
    assert "why" in plan.handle_keep_silent([marks], "arrows")["error"]
    assert plan.handle_keep_silent([marks], reason)["ok"]
    await plan.read_back()
    assert "5 a 4 ay" not in plan.reading(0) and "Save the rubric" in plan.reading(0)
    assert reason in plan.silent_note(0)
    assert "still_heard" not in plan.handle_update_elements([{"id": picture["id"], "decorative": True}])


async def test_the_end_of_a_headline_a_photo_covers_can_join_the_rest(tmp_path: Path) -> None:
    path = _pdf(
        tmp_path / "cover.pdf",
        [[("New line gets more blind people", 18, 500), ("into work", 18, 470), (BODY, 12, 200)]],
        shapes="72 250 250 235 re S 80 260 m 300 440 l S\n",
    )
    photo = {"type": "figure", "text": "", "page": 0, "figure_index": 0,
             "bbox": {"l": 70.0, "b": 248.0, "r": 324.0, "t": 490.0}}
    plan = await _compiled(
        path,
        _structure([_element("heading", "New line gets more blind people", 500, level=1, size=18), photo,
                    _element("paragraph", BODY, 200)]),
    )
    plan.handle_update_elements([{"id": 1, "alt_text": "A hand holding a phone."}])
    await plan.read_back()
    [shown] = [e for e in plan.serialize_page_elements(0) if e["id"] == 1]
    [(inside, text)] = shown["text_inside"].items()
    assert text == "into work"
    assert not plan.handle_keep_silent([inside], "It is only part of the photo")["ok"]

    made = plan.handle_speak_text([inside], "paragraph")
    assert made["ok"]
    assert plan.handle_merge_elements([0, made["id"]], "heading", 1)["ok"]
    await plan.read_back()
    assert "# New line gets more blind people into work" in " ".join(plan.reading(0).split())
    assert plan.reading(0).count("into work") == 1
    assert "[Picture: A hand holding a phone.]" in plan.reading(0)
    assert all("text_inside" not in e for e in plan.serialize_page_elements(0))


async def test_an_element_shows_the_words_it_speaks(tmp_path: Path) -> None:
    """The layout step named an entry of the contents after the one below it,
    and left the number out of another."""
    path = _pdf(
        tmp_path / "contents.pdf",
        [[("Sound 8", 12, 600), ("Metadata 9", 12, 570), ("2. Walk home", 12, 500)]],
    )
    both = _element("paragraph", "Metadata 9", 570)
    both["bbox"]["t"] = 614.0
    plan = await _compiled(path, _structure([both, _element("list_item", "Walk home", 500)]))
    assert [e["text"] for e in plan.serialize_page_elements(0)] == ["Sound 8 Metadata 9", "2. Walk home"]

    split = await plan.handle_split_element(0, [{"type": "paragraph"}, {"starts_with": "Metadata", "type": "paragraph"}])
    assert split["ok"]
    await plan.read_back()
    assert plan.reading(0).split("\n\n") == ["Sound 8", "Metadata 9", "- 2. Walk home"]


def _columns(tmp_path: Path) -> tuple[Path, dict[str, Any], str, str]:
    """A paragraph that runs on at the top of the next column, in a file that
    draws the next column first."""
    first, rest = "For complete participation,", "researchers should say so."
    drawn = f"BT /F1 12 Tf 320 700 Td ({rest}) Tj ET\nBT /F1 12 Tf 72 100 Td ({first}) Tj ET\n"
    path = _pdf(tmp_path / "columns.pdf", [[]], shapes=drawn)
    paragraph = _element("paragraph", f"{first} {rest}", 100)
    paragraph["bbox"]["r"] = 300.0
    paragraph["extra_bboxes"] = [{"l": 318.0, "b": 696.0, "r": 560.0, "t": 712.0}]
    return path, _structure([paragraph]), first, rest


async def test_text_that_runs_on_in_the_next_column_is_read_in_order(tmp_path: Path) -> None:
    path, structure, first, rest = _columns(tmp_path)
    plan = await _compiled(path, structure)
    assert plan.reading(0) == f"{first} {rest}"
    # A link and a passage in it keep their places too.
    path, structure, _, _ = _columns(tmp_path)
    _add_links(path, (_link_over(path, "researchers"), "https://example.edu/who"))
    plan = await _compiled(path, structure)
    assert (await plan.handle_mark_language(0, "complete participation", "es"))["ok"]
    checked = await plan.handle_compile_and_verify()
    assert plan.reading(0) == (
        "For <lang es>complete participation,</lang> <link>researchers</link> should say so."
    )
    assert checked["visual_fidelity"]["zero_diff"]


async def test_texts_put_together_are_read_in_the_order_given(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "parts.pdf", [[("is in the harbor.", 12, 700), ("The oldest boat", 12, 500)]])
    plan = await _compiled(
        path, _structure([_element("paragraph", "is in the harbor.", 700), _element("paragraph", "The oldest boat", 500)])
    )
    assert plan.handle_merge_elements([1, 0])["ok"]
    await plan.read_back()
    assert plan.reading(0) == "The oldest boat is in the harbor."


async def test_a_word_broken_at_a_line_end_keeps_its_hyphen_until_told_otherwise(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "broken.pdf", [[("Bring a student-", 12, 700), ("created guide for evalu-", 12, 686), ("ation.", 12, 672)]])
    line = _element("paragraph", "Bring a student-created guide for evaluation.", 672)
    line["bbox"]["t"] = 712.0
    plan = await _compiled(path, _structure([line]))
    assert plan.reading(0) == "Bring a student-created guide for evalu-ation."
    made = await plan.handle_replace_words(0, "evalu-ation", "evaluation")
    assert made["ok"], made
    # Part of a word, whose other part is on the next line.
    made = await plan.handle_replace_words(0, "student", "Student")
    assert made["ok"], made
    await plan.read_back()
    assert plan.reading(0) == "Bring a Student-created guide for evaluation."
    assert not plan.unfinished([0])


async def _whole(*words: str) -> list[str]:
    return list(words)


async def test_a_word_the_line_end_breaks_is_whole_wherever_it_is_heard(tmp_path: Path) -> None:
    """In a heading and its bookmark, a paragraph and a cell. One that has a hyphen of its own keeps it."""
    path = _pdf(tmp_path / "whole.pdf", [[
        ("A Student-", 24, 700), ("Created Evalu-", 24, 672), ("ation", 24, 644),
        ("Bring a well-", 12, 600), ("known, evalu-", 12, 586), ("ation, please.", 12, 572),
        ("An evalu-", 12, 500), ("ation", 12, 486),
    ]])
    title = _element("heading", "A Student-Created Evaluation", 644, size=24, level=1)
    title["bbox"]["t"] = 724.0
    paragraph = _element("paragraph", "Bring a well-known, evaluation, please.", 572)
    paragraph["bbox"]["t"] = 612.0
    box = {"l": 70.0, "b": 482.0, "r": 300.0, "t": 512.0}
    table = {"type": "table", "page": 0, "bbox": box, "num_rows": 1, "num_cols": 1,
             "cells": [{"row": 0, "col": 0, "text": "An evaluation", "bbox": box}]}
    plan = RemediationPlan(path, _structure([title, paragraph, table]), path.name, _settings())
    made = await plan.handle_compile_and_verify(adopt=True, whole_words=_whole("Evalu-/ation", "evalu-/ation"))
    assert made["ok"], made
    heard = without_marks(plan.reading(0))
    assert "A Student-Created Evaluation" in heard
    assert "Bring a well-known, evaluation, please." in heard
    assert "An evaluation" in heard
    assert [b["title"] for b in plan.bookmarks] == ["A Student-Created Evaluation"]

    # Words are found as they are heard, over a hyphen that stays too.
    await _replace(plan, 1, "well-known, evaluation", "famous test")
    assert "Bring a famous test, please." in without_marks(plan.reading(0))
    assert not plan.unfinished([0])


async def test_a_broken_word_partly_in_a_link_is_said_once(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "t.pdf", [[("See the evalu-", 12, 600), ("ation here.", 12, 586)]])
    _add_links(path, (_link_over(path, "evalu"), "https://example/"))
    paragraph = _element("paragraph", "See the evaluation here.", 586)
    paragraph["bbox"]["t"] = 612.0
    plan = RemediationPlan(path, _structure([paragraph]), path.name, _settings())
    await plan.handle_compile_and_verify(adopt=True, whole_words=_whole("evalu-/ation"))
    assert plan.reading(0).split() == "See the <link>evalu-</link>ation here.".split()


@pytest.mark.parametrize(
    "answer, heard",
    [
        ('{"words": ["evaluation", "student-created"]}', "A student-created evaluation"),
        # One it says nothing about, and an answer that can't be read.
        ('{"words": ["student-created"]}', "A student-created evalu-ation"),
        ("I am not sure.", "A student-created evalu-ation"),
    ],
)
async def test_the_model_says_which_broken_words_are_whole(tmp_path: Path, answer: str, heard: str) -> None:
    path = _pdf(tmp_path / "t.pdf", [[("A student-", 12, 600), ("created evalu-", 12, 586), ("ation", 12, 572)]])
    paragraph = _element("paragraph", "A student-created evaluation", 572)
    paragraph["bbox"]["t"] = 612.0
    fixer = Model("fixer", lambda text: _say(answer if "evalu-/ation" in text else "Nothing more to do."))
    result = await _run(path, _structure([paragraph]), fixer, [Model("reader", lambda text: _found())])
    out = tmp_path / "out.pdf"
    await tag_pdf(path, out, result.structure_json, result.alt_texts)
    assert screen_reader_page_markdown(out)[0][0].strip() == heard


async def test_a_heading_broken_at_a_line_end_and_its_bookmark_say_the_same(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "guide.pdf", [[("A Student-", 24, 700), ("Created Evalu-", 24, 672), ("ation", 24, 644), (BODY, 12, 600)]])
    # The layout step joined two words and lost some letters.
    title = _element("heading", "A StudentCreated Ev lu tion", 644, size=24, level=1)
    title["bbox"]["t"] = 724.0
    plan = await _compiled(path, _structure([title, _element("paragraph", BODY, 600)]))
    assert [b["title"] for b in plan.bookmarks] == ["A Student-Created Evalu-ation"]
    assert plan.bookmarks_are_the_headings()
    assert (await plan.handle_replace_words(0, "Evalu-ation", "Evaluation"))["ok"]
    await plan.handle_compile_and_verify()
    assert [b["title"] for b in plan.bookmarks] == ["A Student-Created Evaluation"]
    assert plan.bookmarks_are_the_headings()


@pytest.mark.parametrize("mark, heard", [("\u2022 ", "- Official transcripts"), ("\u25a1 ", "- \u25a1 Official transcripts")])
async def test_a_box_to_tick_is_heard_and_a_bullet_is_the_list_mark(tmp_path: Path, mark: str, heard: str) -> None:
    path = _pdf(tmp_path / "t.pdf", [[("Official transcripts", 12, 600)]])
    plan = await _compiled(path, _structure([_element("list_item", "Official transcripts", 600)]))
    assert plan.handle_update_elements([{"id": 0, "actual_text": f"{mark}Official transcripts"}])["ok"]
    await plan.read_back()
    assert plan.reading(0).strip() == heard


async def test_a_reason_for_silence_silences(tmp_path: Path) -> None:
    plan = await _compiled(*_report(tmp_path))
    kind = plan.elements[1]["type"]

    async def edit(**fields: Any) -> dict[str, Any]:
        return (await run_tool(plan, "update_elements", {"edits": [{"id": 1} | fields]}))[0]

    # A model fills in every field a tool has.
    assert (await edit(silent_because="", lang="en"))["ok"] and plan.elements[1]["type"] == kind
    # What is said to be spoken and silent at once is neither.
    assert not (await edit(type="heading", silent_because="A banner."))["ok"] and plan.elements[1]["type"] == kind
    assert (await edit(silent_because="A banner."))["ok"] and plan.elements[1]["type"] == "artifact"
    # What is silent already can be given another reason.
    again = await edit(type="artifact", silent_because="It repeats on every page.")
    assert again["ok"] and "changed_nothing" not in again
    assert plan.elements[1]["silent_because"] == "It repeats on every page."


async def test_a_split_gives_each_part_the_words_of_its_own_boxes(tmp_path: Path) -> None:
    """The layout step joined a caption to the column beside it."""
    caption, column = "A picture of an eye", "Scans are not new and doctors use them"
    path = _pdf(tmp_path / "boxes.pdf", [[(caption, 12, 700), (column, 12, 500)]])
    both = _element("paragraph", f"{column} {caption}", 500)
    both["extra_bboxes"] = [_element("paragraph", caption, 700)["bbox"]]
    plan = await _compiled(path, _structure([both]))
    split = await plan.handle_split_element(
        0,
        [
            {"starts_with": "Scans are not new", "type": "paragraph"},
            {"starts_with": "A picture", "type": "paragraph"},
        ],
    )
    assert split["ok"]
    await plan.read_back()
    assert plan.reading(0).split("\n\n") == [column, caption]


@pytest.mark.parametrize("named_as", ["printed", "spoken"])
async def test_corrected_words_go_with_their_part_when_text_is_split(tmp_path: Path, named_as: str) -> None:
    """Every part said all of the corrected words, so each was heard twice."""
    first, second, third = ("Mr. Avery's motion was carried.", "The Senate adjoumed at 5:10 p.m.", "Subrnitted by A. Reyes")
    path = _pdf(tmp_path / "minutes.pdf", [[(first, 12, 700), (second, 12, 686), (third, 12, 672)]])
    whole = _element("paragraph", f"{first} {second} {third}", 672)
    whole["bbox"]["t"] = 712.0
    plan = await _compiled(path, _structure([whole]))
    right = [first, "The Senate adjourned at 5:10 p.m.", "Submitted by A. Reyes"]
    edit = {"id": 0, "actual_text": " ".join(right)}
    plan.handle_update_elements([edit])
    assert plan.handle_update_elements([edit])["ok"]
    begins = ["The Senate", "Subrnitted" if named_as == "printed" else "Submitted"]
    split = await plan.handle_split_element(
        0, [{"type": "paragraph"}, *({"starts_with": words, "type": "paragraph"} for words in begins)]
    )
    assert [part["text"] for part in split["parts"]] == right
    await plan.read_back()
    assert plan.reading(0).split("\n\n") == right


async def test_words_already_heard_are_not_put_in_their_own_place(tmp_path: Path) -> None:
    """They would be heard as one piece, with a form field between them after it all."""
    path = _with_fields(_pdf(tmp_path / "form.pdf", [[("Name:", 12, 600)]], shapes="BT /F1 12 Tf 300 600 Td (Date:) Tj ET\n"),
                        {"name": [110, 596, 280, 612], "date": [335, 596, 450, 612]})
    plan = await _compiled(path, _structure([_element("paragraph", "Name: Date:", 600)]))
    before = plan.reading(0)
    assert before.index("Name:") < before.index("[Field 0") < before.index("Date:") < before.index("[Field 1")
    same, _ = await run_tool(plan, "update_elements", {"edits": [{"id": 0, "actual_text": "Name:  Date:"}]}, pages={0})
    assert same["ok"] and same["nothing_replaced"]["elements"] == [0]
    # Other words would leave the first field behind them.
    moved = plan.handle_update_elements([{"id": 0, "actual_text": "Full name: Date:"}])
    assert moved["applied"] == 0 and "field 0" in moved["errors"][0]
    await _replace(plan, 0, "Name:", "Full name:")
    assert plan.reading(0) == before.replace("Name:", "Full name:")


async def test_a_line_the_layout_step_missed_is_an_element_of_its_own(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "lists.pdf", [[("LISTS", 12, 600), ("List of Tables", 12, 586), (BODY, 12, 400)]])
    plan = await _compiled(
        path, _structure([_element("paragraph", "List of Tables", 586), _element("paragraph", BODY, 400)])
    )
    shown = plan.serialize_page_elements(0)
    assert [e["text"] for e in shown] == ["LISTS", "List of Tables", BODY]
    assert plan.handle_update_elements([{"id": shown[0]["id"], "type": "heading", "level": 1}])["ok"]
    await plan.read_back()
    assert "# LISTS" in plan.reading(0).splitlines()


async def test_a_fixer_is_asked_once_about_what_the_layout_step_guessed(tmp_path: Path) -> None:
    """It missed two lines, and took two labels side by side for one paragraph."""
    lines = ["The student must enroll in all remaining", "coursework credits this semester."]
    labels = ("Student Signature", "Date")
    path = _pdf(
        tmp_path / "form.pdf",
        [[(BODY, 12, 600), (lines[0], 12, 500), (lines[1], 12, 486), (labels[0], 12, 300)]],
        shapes=f"BT /F1 12 Tf 400 300 Td ({labels[1]}) Tj ET\n",
    )
    signed = _element("paragraph", " ".join(labels), 300)
    signed["bbox"]["r"] = 200.0
    signed["extra_bboxes"] = [signed["bbox"] | {"l": 398.0, "r": 440.0}]
    fixer = Model("fixer", lambda _: _call(("finish", {"summary": "Nothing to do."})))
    plan = await _compiled(path, _structure([_element("paragraph", BODY, 600), signed]))
    shown = {e["text"]: e["id"] for e in plan.serialize_page_elements(0)}

    team = Fixers(plan, fixer, Reviewers(plan, [], "low"), "", "low")  # type: ignore[arg-type]
    asked, again = [[part.get("text", "") for part in await team._page_brief(0)] for _ in range(2)]
    [missed] = [text for text in asked if text.startswith("The layout step missed")]
    assert all(str(shown[line]) in missed for line in lines) and str(shown[BODY]) not in missed.split()
    [joined] = [text for text in asked if text.startswith("The layout step joined")]
    assert str(shown[" ".join(labels)]) in joined
    assert not [text for text in again if text.startswith("The layout step")]


async def test_one_split_makes_as_many_parts_as_it_is_given(tmp_path: Path) -> None:
    """A list run together as one paragraph is a list after one call."""
    terms = [("ASMFC Atlantic States Commission", 600), ("GARFO Greater Atlantic Office", 585), ("NEFSC Science Center", 570)]
    path = _pdf(tmp_path / "terms.pdf", [[(text, 12, y) for text, y in terms]])
    glossary = _element("paragraph", " ".join(text for text, _ in terms), 570)
    glossary["bbox"]["t"] = 614.0
    plan = await _compiled(path, _structure([glossary]))

    split = await plan.handle_split_element(0, [{"type": "list_item"}, {"starts_with": "GARFO", "type": "list_item"}, {"starts_with": "NEFSC", "type": "list_item"}])
    assert split["ok"] and len(split["parts"]) == 3
    await plan.read_back()
    assert plan.reading(0).split() == " ".join(f"- {text}" for text, _ in terms).split()
    assert plan.reading(0).count("- ") == 3

    unsaid = await plan.handle_split_element(0, [{"type": "list_item"}, {"type": "list_item"}])
    assert not unsaid["ok"] and "[2]" in unsaid["error"] and len(plan.elements) == 3
    wrong_order = await plan.handle_split_element(split["parts"][0]["id"], [{"type": "list_item"}, {"starts_with": "Commission", "type": "list_item"}, {"starts_with": "ASMFC", "type": "list_item"}])
    assert not wrong_order["ok"] and len(plan.elements) == 3


async def test_a_line_is_split_in_whatever_order_its_words_are_listed(tmp_path: Path) -> None:
    """The element lists them in another order than the page, whose line also
    has letters that a text recognizer made of a drawing."""
    from tests.test_table_writing import _draw

    line = [("RR NC", 510), ("Colombia", 170), ("Pakistan", 270), ("Japan", 370), ("Brazil", 440), ("Myanmar", 72)]
    path = _draw(tmp_path / "line.pdf", [line])
    words = ["Colombia", "Japan", "Brazil", "Pakistan", "Myanmar"]
    countries = _element("paragraph", " ".join(words), 700) | {
        "bbox": {"l": 70.0, "b": 696.0, "r": 560.0, "t": 712.0}
    }
    plan = await _compiled(path, _structure([countries]))
    plan.elements[0]["text"] = " ".join(words)
    split = await plan.handle_split_element(0, [{"starts_with": word, "type": "list_item"} for word in words])
    assert [part["text"] for part in split["parts"]] == words
    await plan.read_back()
    heard = [item for item in plan.reading(0).splitlines() if item]
    assert [[word for word in item.split() if word in words] for item in heard] == [[word] for word in words]


async def test_a_table_the_file_has_no_text_for_is_a_picture(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "grades.pdf", [[(BODY, 12, 700)]], shapes="72 300 250 180 re f\n")
    table = {"type": "table", "text": "", "page": 0, "num_rows": 0, "num_cols": 0, "cells": [],
             "bbox": {"l": 70.0, "b": 298.0, "r": 324.0, "t": 482.0}}
    plan = await _compiled(path, _structure([_element("paragraph", BODY, 700), table]))

    [left] = plan.unfinished([0])
    assert "no description" in left


async def test_a_reviewer_sees_empty_cells_in_their_columns(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "grid.pdf", [[("Monday", 12, 500), ("Closed", 12, 470)]])
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        pdf.pages[0].Contents = pdf.make_stream(
            b"BT /F1 12 Tf 72 500 Td (Monday) Tj ET\nBT /F1 12 Tf 200 500 Td (Open) Tj ET\n"
            b"BT /F1 12 Tf 200 470 Td (Closed) Tj ET\n"
        )
        pdf.save(path)

    def cell(row: int, col: int, text: str, left: float, y: float) -> dict[str, Any]:
        return {"row": row, "col": col, "text": text,
                "bbox": {"l": left, "b": y - 4, "r": left + 60, "t": y + 12}}

    table = {"type": "table", "text": "", "page": 0, "num_rows": 2, "num_cols": 2,
             "bbox": {"l": 70.0, "b": 460.0, "r": 300.0, "t": 516.0},
             "cells": [cell(0, 0, "Monday", 70, 500), cell(0, 1, "Open", 198, 500), cell(1, 1, "Closed", 198, 470)]}
    plan = await _compiled(path, _structure([table]))

    rows = plan.reading(0).replace("th>", "td>").split("<tr>")[1:]
    assert [row.count("<td>") for row in rows] == [2, 2]
    assert rows[1].startswith("<td></td><td>Closed</td>")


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


async def test_a_fixer_is_told_when_the_file_gives_a_heading_another_level(tmp_path: Path) -> None:
    """A folded flyer has its cover, with the title, on the last panel."""
    path = _pdf(tmp_path / "flyer.pdf", [[(NOTICE, 14, 700), (BODY, 12, 600), (TITLE, 24, 400)]])
    plan = await _compiled(
        path,
        _structure(
            [
                _element("heading", NOTICE, 700, size=14, level=2),
                _element("paragraph", BODY, 600),
                _element("heading", TITLE, 400, size=24, level=1),
            ]
        ),
    )

    def told() -> list[str | None]:
        return [h.get("level_in_the_file") for h in plan.handle_get_document_map()["headings"]]

    assert plan.reading(0).lstrip().startswith(f"# {NOTICE}")
    [section, title] = told()
    assert section and section.startswith("1,") and title is None

    section_id, body_id, title_id = [eid for eid, _ in plan.page_elements(0)]
    # So is one who sets that level, and the reviewer who would ask for it.
    set_again = plan.handle_update_elements([{"id": section_id, "level": 2}, {"id": title_id, "level": 1}])
    assert set_again["ok"] and len(set_again["level_in_the_file"]) == 1
    assert NOTICE in plan.held_levels_note() and TITLE not in plan.held_levels_note()
    plan.handle_reorder_page(0, [title_id, section_id, body_id])
    await plan.read_back()
    assert told() == [None, None]
    assert f"## {NOTICE}" in plan.reading(0)
    assert not plan.held_levels_note()
    assert "level_in_the_file" not in plan.handle_update_elements([{"id": section_id, "level": 2}])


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

    split = await plan.handle_split_element(only, [{"type": "heading", "level": 2}, {"starts_with": "The survey", "type": "paragraph"}])
    await plan.handle_compile_and_verify()
    assert [h["text"] for h in plan.outline()] == ["Findings"]

    merged = plan.handle_merge_elements([*(part["id"] for part in split["parts"])], "paragraph")
    assert merged["ok"]
    await plan.handle_compile_and_verify()
    assert plan.outline() == []
    assert joined in plan.reading(0)


async def test_splitting_text_laid_out_in_two_places_gives_each_half_its_own(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "side.pdf", [[(TITLE, 24, 700), ("x", 12, 100)]])
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        pdf.pages[0].Contents = pdf.make_stream(
            b"BT /F1 12 Tf 72 600 Td (Attendance and lateness) Tj ET\n"
            b"BT /F1 12 Tf 300 600 Td (Attendance is required in) Tj ET\n"
            b"BT /F1 12 Tf 300 585 Td (every class. Ask if unsure.) Tj ET\n"
        )
        pdf.save(path)
    label, body = "Attendance and lateness", "Attendance is required in every class. Ask if unsure."
    joined = _element("paragraph", f"{label} {body}", 600)
    joined["bbox"] = {"l": 70.0, "b": 596.0, "r": 220.0, "t": 612.0}
    joined["extra_bboxes"] = [{"l": 298.0, "b": 581.0, "r": 500.0, "t": 612.0}]
    plan = await _compiled(path, _structure([joined]))

    split = await plan.handle_split_element(0, [{"type": "heading", "level": 1}, {"starts_with": "Attendance is required", "type": "paragraph"}])
    await plan.read_back()
    assert " ".join(plan.reading(0).split()) == f"# {label} {body}"

    # Cut in the middle of a line.
    await plan.handle_split_element(split["parts"][1]["id"], [{"type": "paragraph"}, {"starts_with": "Ask if unsure", "type": "note"}])
    await plan.read_back()
    assert " ".join(plan.reading(0).split()) == f"# {label} {body}"
    assert [e["type"] for _, e in plan.page_elements(0)] == ["heading", "paragraph", "note"]

    # The same in one call, each part of its own type.
    again = _element("paragraph", f"{label} {body}", 600)
    again["bbox"], again["extra_bboxes"] = dict(joined["bbox"]), list(joined["extra_bboxes"])
    once = await _compiled(path, _structure([again]))
    parts = [
        {"type": "heading", "level": 1},
        {"starts_with": "Attendance is required", "type": "paragraph"},
        {"starts_with": "Ask if unsure", "type": "note"},
    ]
    assert (await once.handle_split_element(0, parts))["ok"]
    assert [e["type"] for _, e in once.page_elements(0)] == ["heading", "paragraph", "note"]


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


async def test_a_printed_dash_is_not_taken_for_a_list_item(tmp_path: Path) -> None:
    """A list nobody marked as one would read just like one that is."""
    lines = ["- Bring a rope", "- Bring a lamp", "# 5 is the last boat"]
    path = _pdf(tmp_path / "dash.pdf", [[(text, 12, 600 - 40 * n) for n, text in enumerate(lines)]])
    kinds = ["paragraph", "list_item", "paragraph"]
    plan = await _compiled(
        path,
        _structure([_element(kind, text, 600 - 40 * n) for n, (kind, text) in enumerate(zip(kinds, lines))]),
    )
    assert plan.reading(0).split("\n\n") == ["\\- Bring a rope", "- Bring a lamp", "\\# 5 is the last boat"]
    assert not plan.outline()
    assert not plan.undecided_lines(0)


async def test_elements_joined_keep_what_each_was_spoken_as(tmp_path: Path) -> None:
    spanish = "Hasta luego dijo el capitan"
    path = _pdf(tmp_path / "join.pdf", [[(BODY, 12, 600), (NOTICE, 12, 500), (spanish, 12, 400)]])

    async def made() -> RemediationPlan:
        return await _compiled(
            path,
            _structure(
                [
                    _element("paragraph", BODY, 600),
                    _element("paragraph", NOTICE, 500),
                    _element("paragraph", spanish, 400, lang="es"),
                ]
            ),
        )

    plan = await made()
    first_word = NOTICE.split()[0]
    for _ in range(2):  # Asked about once, as it leaves out a word.
        replaced = await plan.handle_replace_words(1, first_word, "Notice:")
    assert replaced["ok"], replaced
    assert plan.handle_merge_elements([0, 1, 2])["ok"]
    await plan.read_back()
    spoken = " ".join(plan.reading(0).split())
    assert BODY in spoken and "Notice:" in spoken and f"<lang es>{spanish}</lang>" in spoken

    # One joined to itself is still there.
    plan = await made()
    before = plan.reading(0)
    assert not plan.handle_merge_elements([1, 1], "list_item")["ok"]
    await plan.read_back()
    assert plan.reading(0) == before

    # Text in place of one of them does not take the place of the others.
    plan = await made()
    plan.structure["elements"][1]["actual_text"] = "A notice."
    assert plan.handle_merge_elements([1, 0])["ok"]
    await plan.read_back()
    assert f"A notice. {BODY}" in " ".join(plan.reading(0).split())


async def test_a_paragraph_joined_to_one_that_runs_overleaf_runs_overleaf(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "over.pdf", [[(BODY, 12, 600), ("and then the boats", 12, 80)], [("went home.", 12, 700)]])
    ref = {"continued_ref": "#/texts/1"}
    plan = await _compiled(
        path,
        _structure(
            [
                _element("paragraph", BODY, 600),
                _element("paragraph", "and then the boats", 80, **ref),
                _element("paragraph", "went home.", 700, page=1, continuation=True, **ref),
            ],
            pages=2,
        ),
    )
    first, second = (e["id"] for e in plan.serialize_page_elements(0))
    assert plan.handle_merge_elements([first, second])["ok"]
    [joined] = plan.serialize_page_elements(0)
    [rest] = plan.serialize_page_elements(1)
    assert joined["continues_on_next_page"] and rest["continued_from_page_before"]
    assert "continued_from_page_before" not in joined and "continues_on_next_page" not in rest
    tagged = plan.export_clean_plan()[0]["elements"]
    assert [e["continuation"] for e in tagged] == [False, True]
    assert len({e["continued_ref"] for e in tagged}) == 1


async def test_a_fixer_cannot_touch_another_fixers_page(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "two.pdf", [[(BODY, 12, 600)], [(NOTICE, 12, 600)]])
    plan = await _compiled(
        path,
        _structure([_element("paragraph", BODY, 600), _element("paragraph", NOTICE, 600, page=1)], pages=2),
    )
    [(other, _)] = plan.page_elements(1)
    with pytest.raises(ToolError):
        await run_tool(plan, "update_elements", {"edits": [{"id": other, "type": "note"}]}, pages=[0])
    # Looking changes nothing.
    assert (await run_tool(plan, "inspect_pages", {"pages": [2]}, pages=[0]))[1]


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
    assert plan.tables_without_row_headers(0) == [table_id]
    for header_cols in (0, 1):
        assert plan.handle_update_table(table_id, header_cols=header_cols)["ok"]
        assert plan.tables_without_row_headers(0) == []
    for cell in plan.page_elements(0)[0][1]["cells"]:
        cell.pop("row_header")
        cell.pop("header_given")

    assert plan.handle_update_table(table_id, is_layout_table=True)["ok"]
    await plan.handle_compile_and_verify()
    assert "<th" not in plan.reading(0) and "Alice" in plan.reading(0)
    assert plan.tables_without_row_headers(0) == []


async def test_single_cells_can_be_changed(tmp_path: Path) -> None:
    rows = [("Day", 72, 700), ("Topic", 272, 700), ("martes", 72, 680), ("NO CLASS", 372, 660)]
    path = _pdf(tmp_path / "calendar.pdf", [[]])
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        drawn = "".join(f"BT /F1 12 Tf {x} {y} Td ({text}) Tj ET\n" for text, x, y in rows)
        pdf.pages[0].Contents = pdf.make_stream(drawn.encode())
        pdf.save(path)
    places = [(0, 0), (0, 1), (1, 0), (2, 2)]
    table = {
        "type": "table",
        "page": 0,
        "bbox": {"l": 70.0, "b": 656.0, "r": 440.0, "t": 712.0},
        "num_rows": 3,
        "num_cols": 3,
        "cells": [
            {
                "row": row,
                "col": col,
                "text": text,
                "bbox": {"l": x - 2.0, "b": y - 4.0, "r": x + 60.0, "t": y + 12.0},
            }
            for (row, col), (text, x, y) in zip(places, rows)
        ],
    }
    plan = await _compiled(path, _structure([table]))
    [(table_id, _)] = plan.page_elements(0)

    changed = plan.handle_update_cells(
        table_id,
        [
            {"row": 0, "header": "column"},
            {"row": 1, "col": 0, "lang": "es"},
            {"row": 2, "col": 1, "col_span": 2},
        ],
    )
    assert [c["text"] for c in changed["changed"]] == ["Day", "Topic", "", "martes", "NO CLASS"]
    await plan.read_back()
    spoken = plan.reading(0)
    assert "<th>Day</th>" in spoken and "<th>Topic</th>" in spoken
    assert '<td lang="es">martes</td>' in spoken
    assert '<td></td><td colspan="2">NO CLASS</td>' in spoken

    refused = plan.handle_update_cells(table_id, [{"row": 2, "col": 2, "col_span": 4}, {"row": 9}])
    assert not refused["ok"] and refused["changed"] == []


async def test_a_phrase_in_another_language_is_marked_where_it_stands(tmp_path: Path) -> None:
    text = "The final exam and a Conversemos talk close the course."
    path = _pdf(tmp_path / "phrase.pdf", [[(text, 12, 600), ("Exam + Repaso final", 12, 400)]])
    table = {
        "type": "table",
        "page": 0,
        "bbox": {"l": 70.0, "b": 396.0, "r": 340.0, "t": 412.0},
        "num_rows": 1,
        "num_cols": 1,
        "cells": [{"row": 0, "col": 0, "text": "Exam + Repaso final", "bbox": {"l": 70.0, "b": 396.0, "r": 340.0, "t": 412.0}}],
    }
    plan = await _compiled(path, _structure([_element("paragraph", text, 600), table]))
    assert (await plan.handle_mark_language(0, "Conversemos", "es"))["ok"]
    assert (await plan.handle_mark_language(1, "Repaso final", "es", 0, 0))["ok"]
    assert not (await plan.handle_mark_language(0, "Hasta luego", "es"))["ok"]
    # One cell has the words, so there is no need to say which.
    assert (await plan.handle_mark_language(1, "Repaso final", "es"))["ok"]
    checked = await plan.handle_compile_and_verify()

    spoken = plan.reading(0)
    assert "and a <lang es>Conversemos</lang> talk" in spoken
    assert "Exam + <lang es>Repaso final</lang>" in spoken
    assert text in without_marks(spoken)
    assert checked["visual_fidelity"]["zero_diff"]

    assert (await plan.handle_mark_language(0, "Conversemos", ""))["ok"]
    await plan.read_back()
    assert text in plan.reading(0)


FRENCH = "Le changement 4 long terme des savoirs"


@pytest.mark.parametrize("mark_first", [True, False], ids=["marked first", "replaced first"])
@pytest.mark.parametrize("spoken", ["à", "", None], ids=["other words", "silent", "a link"])
@pytest.mark.parametrize("cell", [False, True], ids=["paragraph", "cell"])
async def test_words_marked_as_another_language_keep_their_order_around_what_is_in_them(
    tmp_path: Path, cell: bool, spoken: str | None, mark_first: bool
) -> None:
    """Corrected words, and links, were read after the passage they are in."""
    text = f"Godoy: {FRENCH}. In print."
    path = _pdf(tmp_path / "french.pdf", [[(text, 12, 600)]])
    if spoken is None:
        assert _link_over(path, "4")
    where = _element("paragraph", text, 600)
    if cell:
        held = {"row": 0, "col": 0, "text": text, "bbox": where["bbox"]}
        where = {**where, "type": "table", "text": "", "num_rows": 1, "num_cols": 1, "cells": [held]}
    plan = await _compiled(path, _structure([where]))
    at = (0, 0) if cell else (None, None)

    async def mark(words: str = FRENCH) -> dict[str, Any]:
        return await plan.handle_mark_language(0, words, "fr", *at)

    if mark_first:
        assert (await mark())["ok"]
    if spoken is not None:
        assert (await plan.handle_replace_words(0, "4", spoken, *at))["ok"]
    if not mark_first:
        # As it is spoken now, which is how whoever marks it reads it.
        assert (await mark(FRENCH.replace("4 ", f"{spoken} ".lstrip()) if spoken else FRENCH))["ok"]
    checked = await plan.handle_compile_and_verify()
    if spoken:
        assert (await plan.handle_replace_words(0, "savoirs", "SAVOIRS", *at))["ok"]
        assert (await mark(FRENCH.replace("4", spoken).replace("savoirs", "SAVOIRS")))["ok"]
        assert (await plan.handle_replace_words(0, "SAVOIRS", "savoirs", *at))["ok"]
        checked = await plan.handle_compile_and_verify()
    said = FRENCH if spoken is None else " ".join(FRENCH.replace("4", spoken).split())
    read = " ".join(plan.reading(0).split())
    assert f"Godoy: {said}. In print." in " ".join(without_marks(read).split())
    if spoken is not None:
        assert f"<lang fr>{said}.</lang>" in read.replace("</lang>.", ".</lang>")
    assert checked["visual_fidelity"]["zero_diff"] and not checked["verapdf"]["failed_rules"]


@pytest.mark.parametrize("cell", [False, True], ids=["paragraph", "cell"])
async def test_giving_all_the_words_does_not_undo_a_language_mark_unsaid(tmp_path: Path, cell: bool) -> None:
    """One fixer gave the element its words, the next marked its French, and each undid the other."""
    text = f"Effects- {FRENCH}"
    path = _pdf(tmp_path / "undone.pdf", [[(text, 12, 600)]])
    where = _element("paragraph", text, 600)
    if cell:
        held = {"row": 0, "col": 0, "text": text, "bbox": where["bbox"]}
        where = {**where, "type": "table", "text": "", "num_rows": 1, "num_cols": 1, "cells": [held]}
    plan = await _compiled(path, _structure([where]))
    at = {"row": 0, "col": 0} if cell else {}

    async def give(words: str) -> dict[str, Any]:
        name, held_in = ("update_cells", "cells") if cell else ("update_elements", "edits")
        edit = {"actual_text": words} | (at or {"id": 0})
        return (await run_tool(plan, name, {held_in: [edit]} | ({"id": 0} if cell else {})))[0]

    french = {"id": 0, "words": FRENCH, "lang": "fr"} | at
    assert (await give(text.replace("Effects-", "Effects=")))["ok"]
    refused, _ = await run_tool(plan, "mark_language", french)
    assert not refused["ok"] and '"Effects-" is now "Effects="' in refused["error"]
    assert (await give(""))["ok"]
    assert (await run_tool(plan, "mark_language", french))[0]["ok"]
    assert "replace_words" in str(await give(text.replace("Effects-", "Effects=")))
    assert (await run_tool(plan, "replace_words", {"id": 0, "words": "Effects-", "spoken": "Effects="} | at))[0]["ok"]
    await plan.read_back()
    assert f"Effects= <lang fr>{FRENCH}</lang>" in " ".join(plan.reading(0).split())


async def test_part_of_words_spoken_as_one_piece_cannot_be_changed_by_itself(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "piece.pdf", [[(FRENCH, 12, 600)]])
    plan = await _compiled(path, _structure([_element("paragraph", FRENCH, 600)]))
    assert (await plan.handle_replace_words(0, "changement 4 long", "changement à long"))["ok"]
    for tried in (plan.handle_mark_language(0, "long", "fr"), plan.handle_replace_words(0, "4", "à")):
        result = await tried
        assert not result["ok"] and '"changement 4 long"' in result["error"]
    # All of it can be, and more than it: what is said last is said once.
    assert (await plan.handle_replace_words(0, "Le changement 4 long terme", "Le changement à long terme"))["ok"]
    await plan.read_back()
    assert plan.reading(0).split() == FRENCH.replace("4", "à").split()


async def test_a_described_picture_is_not_reported_until_the_next_full_check(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "picture.pdf", [[(BODY, 12, 700)]], shapes="80 500 90 90 re f\n")
    box = {"l": 78.0, "b": 498.0, "r": 172.0, "t": 592.0}
    figure = {"type": "figure", "text": "", "page": 0, "bbox": box, "figure_index": 0}
    plan = await _compiled(path, _structure([_element("paragraph", BODY, 700), figure]))
    assert [p.kind for p in plan.found_by_checks()] == ["picture"]

    plan.handle_update_elements([{"id": 1, "alt_text": "A black square"}])
    await plan.read_back()
    assert plan.found_by_checks() == []


def _over_two_pages(tmp_path: Path) -> tuple[Path, dict[str, Any], str, str]:
    first, rest = "The drought of the sixties was the worst", "of any on record for the basin."
    path = _pdf(tmp_path / "over.pdf", [[(BODY, 12, 600), (first, 12, 80)], [(rest, 12, 700), (NOTICE, 12, 500)]])
    whole = {**_element("paragraph", f"{first} {rest}", 80), "continued_ref": "#/texts/1"}
    later = {**_element("paragraph", f"{first} {rest}", 700, page=1), "continued_ref": "#/texts/1", "continuation": True}
    return (
        path,
        _structure([_element("paragraph", BODY, 600), whole, later, _element("paragraph", NOTICE, 500, page=1)]),
        first,
        rest,
    )


async def test_replacing_words_on_one_page_leaves_the_rest_of_the_paragraph(tmp_path: Path) -> None:
    path, structure, first, rest = _over_two_pages(tmp_path)
    plan = await _compiled(path, structure)
    assert [plan._by_id()[i]["text"] for i in (1, 2)] == [first, rest]

    plan.handle_update_elements([{"id": 1, "actual_text": "The drought of the sixties was clearly the worst"}])
    await plan.read_back()
    assert "The drought of the sixties was clearly the worst" in plan.reading(0) and first not in plan.reading(0)
    assert rest in plan.reading(1)

    plan.handle_update_elements([{"id": 2, "actual_text": "on record for this basin."}])
    checked = await plan.handle_compile_and_verify()
    assert "The drought of the sixties was clearly the worst" in plan.reading(0)
    assert "on record for this basin." in plan.reading(1) and rest not in plan.reading(1)
    assert CONTINUES in plan.reading(0) and f"{CONTINUED} on record" in plan.reading(1)
    assert checked["visual_fidelity"]["zero_diff"]


async def test_what_follows_a_paragraph_that_runs_over_a_page_is_read_apart_from_it(tmp_path: Path) -> None:
    path, structure, first, rest = _over_two_pages(tmp_path)
    plan = await _compiled(path, structure)
    plan.handle_reorder_page(0, [1, 0])
    await plan.read_back()
    assert f"{first} {CONTINUES}\n\n{BODY}" in plan.reading(0)
    assert f"{rest}\n\n{NOTICE}" in plan.reading(1)


@pytest.mark.parametrize("kind", ["paragraph", "list_item"])
async def test_text_that_runs_over_a_page_is_shown_on_each_page_it_is_on(tmp_path: Path, kind: str) -> None:
    """It is one thing, heard whole before anything else on its second page, so
    whoever reads that page alone is told so, and so is whoever orders it."""
    path, structure, first, rest = _over_two_pages(tmp_path)
    plan = await _compiled(path, structure)
    plan.handle_update_elements([{"id": i, "type": kind} for i in (1, 2)])
    ordered = plan.handle_reorder_page(1, [3, 2])
    assert ordered["heard_with_the_page_before"] == [2]
    assert "heard_with_the_page_before" not in plan.handle_reorder_page(0, [0, 1])
    await plan.read_back()
    assert plan.reading(0).rstrip().endswith(f"{first} {CONTINUES}") and rest not in plan.reading(0)
    begins = f"{LIST_CONTINUED}\n\n" if kind == "list_item" else ""
    assert plan.reading(1).lstrip().startswith(f"{begins}{CONTINUED} {rest}\n\n")
    assert without_marks(plan.reading(1)).split() == f"{rest} {NOTICE}".split()


def test_a_link_or_language_that_runs_over_a_page_is_marked_on_both() -> None:
    assert _by_page("Ver <lang es><link>el \ufdd24\ufdd2sitio</link></lang> hoy", 3) == [
        (3, "Ver <lang es><link>el </link></lang>"),
        (4, "<lang es><link>sitio</link></lang> hoy"),
    ]
    assert _by_page("<lang es>\ufdd24\ufdd2hoy</lang>", 3) == [(3, ""), (4, "<lang es>hoy</lang>")]


async def test_part_of_a_paragraph_can_be_split_off_or_made_something_else(tmp_path: Path) -> None:
    path, structure, first, rest = _over_two_pages(tmp_path)
    plan = await _compiled(path, structure)
    await plan.handle_split_element(2, [{"type": "paragraph"}, {"starts_with": "for the basin.", "type": "paragraph"}])
    await plan.read_back()
    assert "of any on record\n\nfor the basin." in plan.reading(1)
    assert first in plan.reading(0)

    plan = await _compiled(path, structure)
    plan.handle_update_elements([{"id": 2, "type": "heading", "level": 2}])
    await plan.read_back()
    assert f"# {rest}" in plan.reading(1) and first in plan.reading(0)
    assert "#" not in plan.reading(0)


async def test_text_wrongly_joined_to_the_page_before_can_stand_on_its_own(tmp_path: Path) -> None:
    """The rest of a paragraph is read before anything else on its page, so
    text that was never the rest of one is read above its own heading."""
    first, rest = "Come to all four sessions.", "Earn a badge by doing the following."
    path = _pdf(tmp_path / "badge.pdf", [[(first, 12, 80)], [(TITLE, 24, 700), (rest, 12, 600)]])
    joined = {"continued_ref": "#/texts/0"}
    plan = await _compiled(
        path,
        _structure(
            [
                {**_element("paragraph", f"{first} {rest}", 80), **joined},
                _element("heading", TITLE, 700, page=1, size=24, level=1),
                {**_element("paragraph", f"{first} {rest}", 600, page=1), **joined, "continuation": True},
            ],
            pages=2,
        ),
    )
    ids = {elem["text"]: eid for page in (0, 1) for eid, elem in plan.page_elements(page)}
    plan.handle_reorder_page(1, [ids[TITLE], ids[rest]])
    await plan.read_back()
    assert plan.reading(1).index(rest) < plan.reading(1).index(TITLE)

    assert plan.handle_update_elements([{"id": ids[rest], "continued_from_page_before": False}])["ok"]
    await plan.read_back()
    assert plan.reading(1).index(TITLE) < plan.reading(1).index(rest)
    assert first in plan.reading(0) and rest not in plan.reading(0)
    assert not plan.handle_update_elements([{"id": ids[first], "continued_from_page_before": False}])["ok"]


@pytest.mark.parametrize("source", ["", "Source: the harbor office, 2024."])
@pytest.mark.parametrize("side", [0, 2])
async def test_text_can_go_on_past_a_page_with_none_of_it(tmp_path: Path, side: int, source: str) -> None:
    """Such as one filled by a chart, with or without a line on where it is from."""
    first, rest = "The boats were counted in May, and", "again in June when the ferries came."
    lines = [[(first, 12, 80)], [(source, 12, 80)] if source else [], [(rest, 12, 700), (BODY, 12, 600)]]
    path = _pdf(tmp_path / "chart.pdf", lines)
    elements = [
        _element("paragraph", text, y, page=page) for page, texts in enumerate(lines) for text, _, y in texts
    ]
    plan = await _compiled(path, _structure(elements, pages=3))
    ids = {elem["text"]: eid for page in range(3) for eid, elem in plan.page_elements(page)}
    edit = {"id": ids[first], "continues_on_next_page": True} if side == 0 else {
        "id": ids[rest], "continued_from_page_before": True
    }
    if source:
        # Until someone says that what is there stands alone, it is the next text.
        [joined] = plan.handle_update_elements([edit])["joined"]
        assert joined["joined_to"] == ids[source]
        apart = {"id": ids[source], "continued_from_page_before": False, "continues_on_next_page": False}
        assert plan.handle_update_elements([apart])["ok"]
    [joined] = plan.handle_update_elements([edit])["joined"]
    assert (joined["page_ends"], joined["next_page_begins"]) == (first, rest) and joined["passed_over_pages"] == [2]
    checked = await plan.handle_compile_and_verify()
    assert plan.reading(0).endswith(f"{first} {CONTINUES}") and plan.reading(2).startswith(f"{CONTINUED} {rest}")
    assert plan.reading(1) == source
    assert not checked["verapdf"]["failed_rules"]


async def test_text_can_be_joined_to_the_page_before(tmp_path: Path) -> None:
    """A layout step that parted a reference at the end of a page leaves two."""
    first, rest = "Benbunan-Fich, R. The ethics of online research: from A/B", "testing to C/D experimentation."
    path = _pdf(tmp_path / "ref.pdf", [[(TITLE, 24, 700), (first, 12, 80)], [(rest, 12, 700), (BODY, 12, 600)]])
    plan = await _compiled(
        path,
        _structure(
            [
                _element("heading", TITLE, 700, size=24, level=1),
                _element("paragraph", first, 80),
                _element("paragraph", rest, 700, page=1),
                _element("paragraph", BODY, 600, page=1),
            ],
            pages=2,
        ),
    )
    assert plan.handle_update_elements([{"id": 2, "continued_from_page_before": True}])["ok"]
    taken = plan.handle_update_elements([{"id": 3, "continued_from_page_before": True}])
    assert not taken["ok"] and "2" in taken["errors"][0]
    checked = await plan.handle_compile_and_verify()
    assert f"{first} {CONTINUES}" in plan.reading(0) and f"{CONTINUED} {rest}" in plan.reading(1)
    assert CONTINUED not in plan.reading(1).split(rest)[1]
    assert not checked["verapdf"]["failed_rules"]

    assert plan.handle_update_elements([{"id": 2, "continued_from_page_before": False}])["ok"]
    await plan.read_back()
    assert CONTINUES not in plan.reading(0) and rest in plan.reading(1)

    # The rest of a list item is a part of that item, whatever it was taken for.
    plan.handle_update_elements([{"id": 1, "type": "list_item"}])
    done = plan.handle_update_elements([{"id": 2, "continued_from_page_before": True}])
    assert done["joined"] == [{"id": 2, "joined_to": 1, "page_ends": first, "next_page_begins": rest}]
    await plan.read_back()
    assert f"- {first} {CONTINUES}" in plan.reading(0) and f"{CONTINUED} {rest}" in plan.reading(1)

    # The fixer of the page it begins on can say so too, and that it doesn't.
    assert plan.handle_update_elements([{"id": 1, "continues_on_next_page": False}])["ok"]
    await plan.read_back()
    assert CONTINUES not in plan.reading(0) and CONTINUED not in plan.reading(1)
    [joined] = plan.handle_update_elements([{"id": 1, "continues_on_next_page": True}])["joined"]
    assert joined == {"id": 1, "joined_to": 2, "page_ends": first, "next_page_begins": rest}
    await plan.read_back()
    assert f"- {first} {CONTINUES}" in plan.reading(0) and f"{CONTINUED} {rest}" in plan.reading(1)
    assert not plan.handle_update_elements([{"id": 3, "continues_on_next_page": True}])["ok"]

    # Whoever has only the next page can take the rest for a paragraph.
    assert plan.handle_update_elements([{"id": 2, "type": "paragraph"}])["ok"]
    await plan.read_back()
    assert f"- {first} {CONTINUES}" in plan.reading(0) and f"{CONTINUED} {rest}" in plan.reading(1)
    # A heading is something else, and begins there.
    assert plan.handle_update_elements([{"id": 2, "type": "heading", "level": 2}])["ok"]
    assert not any("continue" in key for key in plan.serialize_page_elements(1)[0])
    await plan.read_back()
    assert CONTINUES not in plan.reading(0) and f"## {rest}" in plan.reading(1)
    plan.handle_update_elements([{"id": 2, "type": "paragraph"}])

    # A note goes on from a note, and that page has none.
    plan.handle_update_elements([{"id": 3, "type": "note"}])
    assert not plan.handle_update_elements([{"id": 3, "continued_from_page_before": True}])["ok"]


async def test_a_picture_nobody_hears_is_reported(tmp_path: Path) -> None:
    """A logo set in type, which another element already holds as silent text."""
    path = _pdf(tmp_path / "logo.pdf", [[(BODY, 12, 700), ("1 3", 24, 500)]])
    box = {"l": 70.0, "b": 494.0, "r": 120.0, "t": 526.0}
    silent = _element("artifact", "1 3", 500, size=24) | {"bbox": box}
    logo = {"type": "figure", "text": "", "page": 0, "bbox": box, "figure_index": 0}
    plan = await _compiled(path, _structure([_element("paragraph", BODY, 700), silent, logo]))
    plan.handle_update_elements([{"id": 2, "alt_text": "Springer logo", "decorative": False}])
    await plan.read_back()
    assert "Springer logo" not in plan.reading(0)
    [problem] = [p for p in plan.found_by_checks() if p.kind == "picture"]
    assert problem.quote == "Springer logo"
    assert plan.unfinished([0])

    assert plan.handle_update_elements([{"id": 2, "text_in_description": True}])["ok"]
    await plan.read_back()
    assert "Springer logo" in plan.reading(0) and "1 3" not in plan.reading(0)
    assert not plan.found_by_checks() and not plan.unfinished([0])


def _scan(path: Path) -> Path:
    """A page that is one picture, with text recognized for its first line only."""
    from PIL import Image, ImageDraw

    page = Image.new("RGB", (612, 792), "white")
    for y, text in ((180, BODY), (380, NOTICE)):
        ImageDraw.Draw(page).text((72, y), text, fill="black")
    _pdf(path, [[]])
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        image = pdf.make_stream(page.tobytes())
        image.Type, image.Subtype = pikepdf.Name.XObject, pikepdf.Name.Image
        image.Width, image.Height, image.BitsPerComponent = 612, 792, 8
        image.ColorSpace = pikepdf.Name.DeviceRGB
        pdf.pages[0].Resources.XObject = pikepdf.Dictionary(Im0=image)
        pdf.pages[0].Contents = pdf.make_stream(
            f"q 612 0 0 792 0 0 cm /Im0 Do Q\nBT 3 Tr /F1 12 Tf 72 600 Td ({BODY}) Tj ET\n".encode()
        )
        pdf.save(path)
    return path


def _with_shadow(path: Path) -> Path:
    """The same page, with its picture smaller, on a wider one that is see-through."""
    _scan(path)
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        shadow = pdf.make_stream(bytes(12))
        shadow.Type, shadow.Subtype = pikepdf.Name.XObject, pikepdf.Name.Image
        shadow.Width, shadow.Height, shadow.BitsPerComponent = 2, 2, 8
        shadow.ColorSpace = pikepdf.Name.DeviceRGB
        shadow.SMask = pdf.make_stream(
            bytes([40] * 4), Type=pikepdf.Name.XObject, Subtype=pikepdf.Name.Image, Width=2, Height=2,
            BitsPerComponent=8, ColorSpace=pikepdf.Name.DeviceGray,
        )
        pdf.pages[0].Resources.XObject.Im1 = shadow
        pdf.pages[0].Contents = pdf.make_stream(
            b"q 612 0 0 792 0 0 cm /Im1 Do Q\nq 306 0 0 792 0 0 cm /Im0 Do Q\n"
            + f"BT 3 Tr /F1 12 Tf 72 600 Td ({BODY}) Tj ET\n".encode()
        )
        pdf.save(path)
    return path


async def test_a_box_that_runs_off_a_picture_onto_its_shadow_is_heard(tmp_path: Path) -> None:
    plan = await _compiled(_with_shadow(tmp_path / "shadow.pdf"), _structure([_element("paragraph", BODY, 600)]))
    # Most of the box is beside the picture, which ends at 500 of 1000.
    assert plan.handle_speak_drawn_words(0, [440, 470, 620, 500], NOTICE, "paragraph", None, 0)["ok"]
    checked = await plan.handle_compile_and_verify()
    assert NOTICE in plan.reading(0) and not plan.unfinished([0])
    assert checked["visual_fidelity"]["zero_diff"] and not checked["verapdf"]["failed_rules"]


async def test_a_fixer_is_told_at_once_and_once_of_words_the_file_does_not_say(tmp_path: Path) -> None:
    plan = await _compiled(_with_shadow(tmp_path / "shadow.pdf"), _structure([_element("paragraph", BODY, 600)]))
    beside = ("add_drawn_element", {"page": 1, "box": [700, 470, 900, 500], "type": "paragraph", "spoken": NOTICE})
    kinds = iter(["note", "paragraph"])
    turns = iter([_call(beside), *(_call(("update_elements", {"edits": [{"id": 0, "type": kind}]})) for kind in kinds)])
    fixer = Model("fixer", lambda _: next(turns, None) or _say("Done."))
    await Fixers(plan, fixer, Reviewers(plan, [], "low"), "", "low").fix((0,))  # type: ignore[arg-type]
    [silent] = plan.given_but_unheard(0)
    assert [sent.count(silent) for sent in fixer.sent[:4]] == [0, 1, 1, 1]


async def test_words_that_text_recognition_missed_on_a_scan_can_be_added(tmp_path: Path) -> None:
    plan = await _compiled(_scan(tmp_path / "scan.pdf"), _structure([_element("paragraph", BODY, 600)]))
    assert BODY in plan.reading(0) and NOTICE not in plan.reading(0)

    # From the top left, out of 1000: the second line, at 380 of 792 points.
    box = [100, 470, 620, 500]
    assert plan.handle_speak_drawn_words(0, box, NOTICE, "heading", 1, 0)["ok"]
    checked = await plan.handle_compile_and_verify()
    assert plan.reading(0).index(BODY) < plan.reading(0).index(f"# {NOTICE}")
    assert plan.reading(0).count(NOTICE) == 1
    assert checked["visual_fidelity"]["zero_diff"]


async def test_a_table_header_can_head_its_section_as_well(tmp_path: Path) -> None:
    beside = _beside(("Sample", 600), ("Come on time.", 580))
    path = _pdf(tmp_path / "policies.pdf", [[(TITLE, 24, 700), ("Policies", 12, 600), ("Attendance", 12, 580)]], shapes=beside)
    rows = [_element("paragraph", text, y) for text, y in (("Policies Sample", 600), ("Attendance Come on time.", 580))]
    plan = await _compiled(path, _structure([_element("heading", TITLE, 700, size=24, level=1), *rows]))
    html = "<table><tr><th>Policies</th><th>Sample</th></tr><tr><td>Attendance</td><td>Come on time.</td></tr></table>"
    table = (await plan.handle_write_table([1, 2], html))["id"]
    args = {"id": table, "cells": [{"row": 0, "col": 0, "heading": 2}]}
    assert (await run_tool(plan, "update_cells", args, pages=[0]))[0]["ok"]
    checked = await plan.handle_compile_and_verify()
    assert [heading["text"] for heading in plan.outline()] == [TITLE, "Policies"]
    assert "<th><h2>Policies</h2></th><th>Sample</th>" in plan.reading(0)
    assert not checked["verapdf"]["failed_rules"]

    # Its bookmark says what the cell does.
    assert (await plan.handle_replace_words(table, "Policies", "POLICIES", 0, 0))["ok"]
    await plan.handle_compile_and_verify()
    assert [bookmark["title"] for bookmark in plan.bookmarks] == [TITLE, "POLICIES"]
    assert plan.bookmarks_are_the_headings()

    apart = plan.handle_take_apart_table(table, [0])
    assert [part["type"] for part in apart["elements"]] == ["heading", "paragraph", "table"]


async def test_one_cell_can_be_set_out_without_writing_the_table_again(tmp_path: Path) -> None:
    lines = [("Sample 1", 600), ("Come on time.", 580), ("Bring:", 560), ("a pen", 540), ("a notebook", 520)]
    beside = _beside(*lines, ("Ask for help.", 480))
    path = _pdf(tmp_path / "cell.pdf", [[(TITLE, 24, 700), ("Attendance", 12, 600), ("Support", 12, 480)]], shapes=beside)
    said = " ".join(text for text, _ in lines)
    tall = {"l": 70.0, "b": 516.0, "r": 500.0, "t": 612.0}
    rows = [_element("paragraph", f"Attendance {said}", 600, bbox=tall), _element("paragraph", "Support Ask for help.", 480)]
    plan = await _compiled(path, _structure([_element("heading", TITLE, 700, size=24, level=1), *rows]))
    html = (
        f'<table><tr><th scope="row">Attendance</th><td>{said}</td></tr>'
        '<tr><th scope="row">Support</th><td>Ask for help.</td></tr></table>'
    )
    made = await plan.handle_write_table([1, 2], html)
    assert made["ok"] and not made.get("left_out"), made
    await plan.read_back()
    before = plan.reading(0)

    async def write(cell: str) -> dict[str, Any]:
        args = {"id": made["id"], "cells": [{"row": 0, "col": 1, "html": cell}]}
        return (await run_tool(plan, "update_cells", args, pages=[0]))[0]

    # Other words, some of its words, or more than one cell: nothing changes.
    whole = "<h2>Sample 1</h2><p>Come on time.</p><p>Bring:</p><ul><li>a pen</li><li>a notebook</li></ul>"
    for wrong, about in (
        ("<p>Entirely different words are here.</p>", "Come on time."),
        ("<h2>Sample 1</h2><p>Come on time.</p><p>Bring:</p>", "notebook"),
        ("<td>Sample 1</td><td>Come on time.</td>", "write_table"),
    ):
        refused = await write(wrong)
        assert not refused["ok"] and about in refused["error"], refused
    await plan.read_back()
    assert plan.reading(0) == before

    assert (await write(whole))["ok"]
    checked = await plan.handle_compile_and_verify()
    for part in ("<h2>Sample 1</h2>", "<p>Come on time.</p>", "<li>a pen</li> <li>a notebook</li>", "<th>Support</th><td>Ask for help.</td>"):
        assert part in plan.reading(0), plan.reading(0)
    assert [heading["text"] for heading in plan.outline()] == [TITLE, "Sample 1"]
    assert not checked["verapdf"]["failed_rules"] and checked["visual_fidelity"]["zero_diff"]


async def test_the_pieces_of_a_cell_are_read_as_written_whatever_the_file_draws_first(tmp_path: Path) -> None:
    """The last line is below the box the layout step gave the cell, and its
    words are also in the first paragraph."""
    lines = [("Essay due", 520), ("by noon", 500), ("Notes on it", 580), ("Quiz due by noon", 560)]
    path = _pdf(tmp_path / "order.pdf", [[(TITLE, 24, 700), ("Week 1", 12, 580)]], shapes=_beside(*lines))
    said = "Notes on it Quiz due by noon Essay due by noon"
    table = {
        "type": "table", "text": "", "page": 0, "bbox": {"l": 70.0, "b": 490.0, "r": 500.0, "t": 594.0}, "num_rows": 1, "num_cols": 2,
        "cells": [
            {"row": 0, "col": 0, "text": "Week 1", "bbox": {"l": 70.0, "b": 516.0, "r": 180.0, "t": 594.0}},
            {"row": 0, "col": 1, "text": said, "bbox": {"l": 190.0, "b": 516.0, "r": 500.0, "t": 594.0}},
        ],
    }
    plan = await _compiled(path, _structure([_element("heading", TITLE, 700, size=24, level=1), table]))
    [table_id] = [eid for eid, elem in plan.page_elements(0) if elem["type"] == "table"]
    html = "<p>Notes on it Quiz due by noon</p><p>Essay due by noon</p>"
    assert (await plan.handle_write_cells(table_id, [{"row": 0, "col": 1, "html": html}]))["ok"]
    await plan.handle_compile_and_verify()
    assert "<p>Notes on it Quiz due by noon</p> <p>Essay due by noon</p>" in plan.reading(0), plan.reading(0)


async def test_a_link_with_a_blank_after_it_stays_on_its_line_of_a_cell(tmp_path: Path) -> None:
    lines = [("See the guide", 600), ("for students at", 580), ("example.org  ", 560), ("Ask for help", 540)]
    path = _pdf(tmp_path / "blank.pdf", [[(TITLE, 24, 700), ("Week 1", 12, 600)]], shapes=_beside(*lines))
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        pdf.pages[0].Annots = pdf.make_indirect(pikepdf.Array([pikepdf.Dictionary(
            Type=pikepdf.Name.Annot, Subtype=pikepdf.Name.Link, Rect=[198, 556, 290, 572], Border=[0, 0, 0],
            A=pikepdf.Dictionary(S=pikepdf.Name.URI, URI="https://example.org"),
        )]))
        pdf.save(path)
    table = {
        "type": "table", "text": "", "page": 0, "bbox": {"l": 70.0, "b": 530.0, "r": 400.0, "t": 614.0}, "num_rows": 1, "num_cols": 2,
        "cells": [
            {"row": 0, "col": 0, "text": "Week 1", "bbox": {"l": 70.0, "b": 530.0, "r": 180.0, "t": 614.0}},
            {"row": 0, "col": 1, "text": "See the guide for students at example.org Ask for help", "bbox": {"l": 190.0, "b": 530.0, "r": 400.0, "t": 614.0}},
        ],
    }
    plan = await _compiled(path, _structure([_element("heading", TITLE, 700, size=24, level=1), table]))
    [table_id] = [eid for eid, elem in plan.page_elements(0) if elem["type"] == "table"]
    html = "<p>See the guide for students at example.org</p><p>Ask for help</p>"
    assert (await plan.handle_write_cells(table_id, [{"row": 0, "col": 1, "html": html}]))["ok"]
    await plan.handle_compile_and_verify()
    assert "<p>See the guide for students at <link>example.org</link></p>" in plan.reading(0), plan.reading(0)


async def test_a_link_over_two_lines_of_a_cell_is_one_link_once_it_is_set_out(tmp_path: Path) -> None:
    lines = [("See the guide at", 600), ("example.org/for-all-", 580), ("students today", 560), ("Ask for help", 540)]
    path = _pdf(tmp_path / "wrapped.pdf", [[(TITLE, 24, 700), ("Week 1", 12, 600)]], shapes=_beside(*lines))
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        pdf.pages[0].Annots = pdf.make_indirect(pikepdf.Array([
            pikepdf.Dictionary(
                Type=pikepdf.Name.Annot, Subtype=pikepdf.Name.Link, Rect=[198, y - 4, right, y + 12], Border=[0, 0, 0],
                A=pikepdf.Dictionary(S=pikepdf.Name.URI, URI="https://example.org/for-all-students"),
            )
            for y, right in ((580, 320), (560, 249))
        ]))
        pdf.save(path)
    said = " ".join(text for text, _ in lines)
    table = {
        "type": "table", "text": "", "page": 0, "bbox": {"l": 70.0, "b": 530.0, "r": 400.0, "t": 614.0}, "num_rows": 1, "num_cols": 2,
        "cells": [
            {"row": 0, "col": 0, "text": "Week 1", "bbox": {"l": 70.0, "b": 530.0, "r": 180.0, "t": 614.0}},
            {"row": 0, "col": 1, "text": said, "bbox": {"l": 190.0, "b": 530.0, "r": 400.0, "t": 614.0}},
        ],
    }
    plan = await _compiled(path, _structure([_element("heading", TITLE, 700, size=24, level=1), table]))
    [link] = re.findall("<link>.*?</link>", plan.reading(0))
    [table_id] = [eid for eid, elem in plan.page_elements(0) if elem["type"] == "table"]
    html = "<p>See the guide at example.org/for-all-students today</p><p>Ask for help</p>"
    assert (await plan.handle_write_cells(table_id, [{"row": 0, "col": 1, "html": html}]))["ok"]
    checked = await plan.handle_compile_and_verify()
    assert f"<p>See the guide at {link} today</p> <p>Ask for help</p>" in plan.reading(0), plan.reading(0)
    assert not checked["verapdf"]["failed_rules"]


async def test_an_edit_that_changes_nothing_says_so(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "same.pdf", [[(TITLE, 24, 700), ("Boats were counted.", 12, 600)]])
    elements = [_element("heading", TITLE, 700, size=24, level=1), _element("paragraph", "Boats were counted.", 600)]
    plan = await _compiled(path, _structure(elements))
    [_, (text_id, _)] = plan.page_elements(0)
    for name, args, pages in (
        ("set_title", {"title": "Harbor survey"}, None),
        ("update_elements", {"edits": [{"id": text_id, "actual_text": "Forty boats were counted."}]}, [0]),
        ("set_bookmark_plan", {"entries": [{"title": "Survey", "page": 1, "level": 1}]}, None),
    ):
        first, _ = await run_tool(plan, name, args, pages=pages)
        again, _ = await run_tool(plan, name, args, pages=pages)
        assert first["ok"] and "changed_nothing" not in first, name
        assert again["ok"] and "changed_nothing" in again, name
    looked, _ = await run_tool(plan, "read_page", {"page": 1}, pages=[0])
    assert "changed_nothing" not in looked

    # What was asked for is not always what is heard, so it is said.
    await plan.read_back()
    edit = {"edits": [{"id": text_id, "type": "paragraph"}]}
    again, _ = await run_tool(plan, "update_elements", edit, pages=[0])
    assert again["heard_there"] == {f"element {text_id}": "Forty boats were counted."}


async def test_words_left_out_of_a_written_cell_are_named_until_they_are_silent(tmp_path: Path) -> None:
    lines = [("Bring one of:", 600), ("o a photo card", 580), ("o two letters", 560)]
    path = _pdf(tmp_path / "marks.pdf", [[(TITLE, 24, 700), ("Week 1", 12, 600)]], shapes=_beside(*lines))
    said = " ".join(text for text, _ in lines)
    table = {
        "type": "table", "text": "", "page": 0, "bbox": {"l": 70.0, "b": 550.0, "r": 400.0, "t": 614.0}, "num_rows": 1, "num_cols": 2,
        "cells": [
            {"row": 0, "col": 0, "text": "Week 1", "bbox": {"l": 70.0, "b": 550.0, "r": 180.0, "t": 614.0}},
            {"row": 0, "col": 1, "text": said, "bbox": {"l": 190.0, "b": 550.0, "r": 400.0, "t": 614.0}},
        ],
    }
    plan = await _compiled(path, _structure([_element("heading", TITLE, 700, size=24, level=1), table]))
    [table_id] = [eid for eid, elem in plan.page_elements(0) if elem["type"] == "table"]
    held = "<p>Bring one of:</p><ul><li>a photo card</li><li>two letters</li></ul>"
    cell = {"row": 0, "col": 1, "html": held}
    [made] = (await plan.handle_write_cells(table_id, [cell]))["changed"]
    assert made["still_spoken"]["words"] == ["o", "o"]
    await plan.read_back()
    assert "<li>o a photo card</li>" in plan.reading(0)

    # "o" is a word here, and a letter of others.
    for occurrence in (1, 2):
        done = await plan.handle_replace_words(table_id, "o", "", row=0, col=1, occurrence=occurrence)
        assert done["ok"], done
    [made] = (await plan.handle_write_cells(table_id, [cell]))["changed"]
    assert "still_spoken" not in made
    marked = "<p>Bring one of:</p><ul><li>o a photo card</li><li>two letters</li></ul>"
    [made] = (await plan.handle_write_cells(table_id, [cell | {"html": marked}]))["changed"]
    assert made["still_silent"]["words"] == ["o"] and "still_spoken" not in made
    whole = f"<table><tr><th>Week 1</th><td>{held}</td></tr></table>"
    assert not {"still_spoken", "still_silent"} & (await plan.handle_write_table([table_id], whole)).keys()
    checked = await plan.handle_compile_and_verify()
    assert "<li>a photo card</li> <li>two letters</li>" in plan.reading(0)
    assert not checked["verapdf"]["failed_rules"] and checked["visual_fidelity"]["zero_diff"]


async def test_a_word_in_the_wrong_cell_moves_when_both_are_written(tmp_path: Path) -> None:
    """The layout step gave the second row the first row's page number too, and
    left the first row's cell out. A number is drawn right after its line."""
    lines = [("Boats ________27", 600), ("Docks ________28", 580), ("Crew ________28", 560)]
    path = _pdf(tmp_path / "contents.pdf", [[(TITLE, 24, 700)] + [(text, 12, y) for text, y in lines]])
    with PdfGlyphReader(path) as reader:
        drawn = [glyph.bbox for op in reader.page(0).ops[()] for glyph in op.glyphs if glyph.text in "278"]
    left = min(box["l"] for box in drawn) - 0.5
    ends = {"l": left, "r": max(box["r"] for box in drawn) + 1}
    table = {
        "type": "table", "text": "", "page": 0, "bbox": {"l": 70.0, "b": 555.0, "r": 300.0, "t": 614.0}, "num_rows": 3, "num_cols": 2,
        "cells": [
            {"row": row, "col": 0, "text": text[:-2], "bbox": {"l": 70.0, "b": y - 3.0, "r": left, "t": y + 10.0}}
            for row, (text, y) in enumerate(lines)
        ] + [
            {"row": 1, "col": 1, "text": "27 28", "bbox": ends | {"b": 577.0, "t": 610.0}},
            {"row": 2, "col": 1, "text": "28", "bbox": ends | {"b": 557.0, "t": 570.0}},
        ],
    }
    plan = await _compiled(path, _structure([_element("heading", TITLE, 700, size=24, level=1), table]))
    [table_id] = [eid for eid, elem in plan.page_elements(0) if elem["type"] == "table"]
    assert "27 28</td>" in plan.reading(0)

    async def write(*cells: tuple[int, str]) -> dict[str, Any]:
        edits = [{"row": row, "col": 1, "html": html} for row, html in cells]
        return await plan.handle_write_cells(table_id, edits)

    refused = await write((1, "28"))
    assert not refused["ok"] and "you did not write: 27" in refused["error"]
    assert not (await write((0, "27")))["ok"]
    as_it_was = plan.plan_digest()
    refused = await write((0, "27"), (1, "29"))
    assert not refused["ok"] and not refused["changed"] and plan.plan_digest() == as_it_was

    moved = await write((0, "27"), (1, "28"))
    assert moved["ok"] and [made["row"] for made in moved["changed"]] == [0, 1], moved
    assert not any("still_spoken" in made for made in moved["changed"])
    checked = await plan.handle_compile_and_verify()
    heard = re.sub(r"\s*(</?t[dhr]>)\s*", r"\1", plan.reading(0))
    for name, number in (("Boats", 27), ("Docks", 28), ("Crew", 28)):
        assert re.search(rf"{name} _+</t[dh]><td>{number}</td>", heard), heard
    assert not checked["verapdf"]["failed_rules"] and checked["visual_fidelity"]["zero_diff"]


async def test_words_past_the_edge_of_a_cell_are_read_where_they_are_written(tmp_path: Path) -> None:
    """The box the layout step gave the cell stops in the middle of the last word
    of its first line, and before nearly all of the last word of its second."""
    lines = [("Come to class every week", 580), ("and hand in all of your work", 560), ("Ask for help", 540)]
    path = _pdf(tmp_path / "edge.pdf", [[(TITLE, 24, 700), ("Week 1", 12, 580)]], shapes=_beside(*lines))
    said = " ".join(text for text, _ in lines)
    table = {
        "type": "table", "text": "", "page": 0, "bbox": {"l": 70.0, "b": 530.0, "r": 400.0, "t": 594.0}, "num_rows": 1, "num_cols": 2,
        "cells": [
            {"row": 0, "col": 0, "text": "Week 1", "bbox": {"l": 70.0, "b": 530.0, "r": 180.0, "t": 594.0}},
            {"row": 0, "col": 1, "text": said, "bbox": {"l": 190.0, "b": 530.0, "r": 326.0, "t": 594.0}},
        ],
    }
    plan = await _compiled(path, _structure([_element("heading", TITLE, 700, size=24, level=1), table]))
    [table_id] = [eid for eid, elem in plan.page_elements(0) if elem["type"] == "table"]
    html = "<p>Come to class every week and hand in all of your work</p><p>Ask for help</p>"
    done = await plan.handle_write_cells(table_id, [{"row": 0, "col": 1, "html": html}])
    assert done["ok"], done
    await plan.handle_compile_and_verify()
    assert "<p>Come to class every week and hand in all of your work</p> <p>Ask for help</p></td>" in plan.reading(0), plan.reading(0)


async def _compared(tmp_path: Path) -> tuple[RemediationPlan, int]:
    """A page with a table whose marks are shapes, and the table's id."""
    names, notes = [("Draft", 600), ("Final", 570)], [("Needs work", 600), ("Ready", 570)]
    path = _pdf(
        tmp_path / "marks.pdf", [[(BODY, 12, 700), *((text, 12, y) for text, y in names)]],
        shapes=_beside(*notes) + "0 0 0 rg 420 600 12 8 re f 420 570 12 8 re f\n",
    )
    rows = [_element("paragraph", f"{name} {note}", y) for (name, y), (note, _) in zip(names, notes, strict=True)]
    plan = await _compiled(path, _structure([_element("paragraph", BODY, 700), *rows]))
    for box, said in (([670, 220, 720, 250], "Yes"), ([670, 258, 720, 288], "No")):
        assert plan.handle_speak_drawn_words(0, box, said, "paragraph")["ok"]
    ids = [eid for eid, elem in plan.page_elements(0) if elem["text"] != BODY]
    html = (
        '<table><tr><th scope="row">Draft</th><td>Needs work</td><td>Yes</td></tr>'
        '<tr><th scope="row">Final</th><td>Ready</td><td>No</td></tr></table>'
    )
    made = await plan.handle_write_table(ids, html)
    assert made["ok"], made
    return plan, made["id"]


async def test_a_cell_can_say_words_that_are_only_drawn(tmp_path: Path) -> None:
    plan, table = await _compared(tmp_path)
    checked = await plan.handle_compile_and_verify()
    read = " ".join(plan.reading(0).split())
    assert "<th>Draft</th><td>Needs work</td><td>Yes</td>" in read
    assert "<th>Final</th><td>Ready</td><td>No</td>" in read and read.endswith("</table>")
    assert checked["visual_fidelity"]["zero_diff"] and not checked["verapdf"]["failed_rules"]
    assert not plan.unfinished([0])

    # They stay in their cells when the table is written again, and come out
    # of them when it is taken apart.
    again = "<table><tr><td>Draft</td><td>Needs work Yes</td></tr><tr><td>Final</td><td>Ready No</td></tr></table>"
    assert (await plan.handle_write_table([table], again))["ok"]
    await plan.read_back()
    read = " ".join(plan.reading(0).split())
    assert read.count("Yes") == read.count("No") == 1 and "Needs work" in read
    assert plan.handle_take_apart_table(table, [1])["ok"]
    await plan.read_back()
    assert plan.reading(0).split("</table>")[1].split() == ["Final", "Ready", "No"]


async def test_drawn_words_with_the_files_own_under_them_are_heard_once(tmp_path: Path) -> None:
    """A date in a picture of the page that text recognition has read as well."""
    path = _pdf(tmp_path / "dates.pdf", [[(BODY, 12, 700), ("12", 12, 600)]], shapes=_beside(("13", 600)))
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        image = pdf.make_stream(
            bytes(12), Type=pikepdf.Name.XObject, Subtype=pikepdf.Name.Image, Width=2, Height=2,
            BitsPerComponent=8, ColorSpace=pikepdf.Name.DeviceRGB,
        )
        pdf.pages[0].Resources.XObject = pikepdf.Dictionary(Im0=image)
        pdf.pages[0].contents_add(b"q 612 0 0 792 0 0 cm /Im0 Do Q\n", prepend=True)
        pdf.save(path)
    plan = await _compiled(path, _structure([_element("paragraph", BODY, 700), _element("paragraph", "12 13", 600)]))
    [_, (dates, _)] = plan.page_elements(0)
    drawn = plan.handle_speak_drawn_words(0, [322, 222, 358, 248], "13", "paragraph")
    html = "<table><tr><td>12</td><td>13</td></tr></table>"
    assert (await plan.handle_write_table([dates, drawn["id"]], html))["ok"]
    await plan.read_back()
    assert plan.reading(0).count("13") == 1


async def test_words_that_were_given_to_a_table_can_leave_it(tmp_path: Path) -> None:
    plan, table = await _compared(tmp_path)

    async def left(result: dict[str, Any]) -> str:
        [apart] = result["left_out"]["elements"]
        assert plan.handle_update_elements([{"id": apart["id"], "type": "artifact"}])["ok"]
        await plan.read_back()
        assert not plan.unfinished([0])
        return " ".join(plan.reading(0).split())

    refused, _ = await run_tool(plan, "replace_words", {"id": table, "row": 0, "col": 2, "words": "Yes", "spoken": ""})
    assert not refused["ok"] and "update_cells" in refused["error"]
    emptied = await plan.handle_write_cells(table, [{"row": 0, "col": 2, "html": ""}])
    read = await left(emptied["changed"][0])
    assert "Yes" not in read and "<td>Needs work</td><td></td>" in read and "<td>Ready</td><td>No</td>" in read

    without = "<table><tr><td>Draft</td><td>Needs work</td></tr><tr><td>Final</td><td>Ready</td></tr></table>"
    read = await left(await plan.handle_write_table([table], without))
    assert read.endswith("<tr><th>Final</th><td>Ready</td></tr> </table>")


async def test_emptying_a_cell_says_what_it_still_speaks(tmp_path: Path) -> None:
    plan, table = await _compared(tmp_path)

    async def edit(**fields: Any) -> dict[str, Any]:
        return (await run_tool(plan, "update_cells", {"id": table, "cells": [{"row": 0, "col": 0} | fields]}))[0]

    own = plan._by_id()[table]["cells"][0]["text"]
    assert own and [cell["says"] for cell in (await edit(actual_text=""))["still_spoken"]["cells"]] == [own]
    # A model fills in every field a tool has.
    assert "still_spoken" not in await edit(actual_text="", header="column")
    assert "still_spoken" not in await edit(actual_text="Other words")


@pytest.mark.parametrize("words", ["Archive", "Yes"], ids=["said nowhere", "said in another cell"])
@pytest.mark.parametrize("where", [(2, 0), (1, 3)], ids=["in a blank row", "beside words"])
async def test_words_a_cell_was_given_that_nothing_there_says_are_reported(
    tmp_path: Path, where: tuple[int, int], words: str
) -> None:
    plan, table = await _compared(tmp_path)
    cells = plan._by_id()[table]["cells"]
    row, column = where
    cells.append({"row": row, "col": column, "text": "", "bbox": {"l": 70.0, "b": 530.0, "r": 120.0, "t": 550.0}})
    plan._by_id()[table].update(num_rows=3, num_cols=4)
    assert plan.handle_update_cells(table, [{"row": row, "col": column, "actual_text": words}])["ok"]
    await plan.read_back()
    [left] = plan.unfinished([0])
    assert words in left and f"row {row}, column {column}" in left
    assert [found.quote for found in plan.found_by_checks()] == [""]


async def test_words_for_a_cell_that_holds_nothing_are_refused_at_once(tmp_path: Path) -> None:
    plan, table = await _compared(tmp_path)
    cells = plan._by_id()[table]["cells"]
    cells.append({"row": 2, "col": 0, "text": ""})
    plan._by_id()[table].update(num_rows=3)
    edits = [{"row": 0, "col": 0, "actual_text": "Drafts"}, {"row": 2, "col": 0, "actual_text": "Archive"}]
    result, _ = await run_tool(plan, "update_cells", {"id": table, "cells": edits})
    assert not result["ok"] and "row 2, column 0" in result["error"] and "add_drawn_element" in result["error"]
    await plan.read_back()
    assert "Drafts" in plan.reading(0) and not plan.unfinished([0])


async def test_what_one_cell_was_given_stays_with_it_when_its_table_is_written_again(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "same.pdf", [[("Red", 12, 700), ("9-11", 12, 660), ("Blue", 12, 620), ("9-11", 12, 580)]])
    plan = await _compiled(path, _structure([_element("paragraph", "Red", 700), _element("paragraph", "9-11", 660),
                                             _element("paragraph", "Blue", 620), _element("paragraph", "9-11", 580)]))
    row = "<tr><td>{}</td><td></td></tr>"
    html = f"<table>{''.join(row.format(words) for words in ('Red', '9-11', 'Blue', '9-11'))}</table>"
    assert (await plan.handle_write_table([0, 1, 2, 3], html))["ok"]
    [table] = [eid for eid, _ in plan.page_elements(0)]
    assert plan.handle_update_cells(table, [{"row": 3, "col": 0, "actual_text": "nine to eleven"}])["ok"]
    assert (await plan.handle_write_table([table], html))["ok"]
    given = {(c["row"], c["col"]): c["actual_text"] for c in plan._by_id()[table]["cells"] if c.get("actual_text")}
    assert given == {(3, 0): "nine to eleven"}


async def test_a_header_row_text_recognition_missed_can_head_its_table(tmp_path: Path) -> None:
    plan = await _compiled(_scan(tmp_path / "scan.pdf"), _structure([_element("paragraph", BODY, 600)]))
    html = f"<table><tr><th>{NOTICE}</th></tr><tr><td>{BODY}</td></tr></table>"
    missed = await plan.handle_write_table([0], html)
    assert not missed["ok"] or NOTICE.split()[0] in missed["not_in_the_file"]
    header = plan.handle_speak_drawn_words(0, [100, 470, 620, 500], NOTICE, "paragraph", None, -1)["id"]
    [table] = [eid for eid, elem in plan.page_elements(0) if eid != header]
    assert (await plan.handle_write_table([table, header], html))["ok"]
    checked = await plan.handle_compile_and_verify()
    assert " ".join(plan.reading(0).split()) == f"<table> <tr><th>{NOTICE}</th></tr> <tr><td>{BODY}</td></tr> </table>"
    assert checked["visual_fidelity"]["zero_diff"] and not checked["verapdf"]["failed_rules"]


async def test_each_way_to_add_an_element_works_with_what_it_requires(tmp_path: Path) -> None:
    path = _pdf(
        tmp_path / "added.pdf", [[(BODY, 12, 600), (TITLE, 12, 500)]],
        shapes="0 0 0 rg 72 400 200 14 re f 72 200 200 90 re f\n",
    )
    plan = await _compiled(path, _structure([_element("paragraph", BODY, 600), _element("artifact", TITLE, 500)]))
    [line] = plan.undecided_lines(0)
    for name, args in (
        ("add_element", {"line_ids": [line], "type": "heading"}),
        ("add_drawn_element", {"page": 1, "box": [100, 460, 480, 510], "type": "note", "spoken": NOTICE}),
        ("add_drawn_element", {"page": 1, "box": [100, 620, 480, 760], "type": "figure", "spoken": "A black bar"}),
    ):
        result, _ = await run_tool(plan, name, args, pages=[0])
        assert result["ok"], (name, result)
    await plan.handle_compile_and_verify()
    read = plan.reading(0)
    assert read.index(BODY) < read.index(f"# {TITLE}") < read.index(NOTICE) < read.index("A black bar")


async def test_a_list_items_replacement_text_is_what_is_read_back(tmp_path: Path) -> None:
    """Over text the file has, and for words that it has no text for."""
    path = _pdf(tmp_path / "item.pdf", [[(BODY, 12, 600)]], shapes="0 0 0 rg 72 400 200 14 re f\n")
    plan = await _compiled(path, _structure([_element("list_item", BODY, 600)]))
    garbled = plan._by_id()[0]
    garbled["actual_text"] = "The survey counted forty boats."
    plan.edits_count, plan.revision = plan.edits_count + 1, plan.revision + 1
    assert plan.handle_speak_drawn_words(0, [100, 460, 480, 510], NOTICE, "list_item", 1, 0)["ok"]
    await plan.handle_compile_and_verify()
    assert [line for line in plan.reading(0).splitlines() if line] == [
        "- The survey counted forty boats.", f"- {NOTICE}",
    ]


async def test_a_picture_with_no_text_cannot_become_a_silent_table(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "picture.pdf", [[(BODY, 12, 700)]], shapes="80 500 90 90 re f\n")
    box = {"l": 78.0, "b": 498.0, "r": 172.0, "t": 592.0}
    figure = {"type": "figure", "text": "", "page": 0, "bbox": box, "figure_index": 0}
    plan = await _compiled(path, _structure([_element("paragraph", BODY, 700), figure]))
    plan.handle_update_elements([{"id": 1, "alt_text": "Grades: A is 4.0"}])
    await plan.read_back()
    for new_type in ("table", "paragraph"):
        assert plan.handle_update_elements([{"id": 1, "type": new_type}])["errors"]
    await plan.read_back()
    assert "Grades: A is 4.0" in plan.reading(0)


async def test_words_in_a_small_image_can_be_given_an_element(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "date.pdf", [[(BODY, 12, 700)]], shapes="q 120 0 0 14 80 500 cm /Im0 Do Q\n")
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        pdf.pages[0].Resources.XObject = pikepdf.Dictionary(
            Im0=pdf.make_stream(
                bytes(12), Type=pikepdf.Name.XObject, Subtype=pikepdf.Name.Image, Width=2, Height=2,
                BitsPerComponent=8, ColorSpace=pikepdf.Name.DeviceRGB,
            )
        )
        pdf.save(path)
    plan = await _compiled(path, _structure([_element("paragraph", BODY, 700)]))
    done = plan.handle_speak_drawn_words(0, [110, 335, 350, 385], "Published online: 30 June", "paragraph")
    assert done["ok"], done
    checked = await plan.handle_compile_and_verify()
    assert "Published online: 30 June" in plan.reading(0)
    assert checked["visual_fidelity"]["zero_diff"] and not checked["verapdf"]["failed_rules"]


@pytest.mark.parametrize("drawn", ["shapes", "image", "masked image"])
async def test_a_picture_of_words_can_become_a_heading_that_says_them(tmp_path: Path, drawn: str) -> None:
    shapes = "80 500 90 90 re f\n" if drawn == "shapes" else "q 90 0 0 90 80 500 cm /Im0 Do Q\n"
    path = _pdf(tmp_path / "masthead.pdf", [[(BODY, 12, 700)]], shapes=shapes)
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:

        def image(color_space: pikepdf.Name, data: bytes) -> pikepdf.Stream:
            return pdf.make_stream(
                data, Type=pikepdf.Name.XObject, Subtype=pikepdf.Name.Image, Width=2, Height=2,
                BitsPerComponent=8, ColorSpace=color_space,
            )

        shown = image(pikepdf.Name.DeviceRGB, bytes(12))
        if drawn == "masked image":
            shown.SMask = image(pikepdf.Name.DeviceGray, bytes([255, 0, 255, 0]))
        pdf.pages[0].Resources.XObject = pikepdf.Dictionary(Im0=shown)
        pdf.save(path)
    box = {"l": 78.0, "b": 498.0, "r": 172.0, "t": 592.0}
    figure = {"type": "figure", "text": "", "page": 0, "bbox": box, "figure_index": 0}
    plan = await _compiled(path, _structure([_element("paragraph", BODY, 700), figure]))
    plan.handle_update_elements([{"id": 1, "alt_text": "Newsletter"}])
    changed = plan.handle_update_elements([{"id": 1, "type": "heading", "level": 1, "actual_text": TITLE}])
    assert not changed.get("errors"), changed
    checked = await plan.handle_compile_and_verify()
    assert f"# {TITLE}" in plan.reading(0) and "Newsletter" not in plan.reading(0)
    assert checked["visual_fidelity"]["zero_diff"] and checked["verapdf"]["compliant"]


async def test_a_report_about_the_document_is_judged_by_its_rules(tmp_path: Path) -> None:
    """A page is not blamed for its heading levels, which are the document's."""
    path = _pdf(tmp_path / "judged.pdf", [[(TITLE, 24, 700), (BODY, 12, 600)]])
    plan = await _compiled(
        path, _structure([_element("heading", TITLE, 700, size=24, level=1), _element("paragraph", BODY, 600)])
    )
    asked: list[str] = []

    def judge(text: str) -> dict[str, Any]:
        asked.append(text)
        return _say('{"real": true, "undoes": false, "why": "it is"}')

    client = Model("judge", judge)
    for page in (0, None):
        problem = Problem(
            page=page, kind="heading", quote=TITLE, problem="Wrong level", fix="Level 2", models={"a"}, about=0
        )
        reviewers = Reviewers(plan, [cast(Any, client)], "low")
        await reviewers._judge(cast(Any, client), problem)
    levels = "which level a heading has"
    assert [levels in text for text in asked] == [True, False]


async def test_whoever_looks_after_the_document_is_told_what_was_decided(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "decided.pdf", [[(BODY, 12, 600)]])
    plan = await _compiled(path, _structure([_element("paragraph", BODY, 600)]))
    client = cast(Any, Model("a", lambda text: _found()))
    reviewers = Reviewers(plan, [client], "low")
    reviewers.decisions.append((0, "- This is a heading, and stays."))
    assert "This is a heading, and stays." in Fixers(plan, client, reviewers, "", "low")._document_now()


async def test_joined_cells_can_be_taken_apart(tmp_path: Path) -> None:
    words = [["Day", "Topic"], ["Monday", "Review"], ["Tuesday", "Exam"]]
    path = _pdf(tmp_path / "cells.pdf", [[(BODY, 12, 700)]])
    cells = [
        {"row": r, "col": c, "text": text, "bbox": {"l": 70.0 + 90 * c, "b": 600.0 - 20 * r, "r": 150.0 + 90 * c, "t": 615.0 - 20 * r}}
        for r, line in enumerate(words)
        for c, text in enumerate(line)
    ]
    table = {
        "type": "table", "page": 0, "bbox": {"l": 70.0, "b": 560.0, "r": 240.0, "t": 615.0},
        "num_rows": 3, "num_cols": 2, "cells": cells,
    }
    plan = await _compiled(path, _structure([_element("paragraph", BODY, 700), table]))

    def shown() -> list[tuple[Any, ...]]:
        return [(c["row"], c["col"], c.get("row_span") or 1, c["text"]) for c in plan._by_id()[1]["cells"]]

    before = shown()
    assert plan.handle_update_cells(1, [{"row": 1, "col": 1, "row_span": 2}])["ok"]
    assert (1, 1, 2, "Review Exam") in shown()
    assert plan.handle_update_cells(1, [{"row": 1, "col": 1, "row_span": 1}])["ok"]
    assert shown() == before


def _add_links(path: Path, *links: tuple[list[float], str]) -> None:
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        pdf.pages[0].Annots = pikepdf.Array(
            pdf.make_indirect(
                pikepdf.Dictionary(
                    Type=pikepdf.Name.Annot,
                    Subtype=pikepdf.Name.Link,
                    Rect=rect,
                    A=pikepdf.Dictionary(S=pikepdf.Name.URI, URI=pikepdf.String(uri)),
                )
            )
            for rect, uri in links
        )
        pdf.save(path)


async def test_a_link_on_a_page_left_alone_can_keep_the_number_it_came_with(tmp_path: Path) -> None:
    """Its number in the source's own tags means nothing in a file made of the other pages."""
    path = _pdf(tmp_path / "links.pdf", [[(TITLE, 12, 600)], [(BODY, 12, 600)], [(BODY, 12, 600)], [(NOTICE, 12, 600)]])
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        link = pikepdf.Dictionary(
            Type=pikepdf.Name.Annot, Subtype=pikepdf.Name.Link, Rect=[70, 596, 200, 612], StructParent=912,
            A=pikepdf.Dictionary(S=pikepdf.Name.URI, URI=pikepdf.String("https://example.edu/")),
        )
        pdf.pages[3].Annots = pikepdf.Array([pdf.make_indirect(link)])
        pdf.save(path)
    texts = [TITLE, BODY, BODY, NOTICE]
    plan = await _compiled(
        path, _structure([_element("paragraph", text, 600, page=n) for n, text in enumerate(texts)], pages=4)
    )
    last = plan.reading(3)
    assert plan.handle_update_elements([{"id": 0, "type": "heading", "level": 1}])["ok"]
    await plan.read_back()
    assert plan.reading(0) == f"# {TITLE}"
    assert plan.reading(3) == last


async def test_a_hidden_link_does_not_keep_a_number_that_another_link_is_given(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "hidden.pdf", [[(BODY, 12, 600)]])
    unseen = ([0, 792, 0, 792], "https://example.edu/")
    _add_links(path, *[unseen] * 4, (_link_over(path, "harbor"), "https://example.edu/harbor"))
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        for number, link in enumerate(list(pdf.pages[0].Annots)[:4]):
            link.StructParent = number
        pdf.save(path)
    plan = await _compiled(path, _structure([_element("paragraph", BODY, 600)]))
    assert "<link>harbor.</link>" in plan.reading(0)
    assert 'speaks the page\'s own words "harbor."' in plan.annotation_note(0)


@pytest.mark.parametrize("blank", [" ", "\u200b"])
async def test_a_link_on_a_blank_that_goes_nowhere_is_not_heard(tmp_path: Path, blank: str) -> None:
    """A file can lose the destinations of its links. One on the space before
    another has nothing to say either, and nor has one on a space of no width;
    one with words keeps them."""
    before, _, after = BODY.partition("harbor")
    pieces = [(before.strip(), 72), ("~", 300), (f"harbor{after}", 306)]
    drawn = "".join(f"BT /F1 12 Tf {x} 600 Td ({text}) Tj ET\n" for text, x in pieces)
    path = _pdf(tmp_path / "lost.pdf", [[]], shapes=drawn)
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        pdf.pages[0].Resources.Font.F1.ToUnicode = pdf.make_stream(
            b"/CIDInit /ProcSet findresource begin begincmap 1 begincodespacerange <00> <FF> endcodespacerange "
            b"2 beginbfrange <20> <7D> <0020> <7E> <7E> <%04X> endbfrange endcmap end" % ord(blank)
        )
        pdf.save(path)
    _add_links(path, ([300, 596, 306, 612], ""), ([306, 596, 350, 612], ""))
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        for link in pdf.pages[0].Annots:
            del link["/A"]
        pdf.save(path)
    plan = await _compiled(path, _structure([_element("paragraph", BODY, 600)]))
    assert plan.reading(0).count("<link>") == 1 and "<link>harbor.</link>" in plan.reading(0)
    assert plan.last_verify and plan.last_verify["ok"], plan.last_verify
    assert not plan.found_by_checks()


async def test_a_wrapped_address_is_one_link_with_its_hyphen(tmp_path: Path) -> None:
    """Some software gives the second line of a wrapped link a box of no size."""
    path = _pdf(tmp_path / "wrapped.pdf", [[]])
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        pdf.pages[0].Contents = pdf.make_stream(
            b"BT /F1 12 Tf 72 600 Td (See https://example-) Tj ET\n"
            b"BT /F1 12 Tf 72 585 Td (college.edu/rules for the rules.) Tj ET\n"
        )
        pdf.save(path)
    _add_links(path, ([94, 596, 190, 612], "https://example/"), ([0, 792, 0, 792], "https://example/"))
    text = "See https://examplecollege.edu/rules for the rules."
    element = _element("paragraph", text, 600)
    element["bbox"] = {"l": 70.0, "b": 581.0, "r": 400.0, "t": 612.0}
    plan = await _compiled(path, _structure([element]))

    spoken = " ".join(plan.reading(0).split())
    assert without_marks(spoken) == "See https://example-college.edu/rules for the rules."
    assert spoken.count("<link>") == 1
    assert plan.annotation_note(0).count("- link") == 1


async def test_a_link_drawn_as_two_is_heard_as_one(tmp_path: Path) -> None:
    """A producer makes one link for each line of a wrapped one, and can leave
    another on the blank after it. A second link to somewhere else is its own."""
    lines = [("See the Harbor", 12, 600), ("Memory Project now", 12, 584)]
    path = _pdf(tmp_path / "wrapped.pdf", [lines])
    text = "See the Harbor Memory Project now"
    paragraph = _element("paragraph", text, 584)
    paragraph["bbox"]["t"] = 612.0
    first, more, same = _link_over(path, "Harbor"), _link_over(path, "Memory Project"), "https://example.edu/memory"
    _add_links(path, (first, same), (more, same), ([300, 582, 340, 584], same))
    plan = await _compiled(path, _structure([dict(paragraph)]))
    assert plan.reading(0) == "See the <link>Harbor Memory Project</link> now"
    assert {link["words"] for link in plan.annotations[0]["links"]} == {"Harbor Memory Project"}
    assert not plan.found_by_checks()

    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        pdf.pages[0].Annots[1].A.URI = pikepdf.String("https://example.edu/project")
        pdf.save(path)
    plan = await _compiled(path, _structure([dict(paragraph)]))
    assert plan.reading(0) == "See the <link>Harbor</link> <link>Memory Project</link> now"


async def test_lines_that_others_are_printed_between_take_no_words_of_those(tmp_path: Path) -> None:
    """A fixer names the days of a schedule and not the longer lines between them."""
    lines = ["Monday 2pm:", "Beinart, Writing Politics", "Monday 4pm:", "Robin, Theory of Capitalism"]

    async def schedule() -> tuple[RemediationPlan, dict[str, str]]:
        """A plan where the layout step took the whole schedule for a picture."""
        path = _pdf(tmp_path / "schedule.pdf", [[(line, 12, 600 - 16 * i) for i, line in enumerate(lines)]])
        picture = {"type": "figure", "text": "", "page": 0, "figure_index": 0,
                   "bbox": {"l": 60.0, "b": 540.0, "r": 400.0, "t": 620.0}}
        plan = await _compiled(path, _structure([picture]))
        [shown] = plan.serialize_page_elements(0)
        return plan, {text: line_id for line_id, text in shown["text_inside"].items()}

    plan, ids = await schedule()
    made = plan.handle_speak_text([ids[lines[0]], ids[lines[2]]], "paragraph")
    assert made["ok"] and ids[lines[1]] in made["read_as_one"]
    assert "read_as_one" not in plan.handle_speak_text([ids[lines[1]]], "paragraph")
    await plan.read_back()
    assert "Monday 2pm: Monday 4pm:" in plan.reading(0)
    assert plan.reading(0).count("Politics") == 1

    # Lines that follow one another are one text, in one box.
    plan, ids = await schedule()
    made = plan.handle_speak_text([ids[line] for line in lines[:3]], "paragraph")
    assert "read_as_one" not in made and "extra_bboxes" not in plan._by_id()[made["id"]]


async def test_a_link_on_a_footer_is_read_where_the_footer_is(tmp_path: Path) -> None:
    """It broke into the page between two columns, and no edit could move it."""
    path = _pdf(tmp_path / "journal.pdf", [[("Left column", 12, 200), ("Right column", 12, 640), ("Journal", 8, 40)]])
    _add_links(path, ([70, 36, 110, 50], "https://example.org/journal"))
    plan = await _compiled(path, _structure([
        _element("paragraph", "Left column", 200), _element("paragraph", "Right column", 640),
        _element("artifact", "Journal", 40, size=8),
    ]))
    left, right, link = plan.reading(0).split("\n\n")
    assert (left, right) == ("Left column", "Right column") and "<link>" in link
    assert plan.handle_reorder_page(0, [2, 0, 1])["ok"]
    await plan.read_back()
    assert "<link>" in plan.reading(0).split("\n\n")[0]


@pytest.mark.parametrize("parted_first", [True, False])
async def test_text_can_go_on_in_other_text_than_it_was_joined_to(tmp_path: Path, parted_first: bool) -> None:
    """A layout step joined a sentence to the wrong text of the next page."""
    above, rest, other = "For the random variable", "representing the face value", "for any x."
    path = _pdf(tmp_path / "dice.pdf", [[(above, 12, 100)], [(rest, 12, 700), (other, 12, 300)]])
    elements = [_element("paragraph", above, 100), _element("paragraph", rest, 700, page=1),
                _element("paragraph", other, 300, page=1)]
    elements[0]["continued_ref"] = elements[2]["continued_ref"] = "wrong"
    plan = await _compiled(path, _structure(elements, pages=2))
    assert plan.reading(1).startswith(f"{CONTINUED} {other}")
    edits = [{"id": 1, "continued_from_page_before": True}, {"id": 2, "continued_from_page_before": False}]
    assert plan.handle_update_elements(edits[::-1] if parted_first else edits)["ok"]
    await plan.handle_compile_and_verify()
    assert plan.reading(1) == f"{CONTINUED} {rest}\n\n{other}"


async def test_the_reading_says_what_language_a_list_item_is_in(tmp_path: Path) -> None:
    """A fixer marked every item, the reading left it out, and it was asked again."""
    lines = [(BODY, 600), ("1. Traiga un documento", 560), ("2. Bring a pen", 540)]
    path = _pdf(tmp_path / "flyer.pdf", [[(line, 12, y) for line, y in lines]])
    plan = await _compiled(path, _structure([
        _element("paragraph", BODY, 600), *(_element("list_item", line, y) for line, y in lines[1:]),
    ]))
    assert "<lang" not in plan.reading(0)
    plan.handle_update_elements([{"id": 1, "lang": "es"}])
    await plan.read_back()
    assert plan.reading(0).split("\n\n")[1:] == ["- <lang es>1. Traiga un documento</lang>", "- 2. Bring a pen"]


async def test_a_link_on_a_picture_is_read_after_it_and_apart(tmp_path: Path) -> None:
    """A book's cover is a link, and its box touches the paragraph below."""
    path = _pdf(
        tmp_path / "books.pdf", [[(BODY, 12, 480), (NOTICE, 12, 440)]],
        shapes="0.2 0.4 0.8 rg 72 500 100 120 re f\n0 0 0 rg\n",
    )
    _add_links(path, ([72, 484, 172, 621], "https://example.org/book"))
    picture = {"type": "figure", "text": "", "page": 0, "figure_index": 0,
               "bbox": {"l": 72.0, "b": 500.0, "r": 172.0, "t": 620.0}}
    plan = await _compiled(path, _structure([picture, _element("paragraph", BODY, 480), _element("paragraph", NOTICE, 440)]))
    plan.handle_update_elements([{"id": 0, "alt_text": "Cover of Boats."}])
    await plan.read_back()
    said = plan.reading(0).split("\n\n")
    assert "Cover of Boats" in said[0] and said[1].strip().startswith("<link>") and said[2:] == [BODY, NOTICE]


async def test_a_bookmark_can_have_the_title_of_one_under_another(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "poster.pdf", [[(BODY, 12, 600)]])
    plan = await _compiled(path, _structure([_element("paragraph", BODY, 600)]))
    asked = [("Faculty", 1), ("Physics", 2), ("Physics", 2), ("Students", 1), ("Physics", 2)]
    plan.handle_set_bookmark_plan([{"title": title, "page": 0, "level": level} for title, level in asked])
    await plan.read_back()
    assert [(b["title"], b["level"]) for b in plan.bookmarks] == asked


async def test_a_bookmark_that_names_a_heading_says_what_it_comes_to_say(tmp_path: Path) -> None:
    rows = [("Harbor", 700), ("PLan", 660), ("Results", 620), ("Results", 580), ("Thanks", 540)]
    path = _pdf(tmp_path / "poster.pdf", [[(text, 14, y) for text, y in rows]])
    plan = await _compiled(
        path, _structure([_element("heading", text, y, level=1 if y == 700 else 2) for text, y in rows])
    )
    harbor, plan_id, results, again, thanks = [eid for eid, _ in plan.page_elements(0)]

    def listed() -> list[tuple[str, int]]:
        return [(b["title"], b["level"]) for b in plan.bookmarks]

    # The headings written out are no list of its own, so a later heading is among them.
    plan.handle_set_bookmark_plan([{"title": t, "page": 0, "level": lv} for t, lv in listed()])
    await plan.read_back()
    plan.handle_update_elements([{"id": thanks, "type": "paragraph"}])
    await plan.read_back()
    plan.handle_update_elements([{"id": thanks, "type": "heading", "level": 2}])
    await plan.read_back()
    assert listed() == [(text, 1 if y == 700 else 2) for text, y in rows]

    asked = [("Harbor", 1), ("Start here", 2), ("PLan", 2), ("Results", 2), ("Results", 2)]
    plan.handle_set_bookmark_plan([{"title": t, "page": 0, "level": lv} for t, lv in asked])
    await plan.read_back()
    assert listed() == asked
    plan.handle_update_elements([
        {"id": plan_id, "actual_text": "Plan"}, {"id": results, "type": "paragraph"}, {"id": again, "level": 3},
    ])
    for read in (plan.read_back, plan.handle_compile_and_verify):
        await read()
        assert listed() == [("Harbor", 1), ("Start here", 2), ("Plan", 2), ("Results", 3)]

    plan.handle_set_bookmark_plan([])
    await plan.read_back()
    assert plan.bookmarks_are_the_headings()


async def test_the_bookmark_of_a_heading_in_a_table_keeps_to_it(tmp_path: Path) -> None:
    beside = _beside(("Sample", 600), ("Come on time.", 580))
    path = _pdf(tmp_path / "policies.pdf", [[(TITLE, 24, 700), ("Policies", 12, 600), ("Attendance", 12, 580)]], shapes=beside)
    rows = [_element("paragraph", text, y) for text, y in (("Policies Sample", 600), ("Attendance Come on time.", 580))]
    plan = await _compiled(path, _structure([_element("paragraph", TITLE, 700, size=24), *rows]))
    title = plan.page_elements(0)[0][0]
    html = "<table><tr><th>{}</th><th>Sample</th></tr><tr><td>{}</td><td>Come on time.</td></tr></table>"
    table = (await plan.handle_write_table([1, 2], html.format("<h2>Policies</h2>", "<h2>Attendance</h2>")))["id"]
    await plan.read_back()

    # No heading comes before them, so the file has them at level 1, and it is said why.
    def held() -> list[bool]:
        return ["level_in_the_file" in h for h in plan.handle_get_document_map()["headings"]]

    assert held() == [True, True] and "Policies" in plan.held_levels_note()
    again = plan.handle_update_cells(table, [{"row": 0, "col": 0, "heading": 2}])
    assert again["ok"] and len(again["level_in_the_file"]) == 1

    plan.handle_set_bookmark_plan([{"title": t, "page": 0, "level": lv} for t, lv in ((TITLE, 1), ("Attendance", 2))])
    await plan.read_back()
    assert (await plan.handle_replace_words(table, "Attendance", "ATTENDANCE", 1, 0))["ok"]
    plan.handle_update_elements([{"id": title, "type": "heading", "level": 1}])
    await plan.read_back()
    assert [(b["title"], b["level"]) for b in plan.bookmarks] == [(TITLE, 1), ("ATTENDANCE", 2)]
    assert held() == [False, False, False] and not plan.held_levels_note()
    assert "level_in_the_file" not in plan.handle_update_cells(table, [{"row": 0, "col": 0, "heading": 2}])


async def test_empty_cells_and_rows_of_a_table_are_counted_not_listed(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "wide.pdf", [[("Name", 12, 600), ("Total", 12, 580)]])
    wide, long = 40, 30
    table = _element("table", "Name Total", 600) | {
        "num_rows": long, "num_cols": wide,
        "cells": [
            {"row": row, "col": 0, "text": text, "bbox": _element("paragraph", text, y)["bbox"]}
            for row, text, y in ((0, "Name", 600), (long - 1, "Total", 580))
        ],
    }
    plan = await _compiled(path, _structure([table]))
    said = plan.reading(0)
    assert f"{wide - 2} more empty cells" in said and f"{long - 3} more empty rows" in said
    assert said.count("<td></td>") < 5
    assert " ".join(without_marks(said).split()) == "Name Total"


async def test_blank_cells_of_a_table_inside_a_cell_are_counted_too(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "form.pdf", [[("Name", 12, 600), ("Total", 12, 580)]])
    plan = await _compiled(path, _structure([_element("paragraph", "Name", 600), _element("paragraph", "Total", 580)]))
    blanks = f"<table>{('<tr>' + '<td></td>' * 9 + '</tr>') * 20}<tr><td>Total</td></tr></table>"
    made = await plan.handle_write_table([0, 1], f"<table><tr><td>Name</td><td>{blanks}</td></tr></table>")
    assert made["ok"], made
    await plan.read_back()
    said = plan.reading(0)
    assert "8 more empty cells" in said and "19 more empty rows" in said and said.count("<td></td>") < 5
    assert " ".join(without_marks(said).split()) == "Name Total"


async def test_entries_of_a_contents_list_that_share_a_page_are_each_a_link(tmp_path: Path) -> None:
    """One runs over a line, in two links, and the next goes to the same page."""
    lines = [("Grading and", 12, 600), ("Record Keeping 25", 12, 584), ("Office Hours 25", 12, 568)]
    path = _pdf(tmp_path / "contents.pdf", [lines])
    entry = _element("toc_item", "Grading and Record Keeping 25 Office Hours 25", 568)
    entry["bbox"]["t"] = 612.0
    _add_links(path, *((_link_over(path, words), "https://example.edu/25") for words, *_ in lines))
    plan = await _compiled(path, _structure([entry]))
    assert "<link>Grading and Record Keeping 25</link> <link>Office Hours 25</link>" in plan.reading(0)


async def test_a_link_is_read_where_it_is_on_the_page(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "links.pdf", [[(TITLE, 24, 700), (BODY, 12, 600), (NOTICE, 12, 400)]])
    _add_links(path, ([72, 560, 200, 576], "https://example.edu/map"))
    elements = [
        _element("heading", TITLE, 700, size=24, level=1),
        _element("paragraph", BODY, 600),
        _element("paragraph", NOTICE, 400),
    ]
    plan = await _compiled(path, _structure(elements))
    spoken = plan.reading(0)
    assert spoken.index(BODY) < spoken.index("<link>") < spoken.index(NOTICE)


async def test_words_given_to_a_whole_link_are_spoken_once_as_the_link(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "links.pdf", [[(BODY, 12, 600), (NOTICE, 12, 400)]])
    element = _element("paragraph", BODY, 600)
    box = element["bbox"]
    _add_links(path, ([box["l"], box["b"], box["r"], box["t"]], "https://example.edu/boats"))
    plan = await _compiled(path, _structure([element, _element("paragraph", NOTICE, 400)]))
    plan.handle_update_elements([{"id": 0, "actual_text": f"{BODY} Today."}])
    await plan.handle_compile_and_verify()
    assert f"<link>{BODY} Today.</link>" in plan.reading(0)
    assert without_marks(plan.reading(0)).count(f"{BODY} Today.") == 1
    assert "example.edu" not in plan.reading(0)


async def test_a_link_that_speaks_the_pages_words_takes_no_label(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "links.pdf", [[(BODY, 12, 600), (NOTICE, 12, 400)]])
    _add_links(
        path,
        ([72, 596, 100, 612], "https://example.edu/boats"),
        ([72, 500, 200, 516], "https://example.edu/map"),
    )
    plan = await _compiled(
        path, _structure([_element("paragraph", BODY, 600), _element("paragraph", NOTICE, 400)])
    )
    before = plan.reading(0)

    covered = plan.handle_set_link_labels([{"page": 0, "index": 0, "label": "Boat counts"}])
    silent = plan.handle_set_link_labels([{"page": 0, "index": 1, "label": "\u200b"}])
    await plan.handle_compile_and_verify()
    assert not covered["ok"] and not silent["ok"]
    assert plan.reading(0) == before

    assert plan.handle_set_link_labels([{"page": 0, "index": 1, "label": "Map of the boats"}])["ok"]
    await plan.handle_compile_and_verify()
    assert "<link>Map of the boats</link>" in plan.reading(0)


async def test_words_among_a_long_row_of_characters_with_no_meaning_are_found(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "leader.pdf", [[(f"Fees {'~' * 40} page nine", 12, 600)]])
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        pdf.pages[0].Resources.Font.F1.ToUnicode = pdf.make_stream(
            b"begincmap 1 begincodespacerange <00> <FF> endcodespacerange "
            b"2 beginbfrange <20> <7D> <0020> <7E> <7E> <E001> endbfrange endcmap end"
        )
        pdf.save(path)
    plan = await _compiled(path, _structure([_element("paragraph", f"Fees {chr(0xE001) * 40} page nine", 600)]))
    row = NO_MEANING * 20
    # Nothing on the page has these words, which takes the longest to find out. The search used not to end.
    assert not (await plan.handle_replace_words(0, f"{row} page ten", "page ten"))["ok"]
    assert (await plan.handle_replace_words(0, f"{row} page nine", "page nine"))["ok"]
    await plan.read_back()
    assert plan.reading(0) == "Fees page nine"


@pytest.mark.parametrize("row", ["-" * 40, f"{NO_MEANING}-" * 20], ids=["hyphens", "marks-and-hyphens"])
def test_a_long_row_of_line_end_hyphens_does_not_hold_up_the_search(row: str) -> None:
    """The character is a hyphen and has no meaning too, so a row of them can be divided in more ways
    than can be tried. PDFium is not known to give two in a row."""
    text = "\x02" * 60 + "pagenine"
    # The text does not have the first words, which takes the longest to find out.
    assert not list(model_led_plan._spans(f"{row}pageten", text))
    assert [end for _, end in model_led_plan._spans(f"{row}pagenine", text)] == [len(text)]


@pytest.mark.parametrize(
    ("words", "text", "spans"),
    [
        ("harbor", "har\x02bor", [(0, 7)]),
        ("har-bor", "har\x02bor", [(0, 7)]),
        ("a--b", "a--\x02b", [(0, 5)]),
        (f"a{NO_MEANING}{NO_MEANING}b", "a\ufffd\ufffd\ufffdb", [(0, 5)]),
        (NO_MEANING, "a\ufffd\ufffdb\ufffd", [(1, 3), (4, 5)]),
        ("aa", "aaaaa", [(0, 2), (2, 4)]),
        ("", "a", []),
    ],
)
def test_words_are_found_with_or_without_a_line_end_hyphen(
    words: str, text: str, spans: list[tuple[int, int]]
) -> None:
    assert list(model_led_plan._spans(words, text)) == spans


async def test_a_link_is_listed_by_the_words_it_speaks_and_a_replacement_cannot_take_them(
    tmp_path: Path,
) -> None:
    """A file's own label for a link, such as one its software made, is not
    what the link speaks when it holds the page's words. Replacing all of the
    element's words would leave the link none, so it is refused."""
    path = _pdf(tmp_path / "links.pdf", [[(BODY, 12, 600)]])
    _add_links(path, ([72, 596, 100, 612], "https://example.edu/boats"))
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        pdf.pages[0].Annots[0].Contents = pikepdf.String("jump to destination glo:boats")
        pdf.save(path)
    plan = await _compiled(path, _structure([_element("paragraph", BODY, 600)]))
    spoken = plan.reading(0)
    words = spoken[spoken.index("<link>") + len("<link>") : spoken.index("</link>")]
    assert f'speaks the page\'s own words "{words}"' in plan.annotation_note(0)
    assert "jump to destination" not in plan.annotation_note(0)

    replaced = plan.handle_update_elements([{"id": 0, "actual_text": BODY.replace("forty", "40")}])
    assert not replaced["ok"] and replaced["applied"] == 0
    assert "replace_words" in replaced["errors"][0]
    assert "actual_text" not in plan.structure["elements"][0]


def _link_over(path: Path, words: str) -> list[float]:
    """A link box around these words where the page draws them."""
    [place] = model_led_plan._word_places_sync(path, 0, [{"l": 0, "b": 0, "r": 612, "t": 792}], words)
    chars = place.chars
    return [min(c[0] for c in chars), min(c[1] for c in chars), max(c[2] for c in chars), max(c[3] for c in chars)]


@pytest.mark.parametrize("change", ["other words", "another language"])
async def test_a_large_first_letter_takes_no_words_from_the_line_below_it(tmp_path: Path, change: str) -> None:
    """The letter is drawn over three lines, and its font's box hangs into the fourth."""
    lines = [("To one who asked twice for a", 104, 686), ("place by the water, the town", 104, 674),
             ("said no, and then said yes to a", 104, 662), ("home outside the harbor walls.", 72, 650)]
    drawn = "BT /F1 48 Tf 72 662 Td (T) Tj ET\n" + "".join(
        f"BT /F1 12 Tf {x} {y} Td ({text}) Tj ET\n" for text, x, y in lines
    )
    path = _pdf(tmp_path / "letter.pdf", [[]], shapes=drawn)
    box = {"l": 70.0, "b": 646.0, "r": 400.0, "t": 700.0}
    text = " ".join(["T", *(text for text, _, _ in lines)])
    plan = await _compiled(path, _structure([{"type": "paragraph", "text": text, "page": 0, "bbox": box}]))
    if change == "other words":
        assert (await plan.handle_replace_words(0, "TTo", "To"))["ok"]
    else:
        assert (await plan.handle_mark_language(0, "TTo", "da"))["ok"]
    checked = await plan.handle_compile_and_verify()
    begins = "To one who" if change == "other words" else "<lang da>T To</lang> one who"
    assert plan.reading(0).strip().startswith(begins)
    assert "the town said no" in plan.reading(0) and "yes to a home outside" in plan.reading(0)
    assert checked["visual_fidelity"]["zero_diff"] and checked["verapdf"]["compliant"]


async def test_some_words_are_replaced_and_the_links_keep_their_own(tmp_path: Path) -> None:
    """Words replaced inside a paragraph leave its other words, and the links
    on them, as they are; words replaced inside a link stay the link's."""
    path = _pdf(tmp_path / "words.pdf", [[(BODY, 12, 600)]])
    _add_links(path, (_link_over(path, "survey"), "https://example.edu/survey"), (_link_over(path, "harbor."), "https://example.edu/harbor"))
    plan = await _compiled(path, _structure([_element("paragraph", BODY, 600)]))

    assert (await plan.handle_replace_words(0, "forty boats", "forty fishing boats"))["ok"]
    assert (await plan.handle_replace_words(0, "harbor.", "harbor, Maine."))["ok"]
    await plan.handle_compile_and_verify()

    spoken = plan.reading(0)
    assert "forty fishing boats" in spoken and "forty boats" not in spoken
    assert "<link>survey</link>" in spoken and "<link>harbor, Maine.</link>" in spoken
    assert all(link["own_words"] for link in plan.annotations[0]["links"])
    assert "forty fishing boats" in plan.replaced_note(0)


async def test_a_symbol_can_be_made_silent_and_spoken_again(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "symbol.pdf", [[(f"# {BODY}", 12, 600)]])
    plan = await _compiled(path, _structure([_element("list_item", f"# {BODY}", 600)]))
    assert f"# {BODY}" in plan.reading(0)

    assert (await plan.handle_replace_words(0, "#", ""))["ok"]
    checked = await plan.handle_compile_and_verify()
    assert BODY in plan.reading(0) and "#" not in plan.reading(0)
    assert "made silent" in plan.replaced_note(0)
    assert not plan.undecided_lines(0) and checked["visual_fidelity"]["zero_diff"]

    assert (await plan.handle_replace_words(0, "#", "#"))["ok"]
    await plan.handle_compile_and_verify()
    assert f"# {BODY}" in plan.reading(0) and not plan.replaced_note(0)


async def test_words_inside_a_printed_word_are_replaced_in_it(tmp_path: Path) -> None:
    """The tagger tags whole printed words, so the rest of the word is kept."""
    path = _pdf(tmp_path / "part.pdf", [[(BODY, 12, 600)]])
    plan = await _compiled(path, _structure([_element("paragraph", BODY, 600)]))
    assert (await plan.handle_replace_words(0, "ounted", "OUNTED"))["ok"]
    assert (await plan.handle_replace_words(0, "harbor", "HARBOR"))["ok"]
    # On its own once, and inside other words: the one on its own is meant.
    assert (await plan.handle_replace_words(0, "in", "IN"))["ok"]
    await plan.handle_compile_and_verify()
    assert "cOUNTED forty boats IN" in plan.reading(0) and "HARBOR." in plan.reading(0)


def test_a_word_said_fewer_times_is_left_out() -> None:
    left_out = model_led_plan._left_out
    assert left_out("CUNY www.hostos.cuny.edu/clip", "www.hostos.cuny.edu/clip") == ["CUNY"]
    assert not left_out("www.hostos.cuny.edu/clip CUNY", "CUNY www.hostos.cuny.edu/clip")


def test_any_page_that_looks_different_is_found_however_late(tmp_path: Path) -> None:
    pages = [[(BODY, 12, 600), (NOTICE, 12, 400)] for _ in range(8)]
    source = _pdf(tmp_path / "source.pdf", pages)
    for name, page, moved, seen in (
        ("same", 7, "600", []),
        ("rounded", 7, "600.00003", []),
        ("moved", 7, "600.3", [7]),
        ("far", 0, "590", [0]),
    ):
        path = tmp_path / f"{name}.pdf"
        with pikepdf.open(source) as pdf:
            drawn = pdf.pages[page].Contents.read_bytes()
            assert b"72 600 Td" in drawn
            pdf.pages[page].Contents = pdf.make_stream(drawn.replace(b"72 600 Td", f"72 {moved} Td".encode()))
            pdf.save(path)
        checked = model_led_plan._check_visual_fidelity_sync(source, path)
        assert checked == {"zero_diff": not seen, "diff_pages": seen}, name


def test_a_color_rounded_the_other_way_is_not_a_difference(tmp_path: Path) -> None:
    def shaded(name: str, gray: str) -> Path:
        path = _pdf(tmp_path / name, [[(BODY, 12, 600)]])
        with pikepdf.open(path, allow_overwriting_input=True) as pdf:
            page = pdf.pages[0]
            page.contents_add(pdf.make_stream(f"{gray} g 72 200 90 40 re f".encode()))
            pdf.save(path)
        return path

    source = shaded("source.pdf", "0.4980")
    assert model_led_plan._check_visual_fidelity_sync(source, shaded("rounded.pdf", "0.5020"))["zero_diff"]
    assert not model_led_plan._check_visual_fidelity_sync(source, shaded("lighter.pdf", "0.5150"))["zero_diff"]


async def test_a_page_that_looks_different_goes_to_a_person(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _pdf(tmp_path / "looks.pdf", [[(BODY, 12, 600)]])
    monkeypatch.setattr(
        model_led_plan, "_check_visual_fidelity_sync", lambda *_: {"zero_diff": False, "diff_pages": [0]}
    )
    fixer = Model("fixer", lambda text: _say("Nothing more to do."))
    result = await _run(path, _structure([_element("paragraph", BODY, 600)]), fixer, [_happy("a"), _happy("b")])
    assert result.audit["review"] == "unresolved"
    assert [(p["page"], p["kind"]) for p in result.audit["unresolved"]] == [(1, "appearance")]


async def test_words_made_silent_still_need_a_reason(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "words.pdf", [[(BODY, 12, 600)]])
    plan = await _compiled(path, _structure([_element("paragraph", BODY, 600)]))
    first = await plan.handle_replace_words(0, "forty boats", "")
    assert not first["ok"] and "boats" in first["error"]
    assert (await plan.handle_replace_words(0, "forty boats", ""))["ok"]
    await plan.handle_compile_and_verify()
    assert "forty boats" not in plan.reading(0)
    assert [line.text for line in plan.undecided_lines(0).values()] == ["forty boats"]


def _beside(*lines: tuple[str, int]) -> str:
    """Text in a second column."""
    return "".join(f"BT /F1 12 Tf 200 {y} Td ({text}) Tj ET\n" for text, y in lines)


async def test_replaced_words_go_with_their_letters_when_a_table_comes_apart(tmp_path: Path) -> None:
    """A bullet printed as a letter, replaced inside a cell whose two items
    then become elements of their own and one again."""
    first, second = "Write a short contract for the group.", "Students then review their shared notes."
    beside = _beside((first, 600), (f"o {second}", 580))
    path = _pdf(tmp_path / "steps.pdf", [[("Plan", 12, 600)]], shapes=beside)
    cells = [
        {"row": 0, "col": 0, "text": "Plan", "bbox": {"l": 70.0, "b": 596.0, "r": 110.0, "t": 612.0}},
        {"row": 0, "col": 1, "text": f"{first} {second}", "bbox": {"l": 198.0, "b": 576.0, "r": 500.0, "t": 612.0}},
    ]
    table = {"type": "table", "page": 0, "num_rows": 1, "num_cols": 2, "cells": cells}
    plan = await _compiled(path, _structure([table | {"bbox": {"l": 68.0, "b": 574.0, "r": 502.0, "t": 614.0}}]))
    assert (await plan.handle_replace_words(0, "o Students", "Students", 0, 1))["ok"]
    apart = plan.handle_take_apart_table(0, None)
    steps = apart["elements"][1]["id"]
    split = await plan.handle_split_element(
        steps, [{"type": "list_item"}, {"starts_with": "Students", "type": "list_item"}]
    )
    assert split["ok"]
    await plan.read_back()
    assert plan.reading(0).split("\n\n")[1:] == [f"- {first}", f"- {second}"]
    assert not plan.unfinished([0])

    rejoined = plan.handle_merge_elements([part["id"] for part in split["parts"]], "paragraph")
    await plan.read_back()
    assert plan.reading(0).split("\n\n")[1:] == [f"{first} {second}"]
    assert not plan.unfinished([0])
    assert (await plan.handle_replace_words(rejoined["merged_id"], "o Students", "o Students"))["ok"]
    await plan.read_back()
    assert f"{first} o {second}" in plan.reading(0)


async def test_replaced_words_stay_replaced_when_their_table_is_written_out_again(tmp_path: Path) -> None:
    beside = _beside(("tbe work", 600), ("notes", 580))
    path = _pdf(tmp_path / "words.pdf", [[("Plan", 12, 600), ("Review", 12, 580)]], shapes=beside)
    rows = [_element("paragraph", text, y) for text, y in (("Plan tbe work", 600), ("Review notes", 580))]
    plan = await _compiled(path, _structure(rows))
    assert (await plan.handle_replace_words(0, "tbe", "the"))["ok"]
    html = "<table><tr><td>Plan</td><td>tbe work</td></tr><tr><td>Review</td><td>notes</td></tr></table>"
    made = await plan.handle_write_table([0, 1], html)
    assert made["ok"], made
    await plan.read_back()
    assert "<td>the work</td>" in plan.reading(0)


@pytest.mark.parametrize("spoken", ["The survey counted", ""])
async def test_replacing_words_leaves_the_words_drawn_through_them(tmp_path: Path, spoken: str) -> None:
    """Two tall boxes to tick stand over the line that follows them, one of
    them over words that are not replaced."""
    drawn = "".join(f"BT /F1 26 Tf {x} 588 Td (O) Tj ET\n" for x in (100, 260)) + f"BT /F1 12 Tf 72 600 Td ({BODY}) Tj ET\n"
    path = _pdf(tmp_path / "words.pdf", [[]], shapes=drawn)
    heading = _element("heading", f"O O {BODY}", 588, size=26, level=1)
    plan = await _compiled(path, _structure([heading]))
    first, rest = BODY[:18], BODY[18:].strip()
    await _replace(plan, 0, f"O O {first}", spoken)
    assert plan.reading(0) == " ".join(f"# {spoken} {rest}".split())
    made = tmp_path / "made.pdf"
    await tag_pdf(path, made, plan.export_clean_plan()[0], [], language="en")
    with pikepdf.open(made) as pdf, pdf.open_outline() as outline:
        assert [str(entry.title) for entry in outline.root] == [f"{spoken} {rest}".strip()]
    # Taken back by the same words.
    await _replace(plan, 0, f"O O {first}", f"O O {first}")
    assert plan.reading(0) == f"# O O {BODY}"


@pytest.mark.parametrize(("occurrence", "left"), [(1, BODY), (2, f"{BODY[18:].strip()} {BODY[:18]}")])
async def test_silencing_one_copy_of_words_leaves_the_other(tmp_path: Path, occurrence: int, left: str) -> None:
    """What a scan was read as can lie a little off the text itself. The
    file's text has the lower copy first."""
    copy = f"BT /F1 12.5 Tf 71.6 599 Td ({BODY[:18]}) Tj ET\n"
    path = _pdf(tmp_path / "words.pdf", [[(BODY, 12, 600)]], shapes=copy)
    plan = await _compiled(path, _structure([_element("paragraph", f"{BODY} {BODY[:18]}", 600)]))
    assert plan.reading(0) == f"{BODY} {BODY[:18]}"
    for _ in range(2):  # Sent again where it is questioned.
        answer = await plan.handle_replace_words(0, BODY[:18], "", occurrence=occurrence)
    assert answer["ok"]
    await plan.read_back()
    assert plan.reading(0) == left


async def test_words_given_for_a_whole_element_settle_a_replacement_that_went_unheard(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "words.pdf", [[(BODY, 12, 600)]])
    plan = await _compiled(path, _structure([_element("paragraph", BODY, 600)]))
    elem = plan.elements[0]
    elem["passages"] = [{"words": "gone", "spoken": "elsewhere", "silent": False, "boxes": [_element("", "", 100)["bbox"]]}]
    plan.handle_update_elements([{"id": 0, "type": "paragraph"}])
    await plan.read_back()
    assert plan.unfinished([0])
    plan.handle_update_elements([{"id": 0, "actual_text": BODY}])
    await plan.read_back()
    assert not plan.unfinished([0])

    plan.handle_update_elements([{"id": 0, "actual_text": ""}])
    await plan.read_back()
    assert plan.unfinished([0])
    assert (await plan.handle_replace_words(0, "gone", "gone"))["ok"]
    await plan.read_back()
    assert not plan.unfinished([0])


async def test_a_level_that_a_list_item_cannot_have_is_said_with_what_would_give_it(tmp_path: Path) -> None:
    """An equation between a question and its choices ends the list they are in."""
    lines = [("1. X is most likely", 600), ("A + B = X", 580), ("a. light", 560), ("b. starch", 540)]
    path = _pdf(tmp_path / "exam.pdf", [[(text, 12, y) for text, y in lines]])
    kinds = ["list_item", "formula", "list_item", "list_item"]
    plan = await _compiled(path, _structure([_element(k, text, y) for k, (text, y) in zip(kinds, lines, strict=True)]))

    def told() -> dict[int, str]:
        return {e["id"]: e["level_in_the_file"] for e in plan.serialize_page_elements(0) if "level_in_the_file" in e}

    assert not told()
    done = plan.handle_update_elements([{"id": 2, "level": 2}, {"id": 3, "level": 2}])
    assert len(done["level_in_the_file"]) == 2 and "element 1," in done["level_in_the_file"][0]
    assert set(told()) == {2, 3}
    # No list is that deep where the equation stands, so it goes in no item.
    assert len(plan.handle_update_elements([{"id": 1, "level": 2}])["level_in_the_file"]) == 1
    assert set(told()) == {1, 2, 3}
    assert "level_in_the_file" not in plan.handle_update_elements([{"id": 1, "level": 1}])
    assert not told()
    await plan.read_back()
    assert "\n\n  - a. light\n\n  - b. starch" in plan.reading(0)


async def test_a_split_inside_words_spoken_as_one_piece_says_why_not(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "words.pdf", [[("harbor.", 12, 600)]])
    plan = await _compiled(path, _structure([_element("paragraph", "harbor.", 600)]))
    assert (await plan.handle_replace_words(0, "harbor.", "harbor now."))["ok"]
    parts = [{"type": "paragraph"}, {"starts_with": "bor.", "type": "paragraph"}]
    cut = await plan.handle_split_element(0, parts)
    assert not cut["ok"] and "harbor now." in cut["error"] and len(plan.elements) == 1
    assert (await plan.handle_replace_words(0, "harbor.", "harbor."))["ok"]
    assert (await plan.handle_split_element(0, parts))["ok"]


REPORTS = "Reports, 1842 (excerpts) : Field trip on the bridge"


async def test_a_split_between_replaced_words_shares_out_what_is_said_for_them(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "words.pdf", [[(REPORTS, 12, 600)]])
    plan = await _compiled(path, _structure([_element("paragraph", REPORTS, 600)]))
    assert (await plan.handle_replace_words(0, "1842 (excerpts) : Field trip", "1842 (excerpts) Field trips"))["ok"]
    parts = [{"type": "paragraph"}, {"starts_with": "Field trip", "type": "list_item"}]
    assert (await plan.handle_split_element(0, parts))["ok"]
    await plan.read_back()
    assert plan.reading(0) == "Reports, 1842 (excerpts)\n\n- Field trips on the bridge"


async def test_words_replaced_again_as_they_are_heard_can_still_be_split(tmp_path: Path) -> None:
    """The second replacement is given in the words the first left, which the file doesn't have."""
    text = "Telephone __________ E-mail __________"
    path = _pdf(tmp_path / "words.pdf", [[(text, 12, 600)]])
    plan = await _compiled(path, _structure([_element("paragraph", text, 600)]))
    for words, spoken, which in (
        ("__________", "__", 1),
        ("Telephone __ E-mail", "Telephone E-mail", None),
        ("__________", "", 2),
    ):
        assert (await plan.handle_replace_words(0, words, spoken, occurrence=which))["ok"]
    parts = [{"type": "paragraph"}, {"starts_with": "E-mail", "type": "paragraph"}]
    assert (await plan.handle_split_element(0, parts))["ok"]
    await plan.read_back()
    assert plan.reading(0) == "Telephone\n\nE-mail"
    assert not plan.unfinished([0])


@pytest.mark.parametrize("replaced_first", [True, False])
async def test_replaced_words_in_two_paragraphs_of_a_cell_are_said_once(tmp_path: Path, replaced_first: bool) -> None:
    path = _pdf(tmp_path / "words.pdf", [[("Week four", 12, 600)]], shapes=_beside((REPORTS, 600)))
    cells = [
        {"row": 0, "col": 0, "text": "Week four", "bbox": {"l": 70.0, "b": 596.0, "r": 130.0, "t": 612.0}},
        {"row": 0, "col": 1, "text": REPORTS, "bbox": {"l": 198.0, "b": 596.0, "r": 500.0, "t": 612.0}},
    ]
    table = {"type": "table", "page": 0, "num_rows": 1, "num_cols": 2, "cells": cells}
    plan = await _compiled(path, _structure([table | {"bbox": {"l": 68.0, "b": 594.0, "r": 502.0, "t": 614.0}}]))
    replace = ("(excerpts) : Field trip", "(excerpts) Field trip", 0, 1)
    if replaced_first:
        assert (await plan.handle_replace_words(0, *replace))["ok"]
    html = "<p>Reports, 1842 (excerpts) :</p><p>Field trip on the bridge</p>"
    assert (await plan.handle_write_cells(0, [{"row": 0, "col": 1, "html": html}]))["ok"]
    if not replaced_first:
        assert (await plan.handle_replace_words(0, *replace))["ok"]
    await plan.read_back()
    assert "<p>Reports, 1842 (excerpts)</p> <p>Field trip on the bridge</p>" in plan.reading(0)
    assert not plan.unfinished([0])


async def test_a_language_is_marked_in_both_parts_of_words_that_are_split(tmp_path: Path) -> None:
    text = "He wrote le temps perdu et le temps retrouve in the margin."
    path = _pdf(tmp_path / "words.pdf", [[(text, 12, 600)]])
    plan = await _compiled(path, _structure([_element("paragraph", text, 600)]))
    assert (await plan.handle_mark_language(0, "le temps perdu et le temps retrouve", "fr"))["ok"]
    split = await plan.handle_split_element(0, [{"type": "paragraph"}, {"starts_with": "et le temps", "type": "paragraph"}])
    await plan.read_back()
    assert plan.reading(0).count('<lang fr>') == 2
    assert '<lang fr>et le temps retrouve</lang> in the margin.' in plan.reading(0)
    [_, second] = [part["id"] for part in split["parts"]]
    assert (await plan.handle_mark_language(second, "et le temps retrouve", ""))["ok"]
    await plan.read_back()
    assert plan.reading(0).count('<lang fr>') == 1


async def test_replacing_words_must_name_one_place_of_whole_words_on_one_side_of_a_link(
    tmp_path: Path,
) -> None:
    path = _pdf(tmp_path / "words.pdf", [[(BODY, 12, 600)]])
    _add_links(path, (_link_over(path, "forty boats"), "https://example.edu/boats"))
    plan = await _compiled(path, _structure([_element("paragraph", BODY, 600)]))

    for words in ("the", "counted forty", "eighty"):
        assert not (await plan.handle_replace_words(0, words, "something else"))["ok"], words
    assert not plan.structure["elements"][0].get("passages")

    assert (await plan.handle_replace_words(0, "the", "a", occurrence=2))["ok"]
    await plan.handle_compile_and_verify()
    assert "The survey" in plan.reading(0) and "in a harbor." in plan.reading(0)


async def test_a_reader_is_told_what_was_changed_and_why(tmp_path: Path) -> None:
    """A reader who sees only how things are now can ask for the opposite of
    what another reader had changed, page or whole document."""
    path = _pdf(tmp_path / "changed.pdf", [[(BODY, 12, 600), (NOTICE, 12, 400)]])
    structure = _structure([_element("paragraph", BODY, 600), _element("paragraph", NOTICE, 400)])
    problem = {"page": 1, "kind": "heading", "quote": NOTICE, "problem": "It heads a part", "fix": "Make it a heading"}

    def reader(text: str) -> dict[str, Any]:
        wrong = "Page 1, as a" in text and not _is_arbiter(text) and f"# {NOTICE}" not in text
        return _found(problem) if wrong else _found()

    fixer = Model("fixer", _script(_say("Done."), _call(("update_elements", {"edits": [{"id": 1, "type": "heading", "level": 1}]}))))
    first, second = Model("a", reader), Model("b", reader)
    await _run(path, structure, fixer, [first, second])

    def pages(model: Model) -> list[str]:
        return [text for text in model.sent if "Page 1, as a" in text and not _is_document_review(text)]

    before = [text for text in pages(first) if f"# {NOTICE}" not in text]
    after = [text for text in pages(first) if f"# {NOTICE}" in text]
    assert before and after
    assert "Make it a heading" not in before[0]
    assert all("It heads a part" in text and "Make it a heading" in text for text in after)
    # The second reading is of the page afresh, and what it finds goes to the judge.
    assert pages(second) and not any("Make it a heading" in text for text in pages(second))


@pytest.mark.parametrize("fixed", [True, False])
async def test_who_checks_a_report_again_is_told_if_the_page_is_no_longer_read_so(tmp_path: Path, fixed: bool) -> None:
    """A report quotes a flat list. The words stay when it is fixed; how deep they are does not."""
    lines = [("1. X is most likely", 600), ("a. light", 580)]
    path = _pdf(tmp_path / "exam.pdf", [[(text, 12, y) for text, y in lines]])
    structure = _structure([_element("list_item", text, y) for text, y in lines])
    problem = {"page": 1, "kind": "list", "quote": "- a. light", "problem": "It is flat", "fix": "Nest it"}
    edit = _call(("update_elements", {"edits": [{"id": 1, "level": 2} if fixed else {"id": 0, "actual_text": "1. X is most likely this"}]}))
    judge = Model("j", lambda text: _say(json.dumps({"real": "changed since" not in text, "why": "I looked."})))
    fixer = Model("fixer", _script(_say("Done."), edit))
    await _run(path, structure, fixer, [_happy("a"), _content_with("b", problem, "- a. light")], judge)
    [again] = [text for text in judge.sent if "changed since" in text]
    assert ("no longer spoken so" in again) == fixed


@pytest.mark.parametrize("real", [True, False])
async def test_what_the_fixer_cannot_fix_goes_to_a_person_if_it_is_a_problem(tmp_path: Path, real: bool) -> None:
    path = _pdf(tmp_path / "left.pdf", [[(BODY, 12, 600), (NOTICE, 12, 400)]])
    structure = _structure([_element("paragraph", BODY, 600), _element("paragraph", NOTICE, 400)])
    problem = {"page": 1, "kind": "other", "quote": NOTICE, "problem": "Read in the wrong place"}
    reviewer = _content_with("a", problem, NOTICE)
    left: list[str] = []

    def fixer(text: str) -> dict[str, Any]:
        if "Problems to fix" in text and not left:
            left.append(text)
            return _call(("cannot_fix", {"problem_id": "P1", "reason": "No tool moves it."}))
        return _say("Nothing more to do.")

    judge = Model("j", lambda text: _say(json.dumps({"real": real, "why": "I looked."})))
    result = await _run(path, structure, Model("fixer", fixer), [reviewer, reviewer], judge)

    assert "No tool moves it." in judge.sent[0] and len(judge.sent) == len(left) == 1
    assert result.audit["review"] == ("unresolved" if real else "passed")
    assert [(p["quote"], p["cannot_fix"]) for p in result.audit["unresolved"]] == (
        [(NOTICE, "No tool moves it.")] if real else []
    )


@pytest.mark.parametrize("solved", [True, False])
@pytest.mark.parametrize("says_so", [True, False])
async def test_what_needs_two_pages_changed_goes_to_a_fixer_who_can_change_both(
    tmp_path: Path, solved: bool, says_so: bool
) -> None:
    """A page's own fixer keeps to it while others work on the rest. It may
    say that it can't do it alone, or only try and fail."""
    path = _pdf(tmp_path / "both.pdf", [[(BODY, 12, 600)], [(NOTICE, 12, 600)], [("Closing words.", 12, 600)]])
    texts = (BODY, NOTICE, "Closing words.")
    structure = _structure([_element("paragraph", text, 600, page=n) for n, text in enumerate(texts)], pages=3)
    problem = {"page": 1, "kind": "heading", "quote": BODY, "problem": "It heads the notice", "fix": "Join them"}
    calls: list[str] = []

    def reads(text: str) -> dict[str, Any]:
        if _is_arbiter(text):
            return _say(json.dumps({"real": f"# {BODY}" not in text, "why": "I looked."}))
        return _found(problem) if not _is_document_review(text) and "Page 1 of " in text and f"# {BODY}" not in text else _found()

    def fixer(text: str) -> dict[str, Any]:
        if "Problems to fix" not in text:
            return _say("Nothing more to do.")
        if "Your job is pages [1, 2]." in text and ("The notice has to change." if says_so else "It stays a paragraph.") in text:
            calls.append("both")
            if solved:
                edits = [{"id": 0, "type": "heading", "level": 1}, {"id": 1, "type": "heading", "level": 2}]
                return _call(("update_elements", {"edits": edits}), ("finish", {"summary": "done"}))
        else:
            calls.append("one" if "Your job is page 1." in text else "both")
        if says_so:
            return _call(("cannot_fix", {"problem_id": "P1", "reason": "The notice has to change."}))
        return _call(("finish", {"summary": "It stays a paragraph."}))

    result = await _run(path, structure, Model("fixer", fixer), [Model("a", reads)])
    assert calls.index("both") == (1 if says_so else calls.count("one"))
    assert not solved or calls.count("both") == 1
    assert result.audit["review"] == ("passed" if solved else "unresolved")
    assert [p["quote"] for p in result.audit["unresolved"]] == ([] if solved else [BODY])
    assert [e["type"] for e in result.structure_json["elements"]][:2] == ["heading" if solved else "paragraph"] * 2


async def test_a_page_is_not_read_for_what_only_the_whole_document_shows(tmp_path: Path) -> None:
    """A report about the bookmarks names a page. Its reader has not seen the
    bookmarks, and can only repeat what it is told of them."""
    path = _pdf(tmp_path / "marks.pdf", [[(TITLE, 20, 700), (BODY, 12, 600)], [(NOTICE, 12, 600)]])
    structure = _structure(
        [_element("heading", TITLE, 700, level=1), _element("paragraph", BODY, 600), _element("paragraph", NOTICE, 600, page=1)]
    )
    wrong = {"page": 1, "kind": "bookmarks", "quote": TITLE, "problem": "It is named badly", "fix": "Name it Boats"}

    def reader(text: str) -> dict[str, Any]:
        return _found(wrong) if _is_document_review(text) and "Name it Boats" not in text else _found()

    fixer = Model(
        "fixer",
        lambda text: _call(
            ("update_elements", {"edits": [{"id": 1, "actual_text": f"{BODY} Seen."}]}),
            ("set_bookmark_plan", {"entries": [{"title": "Boats", "page": 1, "level": 1}]}),
        )
        if "It is named badly" in text
        else _say("Done."),
    )
    first, second = Model("a", reader), Model("b", reader)
    await _run(path, structure, fixer, [first, second])
    sent = [*first.sent, *second.sent]
    pages = [text for text in sent if "Page 1, as a" in text and not _is_document_review(text)]
    assert any("Seen." in text for text in pages)
    assert not any("It is named badly" in text for text in pages)
    assert any("It is named badly" in text for text in sent if _is_document_review(text))


async def test_bookmarks_that_are_the_headings_are_not_listed_beside_them(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "marks.pdf", [[(TITLE, 20, 700), (BODY, 12, 600)]])
    plan = await _compiled(
        path, _structure([_element("heading", TITLE, 700, level=1), _element("heading", BODY, 600, level=2)])
    )
    assert plan.bookmarks_are_the_headings()
    assert plan.handle_set_bookmark_plan([{"title": "Boats", "page": 0, "level": 1}])["ok"]
    await plan.read_back()
    assert not plan.bookmarks_are_the_headings()


@pytest.mark.parametrize(("limit", "allowed"), [("PICTURE_BYTES", 1), ("PICTURES_IN_A_REQUEST", 3)])
async def test_the_document_reviewer_sees_every_page_however_many_there_are(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: str, allowed: int
) -> None:
    """A request can carry only so much, and so many pictures, so the pages are
    read in parts, and a problem is judged with the part that has its page."""
    monkeypatch.setattr(model_led_remediation, limit, allowed)
    names = [f"Section {n}" for n in range(1, 19)]
    path = _pdf(tmp_path / "long.pdf", [[(name, 20, 700), (BODY, 12, 600)] for name in names])
    structure = _structure(
        [
            element
            for page, name in enumerate(names)
            for element in (
                _element("heading", name, 700, page=page, size=20, level=1 if page == 0 else 2),
                _element("paragraph", BODY, 600, page=page),
            )
        ],
        pages=len(names),
    )
    problem = {"page": 18, "kind": "heading", "quote": "Section 18", "problem": "Its level is wrong"}

    def second(text: str) -> dict[str, Any]:
        return _found(problem) if _is_document_review(text) and "Pages 17 to 18" in text else _found()

    first, judge = _happy("a"), Model("j", lambda text: _say('{"real": false, "why": "It is right."}'))
    result = await _run(path, structure, _happy("fixer"), [first, Model("b", second)], judge)

    read = [text for text in first.sent if _is_document_review(text)]
    assert [any(f"Pages {part}, small" in text for text in read) for part in ("1 to 8", "9 to 16", "17 to 18")] == [
        True, True, True,
    ]
    [judged] = judge.sent
    assert "Pages 17 to 18" in judged and "Section 18" in judged
    assert result.audit["review"] == "passed"


async def test_a_fixer_can_look_across_pages(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "ten.pdf", [[(BODY, 12, 600)] for _ in range(10)])
    plan = await _compiled(
        path, _structure([_element("paragraph", BODY, 600, page=n) for n in range(10)], pages=10)
    )
    shown, pictures = await run_tool(plan, "look_across_pages", {"first_page": 2, "last_page": 41})
    assert shown == {"ok": True, "pages_shown": [2, 10]} and len(pictures) == 2
    refused, pictures = await run_tool(plan, "look_across_pages", {"first_page": 13, "last_page": 15})
    assert not refused["ok"] and not pictures


async def test_words_quoted_with_the_readers_marks_are_found_close_up(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "links.pdf", [[(BODY, 12, 600)]])
    _add_links(path, ([72, 596, 100, 612], "https://example.edu/boats"))
    plan = await _compiled(path, _structure([_element("paragraph", BODY, 600)]))
    quote = plan.reading(0)
    assert "<link>" in quote

    shown = await plan.close_up(0, quote)
    assert any(block.get("type") == "image_url" for block in shown)
    assert BODY in " ".join(str(block.get("text", "")).replace("\n", " ") for block in shown)


async def test_a_link_to_a_named_place_says_which_page_it_goes_to(tmp_path: Path) -> None:
    """A link may name its destination, which the file's table of names places."""
    path = _pdf(tmp_path / "named.pdf", [[(BODY, 12, 600)], [(NOTICE, 12, 600)]])
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        second = pdf.pages[1].obj
        place = pikepdf.Array([second, pikepdf.Name.XYZ, 0, 792, 0])
        pdf.Root.Names = pikepdf.Dictionary(
            Dests=pdf.make_indirect(pikepdf.Dictionary(Names=pikepdf.Array([pikepdf.String("section.1"), place])))
        )
        pdf.Root.Dests = pdf.make_indirect(pikepdf.Dictionary({"/notes": place}))
        pdf.pages[0].Annots = pikepdf.Array(
            pdf.make_indirect(
                pikepdf.Dictionary(
                    Type=pikepdf.Name.Annot, Subtype=pikepdf.Name.Link, Rect=[300, 700, 400, 760], **target
                )
            )
            for target in (
                {"A": pikepdf.Dictionary(S=pikepdf.Name.GoTo, D=pikepdf.String("section.1"))},
                {"Dest": pikepdf.Name("/notes")},
            )
        )
        pdf.save(path)
    plan = await _compiled(
        path,
        _structure([_element("paragraph", BODY, 600), _element("paragraph", NOTICE, 600, page=1)], pages=2),
    )
    assert plan.annotation_note(0).count("goes to page 2 of this document") == 2


async def test_a_link_with_no_words_says_what_it_lies_on(tmp_path: Path) -> None:
    """So a label can say what a link on a picture is, not borrow the words beside it."""
    path = _pdf(tmp_path / "logo.pdf", [[(TITLE, 24, 700), (BODY, 12, 600)]])
    logo = _element("figure", "", 400)
    logo["bbox"] = {"l": 300.0, "b": 380.0, "r": 400.0, "t": 480.0}
    _add_links(path, ([305, 385, 395, 475], "https://example.edu/"))
    plan = await _compiled(
        path, _structure([_element("heading", TITLE, 700, size=24, level=1), _element("paragraph", BODY, 600), logo])
    )
    assert "on element 2 (figure)" in plan.annotation_note(0)


async def test_the_pieces_of_a_link_in_a_silent_footer_are_one_link(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "footer.pdf", [[(BODY, 12, 600), ("Shared under an open license", 9, 40)]])
    place = "https://example.edu/license"
    _add_links(
        path, ([72, 38, 120, 50], place), ([118, 38, 124, 50], place), ([122, 38, 190, 50], place),
        ([190, 38, 200, 50], "https://example.edu/help"),
    )
    plan = await _compiled(path, _structure([_element("paragraph", BODY, 600), _element("artifact", "Shared", 40)]))
    assert plan.reading(0).count("<link>") == 2 and plan.annotation_note(0).count("goes to") == 2
    # A label for any piece is the link's.
    assert plan.handle_set_link_labels([{"page": 0, "index": 2, "label": "Open license"}])["ok"]
    checked = await plan.handle_compile_and_verify()
    assert plan.reading(0).count("<link>Open license</link>") == 1 == plan.reading(0).count("license")
    assert not checked["verapdf"]["failed_rules"]


async def test_a_link_with_no_words_beside_one_to_the_same_place_is_the_rest_of_it(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "rest.pdf", [[(BODY, 12, 600)]])
    words, place = _link_over(path, "survey"), "https://example.edu/who"
    end = _link_over(path, "harbor")
    # Past the end of the text, where only a space was.
    _add_links(path, (end, place), ([end[2] + 5, end[1], end[2] + 8, end[3]], place), (words, "https://example.edu/"))
    text = _element("paragraph", BODY, 600)
    text["bbox"]["r"] = end[2] + 3
    plan = await _compiled(path, _structure([text]))
    assert plan.reading(0).count("<link>") == 2 and "example" not in plan.reading(0)


async def test_labels_reach_the_link_and_field_they_were_written_for(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "form.pdf", [[(BODY, 12, 600)]])
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        link = pikepdf.Dictionary(
            Type=pikepdf.Name.Annot,
            Subtype=pikepdf.Name.Link,
            Rect=[72, 540, 200, 556],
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
    assert plan.handle_update_form_fields([{"page": 0, "index": 1, "tooltip": "Boat name"}])["ok"]
    assert not plan.handle_update_form_fields([{"page": 0, "index": 9, "tooltip": "None"}])["ok"]
    await plan.handle_compile_and_verify()

    assert plan.annotations[0]["links"][0]["label"] == "Boat counts"
    assert plan.annotations[0]["fields"][1]["label"] == "Boat name"
    assert plan.annotations[0]["fields"][0]["label"] != "Boat name"


def _widget(name: str, rect: list[float], **more: Any) -> pikepdf.Dictionary:
    keys = {"FT": pikepdf.Name.Tx, "T": pikepdf.String(name), "Rect": rect, "F": 4} | more
    return pikepdf.Dictionary(Type=pikepdf.Name.Annot, Subtype=pikepdf.Name.Widget, **keys)


def _with_fields(path: Path, boxes: dict[str, list[float]]) -> Path:
    """Text fields on a file's first page, by name."""
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        fields = pikepdf.Array(pdf.make_indirect(_widget(name, box)) for name, box in boxes.items())
        pdf.pages[0].Annots = fields
        pdf.Root.AcroForm = pdf.make_indirect(pikepdf.Dictionary(Fields=fields))
        pdf.save(path)
    return path


async def test_form_fields_with_the_same_name_are_pointed_out(tmp_path: Path) -> None:
    boxes = {"Employer": [100.0, 400, 200, 420], "City": [100.0, 300, 200, 320], "employer": [100.0, 200, 200, 220]}
    path = _with_fields(_pdf(tmp_path / "form.pdf", [[(BODY, 12, 600)]]), boxes)
    plan = await _compiled(path, _structure([_element("paragraph", BODY, 600)]))
    first, city, second = plan.annotation_note(0).splitlines()
    assert "same as field 2" in first and "same as field 0" in second and "same" not in city

    plan.handle_update_form_fields([{"page": 0, "index": 2, "tooltip": "Second employer"}])
    await plan.read_back()
    assert "same" not in plan.annotation_note(0)


def _pixels(picture: str) -> Image.Image:
    return Image.open(io.BytesIO(base64.b64decode(picture.split(",", 1)[1]))).convert("RGB")


@pytest.mark.parametrize("rotate", [0, 90, 180, 270])
async def test_a_page_is_shown_with_its_form_fields(tmp_path: Path, rotate: int) -> None:
    """What they show themselves, as in a PDF reader, and where each one is."""
    path = _pdf(tmp_path / "form.pdf", [[(BODY, 12, 600)], [(NOTICE, 12, 600)]])
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        chosen = pdf.make_stream(b"1 0 0 rg 0 0 100 50 re f", Type=pikepdf.Name.XObject,
                                 Subtype=pikepdf.Name.Form, BBox=[0, 0, 100, 50])
        fields = pikepdf.Array(
            [
                pdf.make_indirect(_widget("chosen", [100, 400, 200, 450], AP=pikepdf.Dictionary(N=chosen))),
                pdf.make_indirect(_widget("blank", [300, 200, 500, 260])),
            ]
        )
        pdf.pages[0].Annots, pdf.pages[0].Rotate = fields, rotate
        pdf.Root.AcroForm = pdf.make_indirect(pikepdf.Dictionary(Fields=fields))
        pdf.save(path)
    plan = await _compiled(path, _structure([_element("paragraph", BODY, 600), _element("paragraph", NOTICE, 600, page=1)], 2))

    def at(picture: Image.Image, x: float, y: float) -> tuple[int, ...]:
        """The color at a point of the page as it is written."""
        x, y = {0: (x, 792 - y), 90: (y, x), 180: (612 - x, y), 270: (792 - y, 612 - x)}[rotate]
        across, down = (612, 792) if rotate % 180 == 0 else (792, 612)
        return picture.getpixel((int(x * picture.width / across), int(y * picture.height / down)))

    plain = _pixels(await plan.clean_image(0))
    red, green, _ = at(plain, 150, 425)
    assert red > 200 and green < 60
    assert min(at(plain, 400, 230)) > 240 and min(at(plain, 400, 200)) > 240

    for picture in (await plan.fields_image(0), (await plan.page_view(0))[1]["image_url"]["url"]):
        numbered = _pixels(str(picture))
        assert min(at(numbered, 400, 230)) > 240
        # The line around the blank one, on each of its sides.
        for x, y in ((400, 200.5), (400, 259.5), (300.5, 230), (499.5, 230)):
            assert min(at(numbered, x, y)) < 160
    assert await plan.fields_image(1) is None

    reviewers = Reviewers(plan, [], "low")
    pictures = [
        sum(block["type"] == "image_url" for block in await reviewers.page_content(page)) for page in (0, 1)
    ]
    assert pictures == [2, 1]


async def test_what_a_form_field_holds_is_told_apart_from_its_name(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "form.pdf", [[(BODY, 12, 600)]])
    options = pikepdf.Array([pikepdf.Array([pikepdf.String("1"), pikepdf.String("Pick a term")]), pikepdf.String("Fall")])
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        fields = pikepdf.Array(
            pdf.make_indirect(_widget(name, [72, y, 200, y + 16], TU=pikepdf.String(name), **more))
            for name, y, more in (
                ("Term", 500, {"FT": pikepdf.Name.Ch, "Opt": options, "V": pikepdf.String("1")}),
                ("Year", 450, {"V": pikepdf.String("2024")}),
                ("Agreed", 400, {"FT": pikepdf.Name.Btn, "V": pikepdf.Name.Off}),
            )
        )
        pdf.pages[0].Annots = fields
        pdf.Root.AcroForm = pdf.make_indirect(pikepdf.Dictionary(Fields=fields))
        pdf.save(path)
    plan = await _compiled(path, _structure([_element("paragraph", BODY, 600)]))
    assert [field["value"] for field in plan.annotations[0]["fields"]] == ["Pick a term", "2024", ""]
    term, year, agreed = plan.annotation_note(0).splitlines()
    assert "Pick a term" in term and "2024" in year and "Off" not in agreed


async def test_a_heading_is_listed_as_it_is_spoken(tmp_path: Path) -> None:
    """Not in the garbled characters the file has for it."""
    path = _pdf(tmp_path / "t.pdf", [[("Lecture14:Limits", 24, 700), (BODY, 12, 600)]])
    plan = await _compiled(
        path,
        _structure([_element("heading", "Lecture14:Limits", 700, size=24, level=2), _element("paragraph", BODY, 600)]),
    )
    assert plan.handle_update_elements([{"id": 0, "actual_text": "Lecture 14: Limits"}])["ok"]
    await plan.read_back()
    assert [heading["text"] for heading in plan.handle_get_document_map()["headings"]] == ["Lecture 14: Limits"]
    assert "Lecture 14: Limits" in plan.held_levels_note()


async def test_who_judges_a_document_sees_what_is_marked_as_another_language(tmp_path: Path) -> None:
    pages = [[(BODY, 12, 600)], [("Hola a todos", 12, 600)], [(BODY, 12, 600), ("Hola a todos", 12, 500)]]
    path = _pdf(tmp_path / "t.pdf", pages)
    plan = await _compiled(
        path,
        _structure([_element("paragraph", text, y, page=n) for n, page in enumerate(pages) for text, _, y in page], 3),
    )
    reviewers = Reviewers(plan, [], "low")
    fixers = Fixers(plan, cast(Any, _happy("f")), reviewers, "", "low")
    before = reviewers._digest(None, found=False)
    assert not plan.other_languages_note()

    assert plan.handle_update_elements([{"id": eid, "lang": "es"} for eid in (1, 3)])["ok"]
    await plan.read_back()
    words = len(BODY.split())
    note = f"- es: page 2 (all of its 3 words), page 3 (3 of its {words + 3} words)"
    assert plan.other_languages_note() == note
    [part] = await reviewers.page_parts()
    assert note in _shown([{"content": await reviewers.document_content(part)}])
    assert note in fixers._document_now()
    # A language put right is looked at again.
    assert reviewers._digest(None, found=False) != before


def test_words_are_counted_in_the_language_they_are_marked_in() -> None:
    reading = (
        "# One <lang fr>deux trois</lang> four\n\n"
        '<table lang="es"><tr><td>cinco</td><td lang="fr">six - <lang en>seven</lang> sept</td></tr></table>\n\n'
        "- eight [Field 0: a text field, Name]"
    )
    assert words_by_language(reading) == {"": 3, "fr": 4, "es": 1, "en": 1}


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


def test_two_reviewers_on_the_same_words_are_one_problem() -> None:
    merged = merge_problems(
        [
            _problem(models={"a"}),
            _problem(models={"b"}, quote=f"{NOTICE} Thank you."),
            _problem(models={"b"}, page=1),
        ]
    )
    assert [p.models for p in merged] == [{"a", "b"}, {"b"}]


def test_two_reports_from_one_reviewer_are_two_problems() -> None:
    reports = [
        _problem(models={"a"}, kind="wrong_words", quote=BODY, problem="It begins with a small letter"),
        _problem(models={"a"}, kind="wrong_words", quote="forty", problem="The page prints fourteen"),
    ]
    assert [p.problem for p in merge_problems(reports)] == [p.problem for p in reports]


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
            _call(("update_elements", {"edits": [{"id": 1, "type": "heading", "level": 2}]})),
        ),
    )
    result = await _run(path, structure, fixer, [Model("a", review), _happy("b")])

    assert result.audit["review"] == "passed"
    assert result.audit["rounds"] == 2
    assert [e["type"] for e in result.structure_json["elements"]] == ["heading", "heading"]
    # The second fixer is told what the first one tried.
    assert any("did not solve it" in sent and '"type": "note"' in sent for sent in fixer.sent)


async def test_changes_and_finish_take_one_turn(tmp_path: Path) -> None:
    path, structure = _report(tmp_path)
    fixer = Model(
        "fixer",
        _script(
            _call(
                ("add_element", {"line_ids": ["1:0"], "type": "paragraph"}),
                ("finish", {"summary": "Spoke the notice."}),
            )
        ),
    )
    result = await _run(path, structure, fixer, [_happy("a")])

    assert result.audit["review"] == "passed"
    page = result.audit["fixers"][0]
    # A single page and its title are one job.
    assert (page["places"], page["turns"], page["summary"]) == ([1, None], 1, "Spoke the notice.")


async def test_a_fixer_cannot_finish_with_text_unaccounted_for(tmp_path: Path) -> None:
    path, structure = _report(tmp_path)
    fixer = Model(
        "fixer",
        _script(
            _call(("finish", {"summary": "All good."})),
            _call(
                ("add_element", {"line_ids": ["1:0"], "type": "paragraph"}), ("finish", {"summary": "Spoken."})
            ),
        ),
    )
    result = await _run(path, structure, fixer, [_happy("a")])

    assert "This is not finished yet" in fixer.sent[1] and NOTICE in fixer.sent[1]
    assert result.audit["fixers"][0]["summary"] == "Spoken."


async def test_a_fixer_is_done_once_what_it_changed_is_heard(tmp_path: Path) -> None:
    """The file is made again before anyone is told what it still leaves silent."""
    path, structure = _report(tmp_path)
    structure["elements"].append(_element("artifact", NOTICE, 560))
    speak = ("update_elements", {"edits": [{"id": 2, "type": "paragraph"}]})
    fixer = Model("fixer", _script(_call(speak, ("finish", {"summary": "Spoke the notice."}))))
    result = await _run(path, structure, fixer, [_happy("a")])

    assert result.audit["review"] == "passed"
    assert result.audit["fixers"][0]["turns"] == 1


async def test_a_fixer_that_goes_on_sees_what_its_changes_did(tmp_path: Path) -> None:
    path, structure = _report(tmp_path)
    fixer = Model(
        "fixer", _script(_call(("add_element", {"line_ids": ["1:0"], "type": "heading", "level": 2})))
    )
    await _run(path, structure, fixer, [_happy("a")])

    assert f"## {NOTICE}" not in fixer.sent[0]
    assert f"## {NOTICE}" in fixer.sent[1]


async def test_a_fixer_is_shown_again_only_what_is_different(tmp_path: Path) -> None:
    path, structure = _report(tmp_path)
    turns = [
        _call(("add_element", {"line_ids": ["1:0"], "type": "paragraph"})),
        _call(("update_elements", {"edits": [{"id": 1, "actual_text": BODY.upper()}]}), ("zoom", {"page": 1, "id": 1})),
    ]
    fixer = Model("fixer", _script(*turns))
    await _run(path, structure, fixer, [_happy("a")])

    first, second = (now[len(before):].splitlines() for before, now in pairwise(fixer.sent[:3]))
    assert f"+{NOTICE}" in first and not any(line.startswith("+") and BODY in line for line in first)
    assert f"- {BODY}" in second and f"+{BODY.upper()}" in second
    assert not any(line.startswith("+") and NOTICE in line for line in second)


async def test_everything_about_a_page_is_asked_in_one_conversation(tmp_path: Path) -> None:
    path, structure = _report(tmp_path)
    fixer, reader = Model("fixer", _script()), _happy("a")
    await _run(path, structure, fixer, [reader, _happy("b")])

    page = {name for sent, name in zip(reader.sent, reader.conversations, strict=True) if not _is_document_review(sent)}
    assert page == set(fixer.conversations) and len(page) == 1 and None not in page


async def test_bookmarks_are_the_headings_unless_the_fixer_lists_them(tmp_path: Path) -> None:
    path, structure = _report(tmp_path)
    structure["elements"][1] = _element("heading", BODY, 600, level=2)
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        with pdf.open_outline() as outline:
            outline.root.append(pikepdf.OutlineItem("Structure Bookmarks"))
        pdf.save(path)
    plan = await _compiled(path, structure)
    assert [(b["title"], b["level"], b["page"]) for b in plan.bookmarks] == [(TITLE, 1, 0), (BODY, 2, 0)]

    plan.handle_set_bookmark_plan([{"title": "Boats 1 to 4", "page": 0, "level": 1}])
    for read in (plan.read_back, plan.handle_compile_and_verify):
        await read()
        assert [(b["title"], b["page"]) for b in plan.bookmarks] == [("Boats 1 to 4", 0)]


async def test_only_changed_pages_are_made_again_and_they_read_the_same(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made: list[set[int]] = []
    tag_pdf = model_led_plan.tag_pdf

    async def recorded(**kwargs: Any) -> Any:
        result = await tag_pdf(**kwargs)
        made.append(result.pages_tagged)
        return result

    monkeypatch.setattr(model_led_plan, "tag_pdf", recorded)
    count = 9
    pages = [[(f"Part {n}", 18, 700), (f"Boats in part {n}.", 12, 600), (NOTICE, 9, 30)] for n in range(count)]
    pages[6][1] = ("The survey counted forty", 12, 600)
    pages[7][1] = ("boats in the harbor.", 12, 600)
    elements: list[dict[str, Any]] = []
    for n in range(count):
        elements += [
            _element("heading", f"Part {n}", 700, page=n, size=18, level=(1, 2, 2, 2, 2, 3, 3, 3, 3)[n]),
            _element("paragraph", pages[n][1][0], 600, page=n),
            _element("artifact", NOTICE, 30, page=n, size=9),
        ]
    for n in (6, 7):
        elements[3 * n + 1] |= {"continued_ref": "#/texts/1", "continuation": n == 7}
    plan = await _compiled(_pdf(tmp_path / "parts.pdf", pages), _structure(elements, count))

    def heard() -> list[Any]:
        pages = [[plan.reading(n), plan.silent_note(n), plan.annotation_note(n)] for n in range(count)]
        return [*pages, plan.bookmarks]

    def at(page: int, place: int) -> int:
        return plan.page_elements(page)[place][0]

    changes: list[tuple[dict[str, Any], set[int]]] = [
        ({"id": at(2, 1), "type": "note"}, {2}),
        # The other half of a paragraph that runs over the page comes with it.
        ({"id": at(7, 1), "lang": "fr"}, {6, 7}),
        # The headings under it move up with it.
        ({"id": at(4, 0), "level": 1}, set(range(4, 9))),
        # A new heading takes its place among the bookmarks.
        ({"id": at(5, 1), "type": "heading", "level": 3}, {5}),
        # A line that repeats on fewer pages is still known to repeat.
        ({"id": at(0, 2), "type": "paragraph"}, {0}),
    ]
    for change, expected in changes:
        made.clear()
        assert plan.handle_update_elements([change])["ok"], change
        await plan.read_back()
        assert made == [expected]
        in_part = heard()
        await plan.handle_compile_and_verify()
        assert in_part == heard()

    # What changes nothing that is spoken makes nothing.
    made.clear()
    plan.handle_set_metadata("Harbor Parts", None)
    await plan.read_back()
    assert made == []


async def test_a_line_keeps_its_id_when_the_file_is_made_again(tmp_path: Path) -> None:
    other = "Office hours are on Monday."
    path = _pdf(tmp_path / "notices.pdf", [[(BODY, 12, 600), (NOTICE, 12, 400), (other, 12, 200)]])
    hidden = [_element("artifact", text, y) for text, y in ((NOTICE, 400), (other, 200))]
    plan = await _compiled(path, _structure([_element("paragraph", BODY, 600), *hidden]))
    ids = {line.text: key for key, line in plan.undecided_lines().items()}
    assert set(ids) == {NOTICE, other}

    plan.handle_speak_text([ids[NOTICE]], "paragraph")
    await plan.read_back()
    assert {line.text: key for key, line in plan.undecided_lines().items()} == {other: ids[other]}


async def test_a_fixer_may_take_as_many_turns_as_it_needs(tmp_path: Path) -> None:
    path, structure = _report(tmp_path)
    plan_calls = [
        _call(("update_elements", {"edits": [{"id": 1, "actual_text": f"{BODY} Draft {n}."}]}))
        for n in range(40)
    ]
    fixer = Model("fixer", _script(*plan_calls, _call(("keep_silent", {"line_ids": ["1:0"], "reason": "It is a repeated notice."}))))
    result = await _run(path, structure, fixer, [_happy("a"), _happy("b")])

    assert result.audit["fixers"][0]["turns"] == 41
    assert result.structure_json["elements"][1]["actual_text"] == f"{BODY} Draft 39."


@pytest.mark.parametrize(("rotate", "box"), [(0, [163, 242, 327, 369]), (90, [631, 163, 758, 327])])
async def test_any_part_of_a_page_can_be_seen_enlarged(tmp_path: Path, rotate: int, box: list[int]) -> None:
    """Zooming in on a picture as large as its page gave the same page, smaller."""
    path = _pdf(tmp_path / "poster.pdf", [[(BODY, 12, 700)]], shapes="100 500 100 100 re f\n")
    if rotate:
        with pikepdf.open(path, allow_overwriting_input=True) as pdf:
            pdf.pages[0].Rotate = rotate
            pdf.save(path)
    plan = await _compiled(path, _structure([_element("paragraph", BODY, 700)]))

    def dark(images: list[dict[str, Any]]) -> tuple[float, int]:
        [url] = [block["image_url"]["url"] for block in images if block["type"] == "image_url"]
        with Image.open(io.BytesIO(base64.b64decode(url.split(",", 1)[1]))) as shown:
            grey = shown.convert("L")
            return sum(grey.histogram()[:64]) / (grey.width * grey.height), sum(grey.histogram()[:64])

    _, whole = await run_tool(plan, "inspect_pages", {"pages": [1]})
    result, part = await run_tool(plan, "zoom", {"page": 1, "box": box})
    assert result["ok"]
    (_, on_page), (share, enlarged) = dark(whole), dark(part)
    assert share > 0.97 and enlarged > 3 * on_page
    # Whoever works on one page need not name it.
    assert (await run_tool(plan, "zoom", {"box": box}, pages=[0]))[1][1] == part[1]
    refused, none = await run_tool(plan, "zoom", {"box": box})
    assert not refused["ok"] and not none
    # A page with no part named is all of it, at least as large as it is first shown.
    result, all_of_it = await run_tool(plan, "zoom", {"page": 1})
    assert result["ok"] and on_page <= dark(all_of_it)[1] < enlarged


async def test_a_fixer_that_only_repeats_itself_is_ended(tmp_path: Path) -> None:
    path, structure = _report(tmp_path)
    again = _call(("zoom", {"id": 1}))
    fixer = Model("fixer", lambda text: again)
    result = await _run(path, structure, fixer, [_happy("a")])

    assert {run["ended"] for run in result.audit["fixers"]} == {"repeating"}
    assert max(run["turns"] for run in result.audit["fixers"]) == 3


async def test_what_cannot_be_fixed_is_left_for_a_person_by_name(tmp_path: Path) -> None:
    path, structure = _report(tmp_path)
    problem = {"page": 1, "kind": "order", "quote": BODY, "problem": "Read too late"}
    speak = _call(("add_element", {"line_ids": ["1:0"], "type": "paragraph"}))
    fixer = Model("fixer", _script(speak))
    result = await _run(path, structure, fixer, [_content_with("a", problem, BODY), _happy("b")])

    assert result.audit["review"] == "unresolved"
    assert [(p["page"], p["problem"]) for p in result.audit["unresolved"]] == [(1, "Read too late")]


async def test_a_reviewers_mistake_does_not_hold_a_document(tmp_path: Path) -> None:
    path, structure = _report(tmp_path)
    problem = {"page": 1, "kind": "order", "quote": BODY, "problem": "Read too late"}
    speak = _call(("add_element", {"line_ids": ["1:0"], "type": "paragraph"}))
    fresh = Model(
        "b",
        lambda text: _say('{"real": false, "why": "it is read in order"}') if _is_arbiter(text) else _found(),
    )
    result = await _run(path, structure, Model("fixer", _script(speak)), [_content_with("a", problem, BODY), fresh])

    assert result.audit["review"] == "passed"
    assert [p["problem"] for p in result.audit["settled"]] == ["Read too late"]


async def test_a_mistake_about_a_sentence_does_not_hide_a_wrong_word_in_it(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "body.pdf", [[(BODY, 12, 600)]])
    looked: list[str] = []

    def review(text: str) -> dict[str, Any]:
        if _is_arbiter(text):
            return _say(json.dumps({"real": "fourteen" in text.split("The reported problem")[1], "why": "looked"}))
        if _is_document_review(text) or "fourteen" in text:
            return _found()
        looked.append(text)
        mistaken = {"page": 1, "kind": "wrong_words", "quote": BODY, "problem": "It begins with a small letter"}
        right = {"page": 1, "kind": "wrong_words", "quote": "forty", "problem": "The page prints fourteen"}
        return _found(mistaken) if len(looked) == 1 else _found(right)

    fixer = Model(
        "fixer",
        lambda text: _call(("update_elements", {"edits": [{"id": 0, "actual_text": BODY.replace("forty", "fourteen")}]}))
        if "prints fourteen" in text
        else _call(("dispute_problem", {"problem_id": "P1", "reason": "It is a capital"}))
        if "small letter" in text
        else _say("Looks right."),
    )
    result = await _run(
        path, _structure([_element("paragraph", BODY, 600)]), fixer, [Model("a", review), Model("b", review)]
    )

    assert [p["quote"] for p in result.audit["settled"]] == [BODY]
    assert "fourteen" in json.dumps(result.structure_json["elements"][0])


async def test_a_person_is_not_shown_a_fixers_calls_or_an_error_as_the_reason(tmp_path: Path) -> None:
    lines = [f"Sentence number {n} of the report." for n in (1, 2, 3)]
    path = _pdf(tmp_path / "three.pdf", [[(line, 12, 600)] for line in lines])
    structure = _structure([_element("paragraph", line, 600, page=n) for n, line in enumerate(lines)], pages=3)
    problem = {"page": 2, "kind": "wrong_words", "quote": lines[1], "problem": "The page prints two"}
    tries = iter(range(100))

    def fix(text: str) -> dict[str, Any]:
        if "prints two" not in text:
            return _say("Nothing to do.")
        words = f"{lines[1]} Take {next(tries)}."
        return _call(("update_elements", {"edits": [{"id": 1, "actual_text": words}]}))

    result = await _run(path, structure, Model("fixer", fix), [_content_with("a", problem, "Page 2 of 3, as it looks")])

    [left] = result.audit["unresolved"]
    assert "update_elements" not in left["cannot_fix"]
    assert "Error" not in left["cannot_fix"]


async def test_the_best_title_is_kept_when_later_ones_are_worse(tmp_path: Path) -> None:
    path, structure = _report(tmp_path)
    structure["elements"][2] = _element("paragraph", NOTICE, 400)
    titles = iter(["Harbor Survey", *(f"Draft {n}" for n in range(20))])

    def fix(text: str) -> dict[str, Any]:
        return _call(("set_title", {"title": next(titles)}), ("finish", {"summary": "A better title"}))

    def review(text: str) -> dict[str, Any]:
        if _is_arbiter(text):
            return _say('{"real": true, "why": "it is not on the page"}')
        if not _is_document_review(text):
            return _found()
        kinds = ["title"] if "Harbor Survey\n" in text else ["title", "structure", "language"]
        return _found(*({"page": None, "kind": kind, "quote": kind, "problem": f"The {kind} is wrong"} for kind in kinds))

    result = await _run(path, structure, Model("fixer", fix), [Model("a", review)])

    assert result.audit["review"] == "unresolved"
    assert result.structure_json["title"] == "Harbor Survey"


async def test_fixing_one_problem_and_finding_another_is_progress(tmp_path: Path) -> None:
    """Six different problems in a row, each fixed once it is named."""
    path = _pdf(tmp_path / "body.pdf", [[(BODY, 12, 600)]])
    wanted = ["Amber.", "Birch.", "Cedar.", "Daisy.", "Elder.", "Fern."]

    def review(text: str) -> dict[str, Any]:
        if _is_document_review(text) or wanted[-1] in text:
            return _found()
        done = next((n for n, words in reversed(list(enumerate(wanted))) if words in text), -1)
        return _found({"page": 1, "kind": "wrong_words", "quote": wanted[done + 1], "problem": "It is not said"})

    edits = [
        _call(("update_elements", {"edits": [{"id": 0, "actual_text": f"{BODY} {words}"}]})) for words in wanted
    ]
    fixer = Model("fixer", _script(_say("Looks right."), *edits))
    result = await _run(path, _structure([_element("paragraph", BODY, 600)]), fixer, [Model("a", review)])

    assert result.audit["review"] == "passed"
    assert result.structure_json["elements"][0]["actual_text"].endswith(wanted[-1])


async def test_a_fixer_with_two_problems_is_asked_about_both(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "two.pdf", [[(BODY, 12, 600), (NOTICE, 12, 400)]])

    def review(text: str) -> dict[str, Any]:
        if _is_document_review(text) or ("Amber." in text and "Birch." in text):
            return _found()
        return _found(
            {"page": 1, "kind": "wrong_words", "quote": BODY, "problem": "Amber is not said"},
            {"page": 1, "kind": "wrong_words", "quote": NOTICE, "problem": "Birch is not said"},
        )

    def say(number: int, words: str) -> dict[str, Any]:
        return _call(("update_elements", {"edits": [{"id": number, "actual_text": words}]}))

    fixer = Model(
        "fixer",
        _script(_say("Looks right."), say(0, f"{BODY} Amber."), say(1, f"{NOTICE} Birch."), _call(("finish", {"summary": "Both."}))),
    )
    structure = _structure([_element("paragraph", BODY, 600), _element("paragraph", NOTICE, 400)])
    result = await _run(path, structure, fixer, [Model("a", review)])

    assert "Amber is not said" in fixer.sent[2] and "Birch is not said" in fixer.sent[2]
    assert result.audit["review"] == "passed"
    assert result.audit["rounds"] == 1


async def test_a_reported_page_has_the_same_number_wherever_a_fixer_meets_it(tmp_path: Path) -> None:
    """A problem on one page can name another, in words nobody renumbers, and
    the fixer looks there with its tools."""
    path = _pdf(tmp_path / "three.pdf", [[(f"{BODY} {n}", 12, 600), (NOTICE, 9, 80)] for n in "ABC"])
    parts = [
        part
        for n, name in enumerate("ABC")
        for part in (_element("paragraph", f"{BODY} {name}", 600, page=n), _element("artifact", NOTICE, 80, page=n))
    ]
    problem = {"page": 2, "kind": "heading", "quote": f"{BODY} B", "problem": "It heads page 3", "fix": "Make it one"}

    def review(text: str) -> dict[str, Any]:
        wrong = "Page 2, as a screen reader" in text and f"# {BODY} B" not in text
        return _found(problem) if wrong and not _is_document_review(text) else _found()

    def fix(text: str) -> dict[str, Any]:
        if "It heads page 3" not in text:
            return _call(("finish", {"summary": "done"}))
        if '"elements": [' not in text:
            return _call(("inspect_pages", {"pages": [3]}), ("update_elements", {"edits": [{"id": 4, "type": "note"}]}))
        return _call(("update_elements", {"edits": [{"id": 2, "type": "heading", "level": 1}]}), ("finish", {"summary": "done"}))

    fixer = Model("fixer", fix)
    result = await _run(path, _structure(parts, pages=3), fixer, [Model("a", review)])
    assert result.audit["review"] == "passed"
    [asked] = [text for text in fixer.sent if '"elements": [' in text]
    assert "Your job is page 2." in asked and '"page": 2, "kind": "heading"' in asked
    assert "Page 2, as it looks" in asked and f"Spoken now on page 2:\n{BODY} B" in asked
    assert '"same_on_pages": [1, 3]' in asked
    looked = asked.partition('{"pages": [{"page": 3, "elements": [')[2]
    assert f"{BODY} C" in looked and "Pages [3] are not yours to change" in looked
    plan = await _compiled(path, _structure(parts, pages=3))
    with pytest.raises(ToolError, match="count from 1, up to 3"):
        await run_tool(plan, "inspect_pages", {"pages": [0]})


async def test_a_fixer_can_dispute_a_problem(tmp_path: Path) -> None:
    path, structure = _report(tmp_path)
    problem = {"page": 1, "kind": "order", "quote": BODY, "problem": "Read too late"}
    speak = _call(("add_element", {"line_ids": ["1:0"], "type": "paragraph"}))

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


def _long_report(tmp_path: Path, pages: int) -> tuple[Path, dict[str, Any]]:
    """Every page has a running header that is silent, and a notice nobody has accounted for."""
    notices = [f"Ask at the {desk} desk for permission." for desk in ("north", "south", "east", "west", "upper", "lower")]
    lines = [[("Harbor Survey", 9, 760), (f"{BODY} {n}", 12, 600), (notices[n], 12, 400)] for n in range(pages)]
    path = _pdf(tmp_path / "long.pdf", lines)
    elements = [
        element
        for n in range(pages)
        for element in (
            _element("artifact", "Harbor Survey", 760, size=9, page=n, artifact_type="page_header"),
            _element("paragraph", f"{BODY} {n}", 600, page=n),
            _element("artifact", notices[n], 400, page=n, artifact_type="page_footer"),
        )
    ]
    return path, _structure(elements, pages)


async def test_what_is_wrong_in_one_place_is_what_is_wrong_there_in_the_whole_document(tmp_path: Path) -> None:
    plan = await _compiled(*_long_report(tmp_path, 3))
    assert plan.last_verify is not None
    plan.undescribed_on.add(1)
    plan.last_verify["verapdf"]["failed_rules"] = [{"rule": "7.1-1", "description": "A rule.", "count": 1}]
    plan.last_verify["visual_fidelity"] = {"zero_diff": False, "diff_pages": [2]}

    everything = plan.found_by_checks()
    assert {p.page for p in everything} == {0, 1, 2, None} and {"picture", "standard", "appearance"} <= {
        p.kind for p in everything
    }
    for places in ([0], [1], [2], [None], (0, None), [2, 1]):
        assert plan.found_by_checks(places) == [p for p in everything if p.page in places]


async def test_a_page_is_scored_without_a_look_at_the_others(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each of a long document's pages is scored many times. When that took
    every page each time, 300 pages stopped everything for minutes."""
    plan = await _compiled(*_long_report(tmp_path, 6))
    readers = Reviewers(plan, [cast(Any, _happy("a")), cast(Any, _happy("b"))], "low")
    await readers.review(readers.places())
    looked_at: list[int] = []
    searched: list[int] = []
    elements_of, find_printed = plan.page_elements, plan._find_printed
    monkeypatch.setattr(plan, "page_elements", lambda page: looked_at.append(page) or elements_of(page))
    monkeypatch.setattr(plan, "_find_printed", lambda: searched.append(1) or find_printed())

    assert readers.score((4,)) == (2, 1)
    assert set(looked_at) == {4}

    # What takes the whole document is worked out once for all of its pages,
    # and again when something in it has changed.
    [_, body, _] = (eid for eid, _ in plan.page_elements(4))
    assert plan.handle_update_elements([{"id": body, "type": "note"}])["ok"]
    searched.clear()
    assert [readers.score((page,)) for page in range(6)] == [(2, 1)] * 6
    assert len(searched) == 1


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
            # Each page, then the second one again. The document comes last.
            *[_call(("finish", {"summary": "Looks right."}))] * 2,
            _call(
                ("update_elements", {"edits": [{"id": 2, "type": "heading"}]}),
                ("finish", {"summary": "Made it a heading."}),
            ),
        ),
    )
    reviewer = Model("a", review)
    result = await _run(path, structure, fixer, [reviewer])

    assert result.audit["review"] == "passed"
    read = ["Page 1, as a screen reader" in t for t in reviewer.sent if not _is_document_review(t)]
    assert (read.count(True), read.count(False)) == (1, 2)


async def test_silencing_an_element_by_its_id_says_how_to_do_it(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "blank.pdf", [[(BODY, 12, 600), (NOTICE, 12, 400)]])
    plan = await _compiled(
        path, _structure([_element("paragraph", BODY, 600), _element("paragraph", NOTICE, 400)])
    )
    why = "It repeats what the page already says."
    refused = plan.handle_keep_silent(["1"], why)
    assert not refused["ok"] and "artifact" in refused["error"]

    assert plan.handle_update_elements([{"id": 1, "type": "artifact"}])["ok"]
    await plan.read_back()
    [line] = plan.undecided_lines(0)
    assert plan.handle_keep_silent([line], why)["ok"] and not plan.undecided_lines(0)


async def test_dropping_an_authors_word_has_to_be_meant(tmp_path: Path) -> None:
    text = "Repaso final and Presentationes in May"
    path = _pdf(tmp_path / "words.pdf", [[(text, 12, 600), (BODY, 12, 400)]])
    plan = await _compiled(path, _structure([_element("paragraph", text, 600), _element("paragraph", BODY, 400)]))
    corrected = [{"id": 0, "actual_text": text.replace("tationes", "taciones")}, {"id": 1, "lang": "en"}]

    first = plan.handle_update_elements(corrected)
    assert not first["ok"] and first["applied"] == 1 and '"Presentationes"' in first["errors"][0]
    await plan.read_back()
    assert text in plan.reading(0)
    assert plan.handle_update_elements(corrected)["ok"]
    # Saying more than the file's garbled text does is not questioned.
    assert plan.handle_update_elements([{"id": 1, "actual_text": f"{BODY} Today."}])["ok"]


async def test_a_fixer_can_send_questioned_words_again(tmp_path: Path) -> None:
    garbled, printed = "Academic orks of the Cqllege", "Academic Works of the College"
    path = _pdf(tmp_path / "garbled.pdf", [[(garbled, 12, 600)]])
    change = _call(("update_elements", {"edits": [{"id": 0, "actual_text": printed}]}))
    fixer = Model("fixer", _script(change, change))
    result = await _run(path, _structure([_element("paragraph", garbled, 600)]), fixer, [_happy("a")])

    assert "Cqllege" in fixer.sent[1]
    assert [run["ended"] for run in result.audit["fixers"]] == ["finished"]
    assert result.structure_json["elements"][0]["actual_text"] == printed


async def test_reviewers_see_what_the_file_says_where_other_words_are_spoken(tmp_path: Path) -> None:
    text = "Suppose f(xn) did converge."
    path = _pdf(tmp_path / "math.pdf", [[(text, 12, 600)]])
    spoken = "Suppose f of x sub n did converge."
    fixer = Model("fixer", _script(_call(("update_elements", {"edits": [{"id": 0, "actual_text": spoken}]}))))
    reviewer = _happy("a")
    await _run(path, _structure([_element("paragraph", text, 600)]), fixer, [reviewer])

    [page] = [sent for sent in reviewer.sent if not _is_document_review(sent)]
    assert f'the file has "{text}", spoken as "{spoken}"' in page


async def test_a_later_reader_reads_what_the_first_one_passed(tmp_path: Path) -> None:
    """It reads each page once. The first one checks what it found, before and after a fix."""
    path = _pdf(tmp_path / "two.pdf", [[(BODY, 12, 600)], [(NOTICE, 12, 600), (TITLE, 12, 400)]])
    structure = _structure(
        [
            _element("paragraph", BODY, 600),
            _element("paragraph", NOTICE, 600, page=1),
            _element("paragraph", TITLE, 400, page=1),
        ],
        pages=2,
    )

    def wants(page: int, words: str) -> dict[str, Any]:
        return {"page": page, "kind": "heading", "quote": words, "problem": f"Not a heading: {words}"}

    def first(text: str) -> dict[str, Any]:
        if _is_arbiter(text):
            claimed = NOTICE in text.rsplit("The reported problem", 1)[1]
            return _say(json.dumps({"real": claimed and f"# {NOTICE}" not in text, "why": "seen"}))
        return _found(wants(1, BODY)) if "Page 1, as a" in text and f"# {BODY}" not in text else _found()

    def later(text: str) -> dict[str, Any]:
        if _is_document_review(text) or "Page 2, as a" not in text:
            return _found()
        return _found(*(wants(2, words) for words in (NOTICE, TITLE) if f"# {words}" not in text))

    def fix(text: str) -> dict[str, Any]:
        problems = text.partition("Problems to fix or dispute")[2]
        for element, words in enumerate((BODY, NOTICE)):
            if f"Not a heading: {words}" in problems:
                return _call(("update_elements", {"edits": [{"id": element, "type": "heading"}]}))
        return _call(("finish", {"summary": "Looks right."}))

    fixer = Model("fixer", fix)
    second = Model("b", later)
    result = await _run(path, structure, fixer, [Model("a", first), second])

    assert result.audit["review"] == "passed"
    assert [e["type"] for e in result.structure_json["elements"]] == ["heading", "heading", "paragraph"]
    asked = "".join(text.partition("Problems to fix or dispute")[2] for text in fixer.sent)
    assert [f"Not a heading: {words}" in asked for words in (BODY, NOTICE, TITLE)] == [True, True, False]
    # Neither page was read by it before the first reader passed it, or twice.
    pages = [text for text in second.sent if "as a screen reader speaks it" in text]
    assert len(pages) == 2 and f"# {BODY}" in next(t for t in pages if "Page 1, as a" in t)


async def test_a_page_that_takes_longer_does_not_hold_up_the_headings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """And the whole file is checked once, after both are done."""
    path = _pdf(tmp_path / "two.pdf", [[(BODY, 12, 600)], [(NOTICE, 12, 600)]])
    structure = _structure(
        [_element("paragraph", BODY, 600), _element("paragraph", NOTICE, 600, page=1)], pages=2
    )
    headings_started = asyncio.Event()
    checks: list[str] = []

    async def check(**_: Any) -> ValidationResult:
        checks.append("draft" if not fixer.sent else "finished" if headings_started.is_set() else "early")
        return ValidationResult(compliant=True, violations=[], raw_report={})

    monkeypatch.setattr(model_led_plan, "validate_pdf", check)

    class Fixer(Model):
        async def chat_completion(self, messages: list[dict[str, Any]], **options: Any) -> dict[str, Any]:
            if "Not a heading" in _shown(messages):
                await headings_started.wait()
            return await super().chat_completion(messages, **options)

    def fix(text: str) -> dict[str, Any]:
        if "Your job is the document as a whole" in text:
            headings_started.set()
        elif "Not a heading" in text:
            return _call(("update_elements", {"edits": [{"id": 1, "type": "heading"}]}))
        return _call(("finish", {"summary": "Looks right."}))

    def review(text: str) -> dict[str, Any]:
        wrong = "Page 2, as a" in text and f"# {NOTICE}" not in text
        problem = {"page": 2, "kind": "heading", "quote": NOTICE, "problem": "Not a heading"}
        return _found(problem) if wrong else _found()

    fixer = Fixer("fixer", fix)
    async with asyncio.timeout(60):
        result = await _run(path, structure, fixer, [Model("a", review)])

    assert result.audit["review"] == "passed"
    assert result.structure_json["elements"][1]["type"] == "heading"
    assert checks == ["draft", "finished"]


async def test_a_list_inside_another_is_spoken_set_in(tmp_path: Path) -> None:
    """Also at the top of a page that begins inside a list, and with a dash for a bullet."""
    pages = [["Boats", "Sail", "- Motor"], ["Steam", "Docks"]]
    path = _pdf(
        tmp_path / "lists.pdf",
        [[(text, 12, 600 - 40 * place) for place, text in enumerate(texts)] for texts in pages],
    )
    structure = _structure(
        [
            _element("list_item", text, 600 - 40 * place, page=page)
            for page, texts in enumerate(pages)
            for place, text in enumerate(texts)
        ],
        pages=2,
    )
    plan = await _compiled(path, structure)
    assert plan.reading(0) == "- Boats\n\n- Sail\n\n- Motor"
    flat = plan.page_review_digest(0, levels=False)

    inner = {"Sail", "Motor", "Steam"}
    edits = [{"id": e["_id"], "level": 2} for e in plan.elements if e["text"] in inner]
    assert plan.handle_update_elements(edits)["ok"]
    await plan.read_back()

    assert plan.reading(0) == "- Boats\n\n  - Sail\n\n  - Motor"
    assert plan.reading(1) == f"{LIST_CONTINUED}\n\n  - Steam\n\n- Docks"
    assert plan.page_review_digest(0, levels=False) != flat


async def test_a_paragraph_inside_a_list_item_keeps_the_list_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A question in a list, its answer, and a numbered list the answer leads to."""
    kept = tmp_path / "made.pdf"
    read_back = model_led_plan._read_back_sync

    def keeping(pdf_path: Path, *args: Any) -> Any:
        kept.write_bytes(Path(pdf_path).read_bytes())
        return read_back(pdf_path, *args)

    monkeypatch.setattr(model_led_plan, "_read_back_sync", keeping)
    lines = [("list_item", "What is uncertain?"), ("paragraph", "Some data are lacking."), ("list_item", "1. More length data.")]
    path = _pdf(tmp_path / "answer.pdf", [[(text, 12, 600 - 40 * place) for place, (_, text) in enumerate(lines)]])
    plan = await _compiled(
        path, _structure([_element(kind, text, 600 - 40 * place) for place, (kind, text) in enumerate(lines)])
    )
    answer, numbered = (e["_id"] for e in plan.elements[1:3])
    assert plan.handle_update_elements([{"id": answer, "level": 1}, {"id": numbered, "level": 2}])["ok"]
    await plan.read_back()

    assert plan.reading(0) == "- What is uncertain?\n\n  Some data are lacking.\n\n  - 1. More length data."
    assert [e["text"] for e in plan.elements] == [text for _, text in lines]
    with pikepdf.open(kept) as pdf:
        def lists(node: Any) -> list[Any]:
            kids = node.get("/K") if isinstance(node, pikepdf.Dictionary) else node
            kids = kids if isinstance(kids, pikepdf.Array) else [kids]
            here = [k for k in kids if isinstance(k, pikepdf.Dictionary) and k.get("/S") == "/L"]
            return here or [found for k in kids if isinstance(k, pikepdf.Dictionary) for found in lists(k)]

        [outer] = lists(pdf.Root.StructTreeRoot)
        item, inner = outer.K
        assert (item.S, inner.S) == ("/LI", "/L")
        body = item.K[0] if isinstance(item.K, pikepdf.Array) else item.K
        assert [kid.get("/S") for kid in body.K if isinstance(kid, pikepdf.Dictionary) and "/S" in kid] == ["/P"]


async def test_a_list_goes_on_over_a_page_and_the_fixer_says_where_another_begins(tmp_path: Path) -> None:
    """The layout step groups items a page at a time."""
    pages = [[("Boats", "a"), ("Sails", "b")], [("Docks", "c"), ("Piers", "c")]]
    path = _pdf(
        tmp_path / "lists.pdf",
        [[(text, 12, 600 - 40 * place) for place, (text, _) in enumerate(texts)] for texts in pages],
    )
    structure = _structure(
        [
            _element("list_item", text, 600 - 40 * place, page=page, list_group_ref=group)
            for page, texts in enumerate(pages)
            for place, (text, group) in enumerate(texts)
        ],
        pages=2,
    )
    plan = await _compiled(path, structure)

    async def lists() -> list[int]:
        """How many items each list in the finished file has."""
        await plan.read_back()
        made = tmp_path / "made.pdf"
        await tag_pdf(path, made, plan.export_clean_plan()[0], [], language="en")
        with pikepdf.open(made) as pdf:
            [document] = pdf.Root.StructTreeRoot.K
            return [len(node.K) for node in document.K if node.S == "/L"]

    def begin() -> list[int]:
        return [e["id"] for page in (0, 1) for e in plan.serialize_page_elements(page) if e.get("begins_list")]

    # Two groups on one page are two lists; the second goes on over the page.
    assert await lists() == [1, 3] and begin() == [0, 1]
    assert plan.reading(0) == f"- Boats\n\n{NEW_LIST}\n\n- Sails"
    assert plan.reading(1) == f"{LIST_CONTINUED}\n\n- Docks\n\n- Piers"

    edits = [{"id": 1, "begins_list": False}, {"id": 2, "begins_list": True}]
    assert plan.handle_update_elements(edits)["ok"]
    assert await lists() == [2, 2] and begin() == [0, 2]
    assert plan.reading(0) == "- Boats\n\n- Sails" and plan.reading(1) == f"{NEW_LIST}\n\n- Docks\n\n- Piers"

    # Nothing can go on in a list when what is before it is not in one.
    assert plan.handle_update_elements([{"id": 2, "type": "paragraph"}])["ok"]
    refused = plan.handle_update_elements([{"id": 3, "begins_list": False}])
    assert not refused["ok"] and "element 3" in refused["errors"][0]
    assert "element 2, heard just before it on page 2, is a paragraph" in refused["errors"][0]
    assert not plan.handle_update_elements([{"id": 2, "begins_list": True}])["ok"]


async def test_a_group_whose_first_item_goes_on_in_a_list_is_in_it_whole(tmp_path: Path) -> None:
    """Taking one item into the list before it must not leave the break at the next item."""
    items = [("Boats", "a"), ("Sails", "a"), ("Docks", "b"), ("Piers", "b"), ("Ropes", "b"), ("Knots", "a")]
    path = _pdf(tmp_path / "one.pdf", [[(text, 12, 600 - 40 * place) for place, (text, _) in enumerate(items)]])
    plan = await _compiled(
        path,
        _structure(
            [_element("list_item", text, 600 - 40 * place, list_group_ref=group) for place, (text, group) in enumerate(items)]
        ),
    )
    await plan.read_back()
    assert plan.reading(0).count(NEW_LIST) == 2

    assert plan.handle_update_elements([{"id": 2, "begins_list": False}])["ok"]
    await plan.read_back()
    assert plan.reading(0) == "\n\n".join(f"- {text}" for text, _ in items)


@pytest.mark.parametrize(
    ("mark", "told"), [("\\225 ", True), ("2. ", True), ("\\251 ", True), ("", False)],
    ids=["a bullet", "a number", "a symbol", "no mark"],
)
async def test_the_fixer_is_told_when_it_joins_a_new_item_to_the_last_page(tmp_path: Path, mark: str, told: bool) -> None:
    """Meaning that the list goes on, it says that the item does."""
    began = "1. " if mark == "2. " else mark or "\\225 "
    path = _pdf(tmp_path / "rules.pdf", [[(f"{began}Bring a card", 12, 600)], [(f"{mark}Sign in", 12, 600)]])
    items = [_element("list_item", text, 600, page=page) for page, text in enumerate(("Bring a card", "Sign in"))]
    plan = await _compiled(path, _structure(items, pages=2))

    [joined] = plan.handle_update_elements([{"id": 1, "continued_from_page_before": True}])["joined"]
    assert ("is_a_new_item" in joined) == told
    if told:
        fixed = plan.handle_update_elements([{"id": 1, "continued_from_page_before": False, "begins_list": False}])
        assert fixed["ok"] and not fixed.get("joined")
        await plan.read_back()
        kept = {"2. ": "2. ", "\\251 ": "© "}.get(mark, "")
        assert plan.reading(1) == f"{LIST_CONTINUED}\n\n- {kept}Sign in"


async def test_the_rest_of_a_paragraph_is_not_an_item_of_its_own_and_the_fixer_is_told(tmp_path: Path) -> None:
    """Said to go on in a list and to be the rest of the text before it, an item is only the second."""
    path = _pdf(tmp_path / "rules.pdf", [[("The rules are:", 12, 600)], [("Bring a card", 12, 600), ("Sign in", 12, 560)]])
    items = [_element("list_item", text, y, page=1) for text, y in (("Bring a card", 600), ("Sign in", 560))]
    plan = await _compiled(path, _structure([_element("paragraph", "The rules are:", 600), *items], pages=2))

    told = plan.handle_update_elements([{"id": 1, "begins_list": False, "continued_from_page_before": True}])
    again = plan.handle_update_elements([{"id": 1, "type": "list_item"}])
    for result in (told, again):
        assert not result["ok"] and "element 1 is heard as the rest of element 0" in result["errors"][0]
    await plan.read_back()
    assert plan.reading(0) == f"The rules are: {CONTINUES}"

    apart = plan.handle_update_elements([{"id": 1, "type": "list_item", "continued_from_page_before": False}])
    assert apart["ok"]
    await plan.read_back()
    assert plan.reading(0) == "The rules are:" and plan.reading(1) == "- Bring a card\n\n- Sign in"


async def test_a_page_that_begins_inside_a_list_is_made_with_the_page_before(tmp_path: Path) -> None:
    pages = [["Boats", "Sail"], ["Motor", "Docks"]]
    path = _pdf(
        tmp_path / "lists.pdf",
        [[(text, 12, 600 - 40 * place) for place, text in enumerate(texts)] for texts in pages],
    )
    structure = _structure(
        [
            _element("list_item", text, 600 - 40 * place, page=page)
            for page, texts in enumerate(pages)
            for place, text in enumerate(texts)
        ],
        pages=2,
    )
    plan = await _compiled(path, structure)
    edits = [{"id": e["_id"], "level": 2} for e in plan.elements if e["text"] in {"Sail", "Motor"}]
    assert plan.handle_update_elements(edits)["ok"]
    await plan.read_back()
    assert plan.reading(1) == f"{LIST_CONTINUED}\n\n  - Motor\n\n- Docks"

    [boats] = [e["_id"] for e in plan.elements if e["text"] == "Boats"]
    assert plan.handle_update_elements([{"id": boats, "type": "paragraph"}])["ok"]
    await plan.read_back()
    in_part = [plan.reading(0), plan.reading(1)]
    await plan.handle_compile_and_verify()
    assert in_part == [plan.reading(0), plan.reading(1)]


async def test_a_list_that_begins_a_page_is_still_parted_from_the_last_when_the_page_changes(tmp_path: Path) -> None:
    path = _pdf(
        tmp_path / "lists.pdf", [[("Boats", 12, 600), ("Sail", 12, 560)], [("Motor", 12, 600), ("Docks", 12, 560)]]
    )
    logo = {"type": "figure", "text": "", "page": 1, "bbox": {"l": 70.0, "b": 700.0, "r": 120.0, "t": 740.0}, "figure_index": 0}
    items = [_element("list_item", text, y, page=page) for text, y, page in (("Boats", 600, 0), ("Sail", 560, 0), ("Motor", 600, 1), ("Docks", 560, 1))]
    plan = await _compiled(path, _structure([*items[:2], logo, *items[2:]], pages=2))
    [motor, docks] = [e["_id"] for e in plan.elements if e["text"] in {"Motor", "Docks"}]
    assert plan.handle_update_elements([{"id": motor, "begins_list": True}])["ok"]
    await plan.read_back()
    assert plan.reading(1).startswith(f"{NEW_LIST}\n\n- Motor"), plan.reading(1)

    assert plan.handle_update_elements([{"id": docks, "type": "paragraph"}])["ok"]
    await plan.read_back()
    in_part = [plan.reading(0), plan.reading(1)]
    assert in_part[1].startswith(f"{NEW_LIST}\n\n- Motor")
    await plan.handle_compile_and_verify()
    assert in_part == [plan.reading(0), plan.reading(1)]


async def test_one_model_can_read_every_page_twice(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "one.pdf", [[(BODY, 12, 600), (NOTICE, 12, 400)]])
    structure = _structure([_element("paragraph", BODY, 600), _element("paragraph", NOTICE, 400)])
    problem = {"page": 1, "kind": "heading", "quote": NOTICE, "problem": "Not a heading"}
    readings: list[str] = []

    def review(text: str) -> dict[str, Any]:
        if _is_arbiter(text):
            return _say(json.dumps({"real": f"# {NOTICE}" not in text, "why": "seen"}))
        if _is_document_review(text):
            return _found()
        readings.append(text)
        # It only notices the second time.
        return _found(problem) if len(readings) == 2 else _found()

    reviewer = Model("a", review)
    fixer = Model(
        "fixer",
        lambda text: _call(("update_elements", {"edits": [{"id": 1, "type": "heading"}]}))
        if "Not a heading" in text and f"# {NOTICE}" not in text
        else _call(("finish", {"summary": "Looks right."})),
    )
    result = await _run(path, structure, fixer, [reviewer, reviewer])

    assert result.audit["review"] == "passed"
    assert result.structure_json["elements"][1]["type"] == "heading"
    assert result.audit["read_by_one_reviewer"] == []


async def test_a_judge_model_decides_whether_a_report_is_real(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "judged.pdf", [[(BODY, 12, 600), (NOTICE, 12, 400)]])
    structure = _structure([_element("paragraph", BODY, 600), _element("paragraph", NOTICE, 400)])
    problem = {"page": 1, "kind": "heading", "quote": NOTICE, "problem": "Not a heading"}
    readings: list[str] = []

    def review(text: str) -> dict[str, Any]:
        if _is_arbiter(text) or _is_document_review(text):
            return _found()
        readings.append(text)
        # Only the second reading reports it, so it needs a second opinion.
        return _found(problem) if len(readings) == 2 else _found()

    reviewer = Model("a", review)
    judge = Model("j", lambda text: _say('{"real": false, "why": "It is ordinary text."}'))
    result = await _run(path, structure, Model("fixer", _script()), [reviewer, reviewer], judge)

    assert result.audit["review"] == "passed"
    assert [p["quote"] for p in result.audit["settled"]] == [NOTICE]
    assert judge.sent and not any(_is_arbiter(text) for text in reviewer.sent)


async def test_a_report_that_was_right_is_judged_again_once_it_is_worked_on(tmp_path: Path) -> None:
    """One reader, told what the other reported before, can repeat it after it
    is put right."""
    path = _pdf(tmp_path / "again.pdf", [[(BODY, 12, 600), (NOTICE, 12, 400)]])
    structure = _structure([_element("paragraph", BODY, 600), _element("paragraph", NOTICE, 400)])
    problem = {"page": 1, "kind": "heading", "quote": NOTICE, "problem": "Not a heading"}

    def reader(says: Callable[[str], bool]) -> Model:
        return Model("a", lambda text: _found(problem) if says(text) and not _is_document_review(text) else _found())

    repeats = reader(lambda text: "Reported before" in text and "Already decided" not in text)
    judge = Model(
        "j", lambda text: _say(json.dumps({"real": f"# {NOTICE}" not in text, "why": "as it is now"}))
    )

    def fix(text: str) -> dict[str, Any]:
        if "Not a heading" in text:
            return _call(("update_elements", {"edits": [{"id": 1, "type": "heading", "level": 1}]}))
        return _call(("finish", {"summary": "Looks right."}))

    result = await _run(path, structure, Model("fixer", fix), [repeats, reader(lambda text: True)], judge)
    assert result.audit["review"] == "passed", result.audit["unresolved"]


async def test_a_title_that_is_put_right_is_not_taken_for_the_heading_with_its_old_words(tmp_path: Path) -> None:
    """A reader said again that the title was only the organization's name. The
    judge took the heading with that name for it."""
    path = _pdf(tmp_path / "title.pdf", [[(TITLE, 24, 700), (BODY, 12, 600)]])
    structure = _structure([_element("heading", TITLE, 700, size=24, level=1), _element("paragraph", BODY, 600)])
    structure["title"], better = TITLE, "Boats counted in 2025"
    ask = {"page": 1, "kind": "title", "quote": TITLE, "problem": "It names no document", "fix": f"Set it to {better}"}
    again = ask | {"problem": "It still names no document"}

    def read(text: str) -> dict[str, Any]:
        if not _is_document_review(text):
            return _found()
        return _found(again if "Reported before" in text else ask)

    def judge(text: str) -> dict[str, Any]:
        told = text.rpartition("The reported problem")[2]
        return _say(json.dumps({"real": f'is now "{better}"' not in told, "why": "The heading names no document"}))

    def fix(text: str) -> dict[str, Any]:
        if "names no document" in text:
            return _call(("set_title", {"title": better}))
        return _call(("finish", {"summary": "Looks right."}))

    result = await _run(
        path, structure, Model("fixer", fix), [Model("a", read), Model("b", read)], Model("j", judge)
    )
    assert result.audit["review"] == "passed", result.audit["unresolved"]
    assert result.structure_json["title"] == better


async def test_a_spelling_report_is_judged_by_the_files_own_letters(tmp_path: Path) -> None:
    typed = "Repaso final and Presentationes in May"
    path = _pdf(tmp_path / "words.pdf", [[(typed, 12, 600), (BODY, 12, 400)]])
    structure = _structure([_element("paragraph", typed, 600), _element("paragraph", BODY, 400)])
    report = {
        "page": 1,
        "kind": "wrong_words",
        "quote": "Presentaciones",
        "problem": "Spoken as Presentationes",
        "fix": "Speak Presentaciones",
    }

    def first(text: str) -> dict[str, Any]:
        if not _is_arbiter(text):
            return _found()
        told = text.rpartition("The reported problem")[2]
        return _say(json.dumps({"real": typed not in told, "why": "It is what the file has."}))

    later = Model("b", lambda text: _found() if _is_document_review(text) else _found(report))
    result = await _run(path, structure, Model("fixer", _script()), [Model("a", first), later])

    assert result.audit["review"] == "passed"
    assert [p["quote"] for p in result.audit["settled"]] == ["Presentaciones"]


async def test_a_report_is_not_weighed_against_one_that_asked_for_the_same(tmp_path: Path) -> None:
    """The judge was told of an earlier report with the same fix as one that
    this might undo, and it was then put down as decided over itself."""
    path = _pdf(tmp_path / "same.pdf", [[(TITLE, 24, 700), (NOTICE, 12, 600), (BODY, 12, 500)]])
    structure = _structure(
        [
            _element("heading", TITLE, 700, size=24, level=1),
            _element("paragraph", NOTICE, 600),
            _element("paragraph", BODY, 500),
        ]
    )
    plan = await _compiled(path, structure)
    judge = Model("j", lambda text: _say('{"real": true, "undoes": true, "why": "it is"}'))
    reviewers = Reviewers(plan, [cast(Any, judge)], "low")
    first = Problem(0, "heading", NOTICE, "It heads a section but isn't a heading", "Make it a heading")
    reviewers.worked_on.append(first)
    assert (await reviewers.second_opinion(replace(first, problem="It is still not a heading")))[0]
    assert "Earlier changes" not in judge.sent[-1] and not reviewers.decisions
    assert (await reviewers.second_opinion(replace(first, fix="Leave it as text")))[0]
    assert "Earlier changes" in judge.sent[-1] and len(reviewers.decisions) == 1


async def test_the_second_reading_of_a_page_is_about_how_it_is_set_out(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "page.pdf", [[(BODY, 12, 600)]])
    first, second = _happy("a"), _happy("b")
    await _run(path, _structure([_element("paragraph", BODY, 600)]), Model("fixer", lambda _: _say("Done.")), [first, second])
    [once], [again] = ([text for text in reader.sent if "Page 1, as a" in text] for reader in (first, second))
    assert SECOND_READING not in once
    # After all that the first one was sent, which costs less to read again.
    assert again == f"{once}\n{SECOND_READING}"


async def test_two_readers_who_want_different_things_are_settled(tmp_path: Path) -> None:
    """One wants a heading and the other does not. One decision ends it."""
    path = _pdf(tmp_path / "goals.pdf", [[(TITLE, 24, 700), (NOTICE, 12, 600)], [(BODY, 12, 600)]])
    structure = _structure(
        [
            _element("heading", TITLE, 700, size=24, level=1),
            _element("paragraph", NOTICE, 600),
            _element("paragraph", BODY, 600, page=1),
        ],
        pages=2,
    )

    def first(text: str) -> dict[str, Any]:
        if _is_arbiter(text):
            claim = text.rsplit("The reported problem", 1)[1]
            if "changed since" in claim:
                return _say(json.dumps({"real": f"# {NOTICE}" in text, "why": "as it is now"}))
            assert "Page 1, as a screen reader" in text and "Make it a heading" in claim
            return _say('{"real": true, "undoes": true, "why": "it names no section"}')
        if "Already decided" in text or "Page 1, as a" not in text or f"# {NOTICE}" in text:
            return _found()
        return _found(
            {"page": 1, "kind": "list", "quote": NOTICE, "problem": "Cannot be jumped to", "fix": "Make it a heading"}
        )

    def later(text: str) -> dict[str, Any]:
        if not _is_document_review(text) or f"# {NOTICE}" not in text:
            return _found()
        return _found(
            {"page": 1, "kind": "heading", "quote": NOTICE, "problem": "Not a section", "fix": "Make it a paragraph"}
        )

    def fix(text: str) -> dict[str, Any]:
        if "Problems to fix or dispute" not in text:
            return _call(("finish", {"summary": "Looks right."}))
        kind = {"type": "heading", "level": 2} if "Cannot be jumped to" in text else {"type": "paragraph"}
        return _call(("update_elements", {"edits": [{"id": 1, **kind}]}))

    result = await _run(path, structure, Model("fixer", fix), [Model("a", first), Model("b", later)])

    assert result.audit["review"] == "passed"
    assert result.structure_json["elements"][1]["type"] == "paragraph"


async def test_a_level_put_right_on_a_page_does_not_leave_it_stuck(tmp_path: Path) -> None:
    """A page's reader is not asked about levels, but may report one. The page
    is read again once it is fixed, and what is found next is fixed too."""
    path = _pdf(tmp_path / "level.pdf", [[(TITLE, 24, 700), (NOTICE, 12, 650), (BODY, 12, 600)]])
    structure = _structure(
        [
            _element("heading", TITLE, 700, size=24, level=1),
            _element("heading", NOTICE, 650, level=1),
            _element("paragraph", BODY, 600),
        ]
    )

    def read(text: str) -> dict[str, Any]:
        if _is_arbiter(text):
            return _say('{"real": true, "undoes": false, "why": "it is"}')
        if _is_document_review(text):
            return _found()
        if f"\n# {NOTICE}" in text:
            return _found({"page": 1, "kind": "heading", "quote": NOTICE, "problem": "Too high", "fix": "Level 2"})
        if f"# {BODY}" not in text:
            return _found({"page": 1, "kind": "heading", "quote": BODY, "problem": "Not a heading", "fix": "Make it one"})
        return _found()

    def fix(text: str) -> dict[str, Any]:
        if "Too high" in text:
            return _call(("update_elements", {"edits": [{"id": 1, "level": 2}]}))
        if "Not a heading" in text:
            return _call(("update_elements", {"edits": [{"id": 2, "type": "heading", "level": 2}]}))
        return _call(("finish", {"summary": "Looks right."}))

    result = await _run(path, structure, Model("fixer", fix), [Model("a", read), _happy("b")])
    assert result.audit["review"] == "passed", result.audit["unresolved"]


async def test_two_readers_who_want_opposite_things_of_one_kind_are_settled(tmp_path: Path) -> None:
    """The one who comes second is judged knowing what the first asked for and got."""
    path = _pdf(tmp_path / "goals.pdf", [[(TITLE, 24, 700), (NOTICE, 12, 600)], [(BODY, 12, 600)]])
    structure = _structure(
        [
            _element("heading", TITLE, 700, size=24, level=1),
            _element("paragraph", NOTICE, 600),
            _element("paragraph", BODY, 600, page=1),
        ],
        pages=2,
    )

    def first(text: str) -> dict[str, Any]:
        if _is_arbiter(text):
            claim = text.rsplit("The reported problem", 1)[1]
            if "changed since" in claim:
                return _say(json.dumps({"real": f"# {NOTICE}" in text, "why": "as it is now"}))
            assert "Make it a paragraph" in claim and "Make it a heading" in claim
            return _say('{"real": true, "undoes": true, "why": "it names no section"}')
        if "Already decided" in text or "Page 1, as a" not in text or f"# {NOTICE}" in text:
            return _found()
        return _found(
            {"page": 1, "kind": "heading", "quote": NOTICE, "problem": "Cannot be jumped to", "fix": "Make it a heading"}
        )

    def later(text: str) -> dict[str, Any]:
        if _is_arbiter(text):
            return _say(json.dumps({"real": f"# {NOTICE}" in text, "why": "as it is now"}))
        if _is_document_review(text) or "Page 1, as a" not in text or f"# {NOTICE}" not in text:
            return _found()
        return _found(
            {"page": 1, "kind": "heading", "quote": NOTICE, "problem": "Not a section", "fix": "Make it a paragraph"}
        )

    def fix(text: str) -> dict[str, Any]:
        if "Problems to fix or dispute" not in text:
            return _call(("finish", {"summary": "Looks right."}))
        kind = {"type": "heading", "level": 2} if "Cannot be jumped to" in text else {"type": "paragraph"}
        return _call(("update_elements", {"edits": [{"id": 1, **kind}]}))

    result = await _run(path, structure, Model("fixer", fix), [Model("a", first), Model("b", later)])

    assert result.audit["review"] == "passed"
    assert result.structure_json["elements"][1]["type"] == "paragraph"


async def test_a_new_heading_level_is_not_a_reason_to_read_the_page_again(tmp_path: Path) -> None:
    other = "Boats are counted each spring."
    path = _pdf(
        tmp_path / "levels.pdf",
        [[(TITLE, 24, 700), (BODY, 12, 600), (NOTICE, 12, 400)], [(other, 12, 600)]],
    )
    headings = [(TITLE, 700, 1), (BODY, 600, 2), (NOTICE, 400, 2)]
    structure = _structure(
        [
            *(_element("heading", text, y, level=level) for text, y, level in headings),
            _element("paragraph", other, 600, page=1),
        ],
        pages=2,
    )
    fixer = Model(
        "fixer",
        _script(
            *[_call(("finish", {"summary": "Looks right."}))] * 2,
            _call(
                ("update_elements", {"edits": [{"id": 2, "level": 3}]}),
                ("finish", {"summary": "The notice belongs to the section above it."}),
            ),
        ),
    )
    reviewer = _happy("a")
    result = await _run(path, structure, fixer, [reviewer])

    assert [e.get("level") for e in result.structure_json["elements"]] == [1, 2, 3, None]
    assert sum(not _is_document_review(text) for text in reviewer.sent) == 2


async def test_a_page_fixer_cannot_use_the_documents_tools(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "pages.pdf", [[(BODY, 12, 600)], [(NOTICE, 12, 600)]])
    structure = _structure(
        [_element("paragraph", BODY, 600), _element("paragraph", NOTICE, 600, page=1)], pages=2
    )
    everywhere = {"filter": {"type": "paragraph"}, "set": {"type": "artifact"}}
    fixer = Model("fixer", _script(_call(("bulk_update_elements", everywhere))))
    result = await _run(path, structure, fixer, [_happy("a")])

    assert any("There is no tool called bulk_update_elements" in sent for sent in fixer.sent)
    assert [e["type"] for e in result.structure_json["elements"]] == ["paragraph", "paragraph"]


async def test_pages_are_compared_once_each_of_them_is_done(tmp_path: Path) -> None:
    """Every page is fixed alone, so pages of one list can come out differently."""
    names = [("Ada Alba", 12, 600), ("Ben Bose", 12, 580)]
    path = _pdf(tmp_path / "names.pdf", [names, names])
    apart = [_element("paragraph", text, y, page=1) for text, _, y in names]
    together = _element("paragraph", "Ada Alba Ben Bose", 600)
    together["bbox"]["b"] = 576.0
    uneven = {"page": 1, "kind": "other", "quote": "Ada Alba", "problem": "One paragraph here, two on page 2"}

    def review(text: str) -> dict[str, Any]:
        if _is_arbiter(text):
            return _say(json.dumps({"real": "Ada Alba Ben" in text, "why": "seen"}))
        return _found(uneven) if "page 1: 1 paragraph" in text else _found()

    def fix(text: str) -> dict[str, Any]:
        if "One paragraph here" not in text:
            return _call(("finish", {"summary": "Looks right."}))
        parts = [{"starts_with": name, "type": "paragraph"} for name in ("Ada", "Ben")]
        return _call(("split_element", {"id": 0, "parts": parts}), ("finish", {"summary": "One each."}))

    reader = Model("a", review)
    result = await _run(path, _structure([together, *apart], 2), Model("fixer", fix), [reader])
    assert result.audit["review"] == "passed"
    assert [e["text"] for e in result.structure_json["elements"]] == ["Ada Alba", "Ben Bose"] * 2
    told = [PUT_TOGETHER in text for text in reader.sent if _is_document_review(text) and not _is_arbiter(text)]
    assert not told[0] and told[-1]


@pytest.mark.parametrize("kind", ["other", "list"])
@pytest.mark.parametrize("goes_by_most", [False, True])
async def test_a_page_put_right_is_not_made_like_the_rest_again(
    tmp_path: Path, goes_by_most: bool, kind: str
) -> None:
    """In a December 2026 trial one page's reader had two columns taken apart.
    The document's reader then had that page made like the others, which were
    all still wrong, and the two went on undoing each other."""
    names = [("Ada Alba", 12, 600), ("Ben Bose", 12, 580)]
    path = _pdf(tmp_path / "names.pdf", [names] * 3)
    together = [_element("paragraph", "Ada Alba Ben Bose", 600, page=page) for page in range(3)]
    for element in together:
        element["bbox"]["b"] = 576.0
    asked = "Two names are heard as one"

    def review(text: str) -> dict[str, Any]:
        if _is_arbiter(text):
            claim = text.rpartition("The reported problem")[2]
            if "Join them" in claim:
                return _say(json.dumps({"real": asked not in claim, "why": "They are two names."}))
            return _say(json.dumps({"real": "Ada Alba Ben" in text, "why": "seen"}))
        if not _is_document_review(text):
            joined = "Page 2, as a screen reader speaks it:\nAda Alba Ben" in text
            return _found(
                *[{"page": 2, "kind": "list", "quote": "Ada Alba Ben Bose", "problem": asked, "fix": "Part them"}] * joined
            )
        if "page 2: 2 paragraphs" not in text or "page 1: 2 paragraphs" in text:
            return _found()
        if goes_by_most:
            join = {"page": 2, "kind": kind, "quote": "2 paragraphs", "problem": "Unlike the rest", "fix": "Join them"}
            return _found(*[join] * ("Join them" not in text))
        told = f"page 2: {asked}" in text
        return _found(
            *(
                {"page": page, "kind": kind, "quote": f"page {page}", "problem": asked, "fix": "Part them"}
                for page in (1, 3)
                if told
            )
        )

    def fix(text: str) -> dict[str, Any]:
        def part(eid: int) -> tuple[str, dict[str, Any]]:
            parts = [{"starts_with": name, "type": "paragraph"} for name in ("Ada", "Ben")]
            return "split_element", {"id": eid, "parts": parts}

        assert "Unlike the rest" not in text
        if asked not in text:
            return _call(("finish", {"summary": "Looks right."}))
        # How a page is put together is for whoever looks after that page.
        pages = [page - 1 for page in (1, 2, 3) if f"Your job is page {page}" in text]
        if not pages:
            assert kind == "other"
            pages = [0, 2]
        return _call(*(part(page) for page in pages), ("finish", {"summary": "One each."}))

    result = await _run(path, _structure(together, 3), Model("fixer", fix), [Model("a", review)])
    assert result.audit["review"] == "passed", result.audit["unresolved"]
    spoken = [e["text"] for e in result.structure_json["elements"] if e["page"] == 1]
    assert spoken == ["Ada Alba", "Ben Bose"]
    assert len(result.structure_json["elements"]) == (4 if goes_by_most else 6)


async def test_what_was_decided_about_a_repeated_line_does_not_drop_reports_that_quote_it(tmp_path: Path) -> None:
    """In a December 2026 trial it was decided that a line printed on every page
    is no problem. The document's reader then said of 15 pages that two columns
    were heard mixed, and quoted that line each time: all 15 were taken for
    what had been decided, and nobody was told."""
    names = [("Ada Alba", 12, 600), ("Ben Bose", 12, 580), (NOTICE, 12, 40)]
    path = _pdf(tmp_path / "names.pdf", [names] * 3)
    elements = []
    for page in range(3):
        together = _element("paragraph", "Ada Alba Ben Bose", 600, page=page)
        together["bbox"]["b"] = 576.0
        apart = [_element("paragraph", "Ada Alba", 600, page=page), _element("paragraph", "Ben Bose", 580, page=page)]
        elements += [*([together] if page else apart), _element("paragraph", NOTICE, 40, page=page)]
    uneven, mixed = "Not spoken alike on every page", "Two names are heard as one"
    judged: list[str] = []

    def review(text: str) -> dict[str, Any]:
        if _is_arbiter(text):
            claim = text.rpartition("The reported problem")[2]
            judged.append(claim)
            return _say(json.dumps({"real": mixed in claim and "\nAda Alba Ben" in text, "why": "seen"}))
        if not _is_document_review(text):
            return _found()
        if "page 1: " not in text:
            return _found({"page": 1, "kind": "other", "quote": NOTICE, "problem": uneven})
        wrong = [page for page in (2, 3) if f"page {page}: 2 paragraphs" in text]
        return _found(*({"page": page, "kind": "other", "quote": NOTICE, "problem": mixed} for page in wrong))

    def fix(text: str) -> dict[str, Any]:
        def part(eid: int) -> tuple[str, dict[str, Any]]:
            parts = [{"starts_with": name, "type": "paragraph"} for name in ("Ada", "Ben")]
            return "split_element", {"id": eid, "parts": parts}

        if mixed in text:
            named = [eid for page, eid in ((2, 3), (3, 5)) if f'"page": {page}, "kind"' in text]
            return _call(*map(part, named), ("finish", {"summary": "One each."}))
        if uneven in text:
            return _call(("dispute_problem", {"problem_id": "P1", "reason": "It is."}), ("finish", {"summary": "Nothing to do."}))
        return _call(("finish", {"summary": "Looks right."}))

    result = await _run(path, _structure(elements, 3), Model("fixer", fix), [Model("a", review)])
    assert result.audit["review"] == "passed", result.audit["unresolved"]
    spoken = [e["text"] for e in result.structure_json["elements"] if e["text"] != NOTICE]
    assert spoken == ["Ada Alba", "Ben Bose"] * 3
    # Its words were decided on before, so a judge first saw that this is another matter.
    assert sum(mixed in claim for claim in judged) == 2 and sum(uneven in claim for claim in judged) == 1


async def test_a_change_to_every_page_can_be_taken_back(tmp_path: Path) -> None:
    """In a December 2026 trial the document's fixer meant to silence a footer,
    silenced 42 pages, saw it at once and had no way to put them back."""
    bodies = ["Herons nest by the river.", "Owls hunt after dark.", "Swifts leave in August."]
    path = _pdf(tmp_path / "pages.pdf", [[(body, 12, 600), (NOTICE, 12, 40)] for body in bodies])
    structure = _structure(
        [
            element
            for page, body in enumerate(bodies)
            for element in (_element("paragraph", body, 600, page=page), _element("paragraph", NOTICE, 40, page=page))
        ],
        pages=3,
    )

    def silence(**which: str | int) -> dict[str, Any]:
        return _call(("bulk_update_elements", {"filter": which, "set": {"type": "artifact"}}))

    undo, finish = ("undo", {}), ("finish", {"summary": "Done."})
    plan = await _compiled(path, structure)
    fixer = Model(
        "fixer",
        _script(
            silence(min_page=1, max_page=3), silence(type="paragraph"), _call(finish), _call(undo, finish), _call(undo),
            _call(undo), _call(("set_title", {"title": "Minutes"}), ("get_document_map", {})), _call(undo), _call(finish),
        ),
    )
    was = plan.plan_digest()
    fixers = Fixers(plan, fixer, Reviewers(plan, [], "low"), "", "low")  # type: ignore[arg-type]
    run = await fixers.fix((None,))

    said = [now.removeprefix(before) for before, now in zip(fixer.sent, fixer.sent[1:], strict=False)]
    assert "takes in everything" in said[0]
    assert "What is different on page 3" in said[1]
    assert "not finished" in said[2] and all(f"On page {page}: Still never spoken" in said[2] for page in (1, 2, 3))
    assert "by itself" in said[3]
    assert '"as_it_was":[1,2,3]' in said[4].replace(" ", "") and bodies[2] in said[4]
    assert "nothing that is left" in said[5]
    assert run.ended == "finished" and plan.plan_digest() == was
    assert all(body in plan.reading(page) and NOTICE in plan.reading(page) for page, body in enumerate(bodies))


async def test_taking_back_a_change_leaves_what_others_did_since(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "pages.pdf", [[(BODY, 12, 600), (NOTICE, 12, 40)] for _ in range(2)])
    elements = [_element("paragraph", text, y, page=page) for page in range(2) for text, y in ((BODY, 600), (NOTICE, 40))]
    plan = await _compiled(path, _structure(elements, pages=2))
    before = {page: plan.page_snapshot(page) for page in range(2)}, plan.document_snapshot()
    plan.handle_bulk_update({"type": "paragraph"}, {"type": "artifact"})
    change = plan.change_since(*before)
    plan.handle_update_elements([{"id": 1, "type": "heading", "level": 2}])

    assert plan.take_back(change) == [0]
    assert [e["type"] for e in plan.elements] == ["paragraph", "heading", "paragraph", "paragraph"]


@pytest.mark.parametrize("since", [0, 1])
async def test_a_merge_is_taken_back_whole_or_not_at_all(tmp_path: Path, since: int) -> None:
    """Someone else has changed the page since: another element, or the merged one."""
    lines = [(TITLE, 700), (BODY, 600), ("Owls hunt after dark.", 500), (NOTICE, 40)]
    path = _pdf(tmp_path / "merged.pdf", [[(text, 12, y) for text, y in lines]])
    plan = await _compiled(path, _structure([_element("paragraph", text, y) for text, y in lines]))
    before = {0: plan.page_snapshot(0)}, plan.document_snapshot()
    assert plan.handle_merge_elements([1, 2])["ok"]
    change = plan.change_since(*before)
    plan.handle_update_elements([{"id": since, "type": "heading", "level": 1}])

    assert plan.take_back(change) == [0]
    apart = [(0, "heading"), (1, "paragraph"), (2, "paragraph"), (3, "paragraph")]
    merged = [(0, "paragraph"), (1, "heading"), (3, "paragraph")]
    assert [(e["_id"], e["type"]) for e in plan.elements] == (merged if since else apart)
    await plan.read_back()
    assert not plan.found_by_checks() and all(plan.reading(0).count(text) == 1 for text, _ in lines)


async def test_undo_takes_back_a_reason_to_stay_silent_and_not_what_came_before(tmp_path: Path) -> None:
    """The reason alone changes nothing in the file."""
    path, structure = _report(tmp_path)
    structure["elements"][2]["type"] = "artifact"
    plan = await _compiled(path, structure)
    [line] = plan.undecided_lines(0)
    look, finish = ("read_page", {"page": 1}), ("finish", {"summary": "Done."})
    fixer = Model(
        "fixer",
        _script(
            _call(("update_elements", {"edits": [{"id": 1, "type": "note"}]}), look),
            _call(("keep_silent", {"line_ids": [line], "reason": "It repeats what was said."}), look),
            _call(("undo", {})),
            _call(finish),
            _call(("keep_silent", {"line_ids": [line], "reason": "It repeats what was said."}), finish),
        ),
    )
    await Fixers(plan, fixer, Reviewers(plan, [], "low"), "", "low").fix((0,))  # type: ignore[arg-type]
    unfinished = next(said for said in fixer.sent if "This is not finished yet" in said)
    assert "never spoken" in unfinished
    assert plan.elements[1]["type"] == "note"


async def test_undoing_a_join_puts_the_next_page_back_too(tmp_path: Path) -> None:
    """A page's fixer takes back changes to its own page, and the join was to another."""
    path = _pdf(tmp_path / "cut.pdf", [[(BODY, 12, 600)], [(TITLE, 24, 700)]])
    title = _element("heading", TITLE, 700, page=1, size=24, level=1)
    plan = await _compiled(path, _structure([_element("list_item", BODY, 600), title], pages=2))
    was = plan.page_snapshot(0), plan.page_snapshot(1)
    join = ("update_elements", {"edits": [{"id": 0, "continues_on_next_page": True}]})
    fixer = Model("fixer", _script(_call(join, ("read_page", {"page": 1})), _call(("undo", {})), _call(("finish", {"summary": "Done."}))))
    await Fixers(plan, fixer, Reviewers(plan, [], "low"), "", "low").fix((0,))  # type: ignore[arg-type]
    assert (plan.page_snapshot(0), plan.page_snapshot(1)) == was


async def test_the_documents_fixer_is_shown_what_it_changed_and_no_more(tmp_path: Path) -> None:
    """One change can be to every page, and a long document has many."""
    path = _pdf(tmp_path / "pages.pdf", [[(BODY, 12, 600), (NOTICE, 12, 40)] for _ in range(3)])
    structure = _structure(
        [
            element
            for page in range(3)
            for element in (_element("paragraph", BODY, 600, page=page), _element("paragraph", NOTICE, 40, page=page))
        ],
        pages=3,
    )

    def silence(why: str) -> dict[str, Any]:
        return _call(("bulk_update_elements", {"filter": {"text_exact": NOTICE}, "set": {"silent_because": why}}))

    plan = await _compiled(path, structure)
    fixer = Model("fixer", _script(silence("A footer."), silence("It repeats."), _call(("finish", {"summary": "Done."}))))
    problems = [Problem(id=f"P{n}", page=None, kind="order", quote=NOTICE, problem="Repeated.", fix="") for n in (1, 2)]
    await Fixers(plan, fixer, Reviewers(plan, [], "low"), "", "low").fix((None,), problems)  # type: ignore[arg-type]

    opening, silenced, another_reason = fixer.sent
    told = silenced.removeprefix(opening)
    assert "What is different on page 3" in told and "no_longer_spoken" in told and NOTICE in told
    assert BODY not in told
    told = another_reason.removeprefix(silenced)
    assert "What is different" not in told and "The document, as it is now" not in told


async def test_a_conversation_the_model_will_not_take_starts_again(tmp_path: Path) -> None:
    """One that has grown past what the model can hold, say."""
    plan = await _compiled(*_report(tmp_path))
    refused = httpx.HTTPStatusError("too long", request=httpx.Request("POST", "http://x"), response=httpx.Response(400))
    kinds = iter(["heading", "note", "note"])

    def fix(text: str) -> dict[str, Any]:
        if '"ok"' in text:
            raise refused
        look = ("read_page", {"page": 1})
        return _call(("update_elements", {"edits": [{"id": 1, "type": next(kinds)}]}), look)

    fixer = Model("fixer", fix)
    run = await Fixers(plan, fixer, Reviewers(plan, [], "low"), "", "low").fix((0,))  # type: ignore[arg-type]
    # It goes on from how things stand, for as long as something comes of it.
    assert plan.elements[1]["type"] == "note" and next(kinds, None) is None
    assert "You have already been working on this" in fixer.sent[2] and '"ok"' not in fixer.sent[2]
    assert run.ended == "failed"


async def test_a_conversation_that_costs_more_to_reread_begins_again_with_its_own_note(tmp_path: Path) -> None:
    """One going in circles on a page thinks more each time, and pays for all of
    it again at every turn."""
    path, structure = _report(tmp_path)
    structure["elements"][2] = _element("paragraph", NOTICE, 400)
    plan = await _compiled(path, structure)
    kinds = iter(["heading", "note", "paragraph", "note"])
    learned = "Element 1 has to be a note, and making it a heading did not help."

    def fix(text: str) -> dict[str, Any]:
        if "without this conversation" in text:
            return _say(learned)
        if learned in text:
            return _call(("finish", {"summary": "It is a note."}))
        edit = ("update_elements", {"edits": [{"id": 1, "type": next(kinds)}]})
        # Each turn thinks as much as the opening has to read, and reads it at the next.
        read = 1000 * (1 + text.count("After your changes"))
        return _call(edit, ("read_page", {"page": 1})) | {"usage": {"prompt_tokens": read, "completion_tokens": 1000}}

    fixer = Model("fixer", fix)
    run = await Fixers(plan, fixer, Reviewers(plan, [], "low"), "", "low").fix((0,))  # type: ignore[arg-type]
    assert (run.ended, run.summary, run.turns) == ("finished", "It is a note.", 5)
    *_, asked, begun_again = fixer.sent
    assert "without this conversation" in asked and asked.count("After your changes") == 4
    # It sees the page as it is, and has what it learned but not all it said.
    assert "After your changes" not in begun_again and '"type": "note"' in begun_again


async def test_a_review_nobody_gave_holds_the_document(tmp_path: Path) -> None:
    path, structure = _report(tmp_path)
    silence = _call(("keep_silent", {"line_ids": ["1:0"], "reason": "It is a repeated notice."}))
    broken = Model("a", lambda text: _say("I am unable to help with that."))
    result = await _run(path, structure, Model("fixer", _script(silence)), [broken])
    assert result.audit["review"] == "incomplete"
    assert result.audit["unreviewed_pages"] == [1]

    one_works = await _run(
        path, _report(tmp_path)[1], Model("fixer", _script(silence)), [broken, _happy("b")]
    )
    assert one_works.audit["review"] == "passed"
    assert one_works.audit["read_by_one_reviewer"] == [1]


async def test_when_no_model_answers_anything_the_job_stops(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "pages.pdf", [[(BODY, 12, 600)]] * 3)
    structure = _structure([_element("paragraph", BODY, 600, page=page) for page in range(3)], pages=3)
    asked: list[str] = []

    def down(text: str) -> dict[str, Any]:
        asked.append(text)
        raise httpx.ConnectError("no service")

    with pytest.raises(model_led_remediation.ServiceDown):
        await _run(path, structure, Model("fixer", down), [Model("a", down), Model("b", down)])
    # Each page is tried once by a fixer and by each reader, and not again.
    assert len(asked) <= 3 * 3 + 1


async def test_a_page_whose_reviews_cannot_be_read_is_not_paid_for_again(tmp_path: Path) -> None:
    path, structure = _report(tmp_path)
    structure["elements"][2] = _element("paragraph", NOTICE, 400)
    read: list[str] = []

    def review(text: str) -> dict[str, Any]:
        if _is_document_review(text):
            return _found()
        read.append(text)
        return _say('{"problems": [{"page": 1, "kind": "missing_te')

    path = _pdf(tmp_path / "pages.pdf", [[(BODY, 12, 600)]] * 2)
    structure = _structure([_element("paragraph", BODY, 600, page=page) for page in range(2)], pages=2)
    result = await _run(path, structure, Model("fixer", _script()), [Model("a", review)])

    assert (result.audit["review"], result.audit["unreviewed_pages"]) == ("incomplete", [1, 2])
    assert len(read) == 2 * model_led_review.READ_ATTEMPTS


async def test_a_fixer_that_fails_leaves_its_pages_to_review(tmp_path: Path) -> None:
    path, structure = _report(tmp_path)
    calls = iter([RuntimeError("service down")])

    def fix(text: str) -> dict[str, Any]:
        for error in calls:
            raise error
        return (
            _say("Done.")
            if '"ok": true' in text
            else _call(("add_element", {"line_ids": ["1:0"], "type": "paragraph"}))
        )

    result = await _run(path, structure, Model("fixer", fix), [_happy("a")])
    assert result.audit["fixers"][0]["ended"] == "failed"
    assert result.audit["review"] == "passed"


@pytest.mark.parametrize(
    "failure", [llm_client.StillThinking(), httpx.ReadTimeout("silent"), httpx.RemoteProtocolError("broke off")]
)
async def test_a_model_that_gives_no_whole_answer_is_asked_to_just_answer(
    tmp_path: Path, failure: Exception
) -> None:
    path, structure = _report(tmp_path)
    structure["elements"][2] = _element("paragraph", NOTICE, 400)

    class Slow(Model):
        asked: list[str] = []

        async def chat_completion(self, messages: list[dict[str, Any]], **options: Any) -> dict[str, Any]:
            self.asked.append(options["reasoning_effort"])
            if options["reasoning_effort"] != "none":
                raise failure
            return await super().chat_completion(messages, **options)

    slow = Slow("a", lambda text: _found())
    result = await _run(path, structure, Model("fixer", _script()), [slow])

    assert result.audit["review"] == "passed"
    assert sorted(slow.asked) == ["low", "low", "none", "none"]


async def test_refused_model_access_stops_the_job(tmp_path: Path) -> None:
    path, structure = _report(tmp_path)

    def refuse(text: str) -> dict[str, Any]:
        raise ModelAccessRefused(401, "unauthorized", "bad token")

    with pytest.raises(ModelAccessRefused):
        await _run(path, structure, Model("fixer", refuse), [_happy("a")])


BUDGET_USED_UP = ModelAccessRefused(429, "quota_exceeded", "budget")
OUT_OF_TIME = ModelAccessRefused(429, "job_time_limit", "time")
SIGN_IN_ENDED = ModelAccessRefused(401, "unauthorized", "bad token")
ACCESS_ENDED = ModelAccessRefused(403, "forbidden", "no access")


async def test_a_pdf_that_is_no_longer_this_runners_is_not_finished(tmp_path: Path) -> None:
    path, structure = _report(tmp_path)

    def review(text: str) -> dict[str, Any]:
        if _is_document_review(text):
            raise ModelAccessRefused(409, "lease_lost", "")
        return _found()

    with pytest.raises(ModelAccessRefused):
        await _run(path, structure, Model("fixer", _script()), [Model("a", review)])


@pytest.mark.parametrize("limit", [BUDGET_USED_UP, OUT_OF_TIME, SIGN_IN_ENDED, ACCESS_ENDED])
async def test_pages_that_passed_are_kept_when_models_can_no_longer_be_used(
    tmp_path: Path, limit: ModelAccessRefused
) -> None:
    path = _pdf(tmp_path / "report.pdf", [[(BODY, 12, 600), (NOTICE, 12, 400)], [("The second page", 12, 600)]])
    structure = _structure(
        [
            _element("paragraph", BODY, 600),
            _element("artifact", NOTICE, 400, artifact_type="page_footer"),
            _element("paragraph", "The second page", 600, page=1),
        ],
        pages=2,
    )
    passed = asyncio.Event()

    class RunsOut(Model):
        async def chat_completion(self, messages: list[dict[str, Any]], **options: Any) -> dict[str, Any]:
            if "Your job is page 1." in _shown(messages):
                return await super().chat_completion(messages, **options)
            await passed.wait()
            raise limit

    fixer = RunsOut("fixer", _script(_call(("add_element", {"line_ids": ["1:0"], "type": "paragraph"}))))
    with llm_client.job_model_access() as access:
        access.refuse(limit)
        result = await remediate_with_harness(
            path, structure, path.name, _settings(), llm_client=fixer, review_clients=[_happy("a")],  # type: ignore[arg-type]
            on_progress=lambda told: passed.set() if told["message"].startswith("1 of 2") else None,
        )
        # The file can still be tagged and checked.
        llm_client.raise_if_model_access_refused()

    assert (result.audit["review"], result.audit["unreviewed_pages"]) == ("incomplete", [2])
    assert result.audit["whole_unreviewed"]
    assert result.audit["stopped"] == limit.user_message
    assert OUT_OF_TIME.user_message != BUDGET_USED_UP.user_message
    assert not result.audit["unresolved"]
    assert any(e["type"] == "paragraph" and NOTICE in e["text"] for e in result.structure_json["elements"])


async def test_a_budget_that_runs_out_before_any_page_has_passed_stops_the_job(tmp_path: Path) -> None:
    path, structure = _report(tmp_path)

    def refuse(text: str) -> dict[str, Any]:
        raise BUDGET_USED_UP

    with pytest.raises(ModelAccessRefused):
        await _run(path, structure, Model("fixer", refuse), [_happy("a")])


async def test_what_was_found_is_there_when_the_job_stops(tmp_path: Path) -> None:
    path, structure = _report(tmp_path)

    def refuse(text: str) -> dict[str, Any]:
        raise BUDGET_USED_UP

    found: dict[str, int] = {}
    with pytest.raises(ModelAccessRefused):
        await remediate_with_harness(
            path, structure, path.name, _settings(), found=found,
            llm_client=Model("fixer", _script()),  # type: ignore[arg-type]
            review_clients=[Model("a", lambda text: _found({"page": 1, "kind": "other", "quote": NOTICE, "problem": "Read in the wrong place"})), Model("b", refuse)],  # type: ignore[arg-type]
        )
    assert (found["pages"], found["pages_finished"]) == (1, 0)
    assert found["pages_read"] == 1
    assert found["problems"] >= 1


async def test_when_one_fails_the_others_have_ended() -> None:
    ended: list[str] = []

    async def works_on() -> None:
        try:
            await asyncio.sleep(60)
        finally:
            ended.append("other")

    async def fails() -> None:
        await asyncio.sleep(0)
        raise BUDGET_USED_UP

    with pytest.raises(ModelAccessRefused):
        await model_led_remediation.at_once(works_on(), fails())
    assert ended == ["other"]


async def test_when_a_model_is_too_busy_every_request_to_it_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    client = make_llm_client_with_overrides(Settings(llm_model="busy"), max_retries=1)
    asked: list[float] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(time.monotonic())
        if len(asked) == 1:
            return httpx.Response(429, headers={"retry-after": "0.2"}, request=request)
        return httpx.Response(200, json=_say("Done."), request=request)

    await client.client.aclose()
    client.client = httpx.AsyncClient(transport=httpx.MockTransport(answer), base_url="https://gw.example/v1")
    first = asyncio.create_task(client.chat_completion([{"role": "user", "content": "One"}]))
    while not asked:
        await asyncio.sleep(0)
    await asyncio.sleep(0.02)
    await asyncio.gather(first, *(client.chat_completion([{"role": "user", "content": "More"}]) for _ in range(3)))
    await client.close()

    assert len(asked) == 5
    assert min(asked[1:]) - asked[0] >= 0.19


async def test_requests_settle_at_a_pace_the_model_accepts(monkeypatch: pytest.MonkeyPatch) -> None:
    """The model takes a burst of ten and then one each 20 ms, and says neither."""
    monkeypatch.setattr(llm_client, "_FIRST_GAP_SECONDS", 0.01)
    monkeypatch.setattr(llm_client, "_GAP_HALVES_SECONDS", 0.2)
    client = make_llm_client_with_overrides(
        Settings(llm_model="paced"), max_retries=10, max_concurrency=24
    )
    room, last, refused = 10.0, time.monotonic(), 0

    def answer(request: httpx.Request) -> httpx.Response:
        nonlocal room, last, refused
        now = time.monotonic()
        room, last = min(10.0, room + (now - last) / 0.02), now
        if room < 1:
            refused += 1
            return httpx.Response(429, headers={"retry-after": "0.02"}, request=request)
        room -= 1
        return httpx.Response(200, json=_say("Done."), request=request)

    await client.client.aclose()
    client.client = httpx.AsyncClient(transport=httpx.MockTransport(answer), base_url="https://gw.example/v1")
    answers = await asyncio.gather(
        *(client.chat_completion([{"role": "user", "content": "One"}]) for _ in range(60))
    )
    await client.close()

    assert len(answers) == 60
    assert 0 < refused < 60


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


async def test_text_drawn_again_over_itself_is_tagged_once(tmp_path: Path) -> None:
    """Some programs draw a line twice, a hair apart, to make it look bold."""
    path = tmp_path / "t.pdf"
    _pdf(path, [[]])
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        line = "BT /F1 12 Tf {} 700 Td (City University) Tj ET\n"
        pdf.pages[0].Contents = pdf.make_stream((line.format(72) + line.format(72.3) + line.format(300)).encode())
        pdf.save(path)
    plan = await _compiled(path, _structure([_element("paragraph", "City University City University", 700)]))
    structure, descriptions, _ = plan.export_clean_plan()
    tagged = tmp_path / "tagged.pdf"
    await tag_pdf(
        input_path=path, output_path=tagged, structure_json=structure,
        alt_texts=descriptions, original_filename="t.pdf",
    )
    with PdfGlyphReader(tagged) as glyphs:
        read = glyphs.page(0)
    in_tags = "".join(glyph.text for held in read.marked.values() for glyph in held)
    assert in_tags.split() == ["City", "UniversityCity", "University"]

    if not (await plan.handle_replace_words(0, "University", "College", occurrence=1))["ok"]:
        assert (await plan.handle_replace_words(0, "University", "College", occurrence=1))["ok"]
    await plan.read_back()
    assert plan.reading(0).split() == ["City", "College", "City", "University"]


async def _replace(plan: RemediationPlan, element: int, words: str, spoken: str) -> None:
    """Sent again where it is questioned."""
    if not (await plan.handle_replace_words(element, words, spoken))["ok"]:
        assert (await plan.handle_replace_words(element, words, spoken))["ok"]
    await plan.read_back()


async def test_an_accent_drawn_apart_is_heard_on_its_letter_and_nothing_else_changes(tmp_path: Path) -> None:
    path = tmp_path / "t.pdf"
    _pdf(path, [[]])
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        pdf.pages[0].Contents = pdf.make_stream(
            b"BT /F1 12 Tf 72 700 Td [(The M) -111.5 (\xa8) 444.5 (obius band. Don\xb4t cut it.)] TJ ET"
        )
        pdf.save(path)
    plan = await _compiled(path, _structure([_element("paragraph", "The M¨obius band. Don´t cut it.", 700)]))
    assert plan.reading(0).strip() == "The Möbius band. Don´t cut it."

    await _replace(plan, 0, "band", "strip")
    assert plan.reading(0).strip() == "The Möbius strip. Don´t cut it."


async def test_a_word_drawn_in_several_sizes_is_replaced_whole(tmp_path: Path) -> None:
    """No one of its letters' boxes holds half of it."""
    path = tmp_path / "t.pdf"
    _pdf(path, [[]])
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        pdf.pages[0].Contents = pdf.make_stream(
            b"BT /F1 12 Tf 72 700 Td (It is true that lim) Tj /F1 8 Tf -1 Ts (x) Tj /F1 6 Tf 0 Ts (to) Tj "
            b"/F1 9 Tf -1 Ts (p) Tj /F1 7 Tf 0 Ts (+) Tj /F1 12 Tf ( f exists.) Tj ET"
        )
        pdf.save(path)
    plan = await _compiled(path, _structure([_element("paragraph", "It is true that limxtop+ f exists.", 700)]))
    [word] = [word for word in plan.reading(0).split() if word.startswith("lim")]
    await _replace(plan, 0, f"{word} f", "the limit of f")
    assert plan.reading(0).strip() == "It is true that the limit of f exists."


async def test_what_the_file_has_as_another_word_is_kept_when_words_are_replaced(tmp_path: Path) -> None:
    """The text of the page breaks between a subscript and the full stop after
    it, though they are drawn with no gap."""
    path = tmp_path / "t.pdf"
    _pdf(path, [[]])
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        pdf.pages[0].Contents = pdf.make_stream(
            b"BT /F1 12 Tf 72 700 Td (Use the nominal rate) Tj ET BT /F1 12 Tf 200 700 Td (r) Tj ET "
            b"BT /F1 8 Tf 204 697 Td (p) Tj ET BT /F1 12 Tf 208.5 700 Td (.) Tj ET"
        )
        pdf.save(path)
    plan = await _compiled(path, _structure([_element("paragraph", "Use the nominal rate rp.", 700)]))
    await _replace(plan, 0, "rp", "r sub p")
    assert plan.reading(0).split() == ["Use", "the", "nominal", "rate", "r", "sub", "p", "."]


def test_a_mark_with_no_width_goes_with_the_letter_it_is_drawn_over() -> None:
    """TeX draws a "not equal" sign as a slash with no width and then "="."""
    def at(text: str, left: float, right: float) -> MeasuredGlyph:
        return MeasuredGlyph(text, {"l": left, "b": 700.0, "r": right, "t": 710.0})

    sign = ContentTarget(0, box={"l": 100.6, "b": 701.0, "r": 107.0, "t": 709.0}, passage=(0, "", "\u2260"))
    word = [at("\u0338", 100.0, 100.0), at("=", 100.0, 107.8), at(".", 107.8, 110.0)]
    parts = _parted_by_passages(word, [ContentTarget(0, box={"l": 72.0, "b": 698.0, "r": 200.0, "t": 712.0}), sign], [sign])
    assert ["".join(glyph.text for glyph in part) for part in parts] == ["\u0338=", "."]


async def test_words_in_text_that_runs_up_the_page_can_be_replaced(tmp_path: Path) -> None:
    path = tmp_path / "t.pdf"
    _pdf(path, [[]])
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        pdf.pages[0].Contents = pdf.make_stream(b"BT /F1 12 Tf 0 1 -1 0 300 200 Tm (A quiet surprise) Tj ET")
        pdf.save(path)
    element = {**_element("paragraph", "A quiet surprise", 200), "bbox": {"l": 285.0, "b": 195.0, "r": 305.0, "t": 300.0}}
    plan = await _compiled(path, _structure([element]))
    await _replace(plan, 0, "quiet", "loud")
    assert plan.reading(0).strip() == "A loud surprise"


async def test_replaced_words_the_file_does_not_say_are_reported(tmp_path: Path) -> None:
    """The second box covers the first element's line too, whose words stay its."""
    path = _pdf(tmp_path / "t.pdf", [[("Alpha report", 12, 700), ("Beta report", 12, 680)]])
    both = {**_element("paragraph", "Beta report", 680), "bbox": {"l": 70.0, "b": 676.0, "r": 500.0, "t": 714.0}}
    plan = await _compiled(path, _structure([_element("paragraph", "Alpha report", 700), both]))
    await _replace(plan, 1, "Alpha", "Omega")
    assert "Omega" not in plan.reading(0)
    assert [problem.quote for problem in plan.found_by_checks()] == ["Alpha"]
    assert any("Omega" in left for left in plan.unfinished([0]))

    await _replace(plan, 1, "Alpha", "Alpha")
    assert not plan.found_by_checks() and not plan.unfinished([0])


async def test_a_power_is_pointed_out_until_it_is_heard_as_one(tmp_path: Path) -> None:
    raised = "BT /F1 12 Tf 72 600 Td (It grew by 10) Tj /F1 7 Tf 5 Ts (3) Tj /F1 12 Tf 0 Ts ( cells.) Tj ET\n"
    path = _pdf(tmp_path / "power.pdf", [[(TITLE, 24, 700)]], shapes=raised)
    body = _element("paragraph", "It grew by 103 cells.", 600)
    plan = await _compiled(path, _structure([_element("heading", TITLE, 700, size=24, level=1), body]))
    assert "10^3" in await plan.raised_note(0)
    fixer, reader = Model("fixer", lambda _: _say("Done.")), _happy("a")
    await _run(path, _structure([_element("heading", TITLE, 700, size=24, level=1), body]), fixer, [reader])
    assert "10^3" in fixer.sent[0] and "10^3" in reader.sent[0]

    await _replace(plan, 1, "103", "10 cubed")
    assert "10 cubed cells" in plan.reading(0) and not await plan.raised_note(0)


async def test_a_formula_is_given_all_its_words_at_once(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "t.pdf", [[("x = y2", 12, 700)]])
    plan = await _compiled(path, _structure([_element("formula", "x = y2", 700)]))
    refused = await plan.handle_replace_words(0, "y2", "y squared")
    assert not refused["ok"] and "actual_text" in refused["error"]
    assert plan.formulas_not_in_words(0) == [0]
    plan.handle_update_elements([{"id": 0, "actual_text": "x equals y squared"}])
    assert plan.formulas_not_in_words(0) == []


async def test_whoever_works_on_a_page_is_told_how_the_page_before_ends(tmp_path: Path) -> None:
    """Without that, nobody can tell that a sentence began there."""
    path, structure, first, rest = _over_two_pages(tmp_path)
    for element in structure["elements"]:
        element.pop("continued_ref", None)
        element.pop("continuation", None)

    def join(text: str) -> dict[str, Any]:
        begins_there = first in text and "Your job is page 2." in text and f"{CONTINUED} {rest}" not in text
        return _call(
            *([("update_elements", {"edits": [{"id": 2, "continued_from_page_before": True}]})] if begins_there else []),
            ("finish", {"summary": "done"}),
        )

    reader = _happy("a")
    result = await _run(path, structure, Model("fixer", join), [reader])
    apart, last = (e for e in result.structure_json["elements"] if e["text"] in (first, rest))
    assert apart["continued_ref"] == last["continued_ref"]
    assert any(f"{first} {CONTINUES}" in sent and f"{CONTINUED} {rest}" in sent for sent in reader.sent)


async def test_whoever_works_on_a_page_is_told_how_the_next_one_begins(tmp_path: Path) -> None:
    """And can join the two from there, before anyone looks at the next page."""
    path, structure, first, rest = _over_two_pages(tmp_path)
    for element in structure["elements"]:
        element.pop("continued_ref", None)
        element.pop("continuation", None)
    ends = max(i for i, e in enumerate(structure["elements"]) if e["page"] == 0)

    def join(text: str) -> dict[str, Any]:
        goes_on = rest in text and "Your job is page 1." in text and f"{first} {CONTINUES}" not in text
        edit = {"id": ends, "continues_on_next_page": True}
        return _call(*([("update_elements", {"edits": [edit]})] if goes_on else []), ("finish", {"summary": "done"}))

    reader = _happy("a")
    result = await _run(path, structure, Model("fixer", join), [reader])
    apart, last = (e for e in result.structure_json["elements"] if e["text"] in (first, rest))
    assert apart["continued_ref"] == last["continued_ref"]
    assert any(f"{first} {CONTINUES}" in sent and f"{CONTINUED} {rest}" in sent for sent in reader.sent)


async def test_a_picture_printed_again_on_other_pages_is_told_as_a_running_line_is(tmp_path: Path) -> None:
    """A logo at the top of every page would be spoken on every page."""
    path = _pdf(tmp_path / "logo.pdf", [[(BODY, 12, 600)] for _ in range(4)])
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        for n, page in enumerate(pdf.pages):
            # Another picture stands there on the third.
            page.contents_add(f"q 0 0.4 {int(n == 2)} rg 72 720 40 40 re f Q".encode())
        pdf.save(path)
    logos = [
        # A layout model's box is not quite the same on each page.
        _element("figure", "", 720, page=n, figure_index=n)
        | {"bbox": {"l": 72.0 - n, "b": 720.0, "r": 112.0, "t": 760.0 + n}}
        for n in range(4)
    ]
    structure = _structure(
        [e for n, logo in enumerate(logos) for e in (logo, _element("paragraph", f"{BODY} {n}", 600, page=n))], pages=4
    )
    plan = await _compiled(path, structure)
    first, _, second, _, other, _, last, _ = (e["_id"] for e in plan.elements)
    told = [plan.serialize_page_elements(n)[0].get("same_on_pages") for n in range(4)]
    assert told == [[1, 3], [0, 3], None, [0, 1]]
    # Whoever works on a later page is asked about it, and nobody about the first.

    def logos_asked_about() -> list[list[int]]:
        return [[i for i in plan.printed_before(n) if i in {first, second, other, last}] for n in range(4)]

    assert logos_asked_about() == [[], [second], [], [last]]

    describe = [{"id": i, "alt_text": "Lab logo"} for i in (first, other, last)]
    assert plan.handle_update_elements([*describe, {"id": second, "decorative": True}])["ok"]
    await plan.read_back()
    assert plan.spoken_again() == {"[Picture: Lab logo]": ([3], [1])}
    assert logos_asked_about() == [[], [], [], [last]]
    # A reviewer, who sees it and does not hear it, is told why.
    assert "same picture" in plan.silent_note(1) and not plan.silent_note(3)


async def test_a_footer_silent_on_some_pages_only_is_told_to_whoever_sees_the_whole_document(tmp_path: Path) -> None:
    pages = [[(f"Chapter {n}", 24, 700), (BODY, 12, 600), (NOTICE, 9, 40)] for n in range(4)]
    path = _pdf(tmp_path / "footer.pdf", pages)
    kinds = ["paragraph", "artifact", "paragraph", "artifact"]
    structure = _structure(
        [
            element
            for n, kind in enumerate(kinds)
            for element in (
                _element("heading", f"Chapter {n}", 700, size=24, level=1, page=n),
                _element("paragraph", BODY, 600, page=n),
                _element(kind, NOTICE, 40, page=n),
            )
        ],
        pages=4,
    )
    plan = await _compiled(path, structure)
    # Speaking it where it is first printed is right.
    assert plan.spoken_again() == {NOTICE: ([2], [1, 3])}
    # A layout step can lose a hyphen the file has, and only spoken text gets it back.
    for element in plan.elements:
        if element["type"] == "artifact":
            element["text"] = NOTICE.replace(" ", "- ", 1)
    assert list(plan.spoken_again().values()) == [([2], [1, 3])]
    # Whoever works on one page alone is told where else it is printed.
    heading, text, notice = plan.serialize_page_elements(2)
    assert notice["same_on_pages"] == text["same_on_pages"] == [0, 1, 3]

    def settle(text: str) -> dict[str, Any]:
        uneven = "The document, as it is now" in text and "spoken on 3; silent on 2, 4" in text
        change = {"filter": {"text_exact": NOTICE, "min_page": 2}, "set": {"silent_because": "footer"}}
        return _call(*([("bulk_update_elements", change)] if uneven else []), ("finish", {"summary": "done"}))

    reader = _happy("a")
    await _run(path, structure, Model("idle", lambda _: _call(("finish", {"summary": "done"}))), [reader])
    assert any("spoken on 3; silent on 2, 4" in sent for sent in reader.sent)
    result = await _run(path, structure, Model("fixer", settle), [_happy("a")])
    spoken = [e["page"] for e in result.structure_json["elements"] if e["text"] == NOTICE and e["type"] != "artifact"]
    assert spoken == [0]


def _read_scan(path: Path, lines: list[tuple[str, int]], typed: list[tuple[str, int]] = []) -> Path:
    """A page that is a picture, with the words read from it behind it, and
    maybe some words that were typed on it."""
    _pdf(path, [[(text, 12, y) for text, y in typed]])
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        page = pdf.pages[0]
        image = pdf.make_stream(b"\xff" * 12)
        image.Type, image.Subtype, image.ColorSpace = (pikepdf.Name(f"/{n}") for n in ("XObject", "Image", "DeviceRGB"))
        image.Width, image.Height, image.BitsPerComponent = 2, 2, 8
        page.Resources.XObject = pikepdf.Dictionary(Im=image)
        read = "".join(f"q BT /F1 12 Tf 3 Tr 72 {y} Td ({text}) Tj ET Q\n" for text, y in lines)
        page.contents_add(f"q 612 0 0 792 0 0 cm /Im Do Q\n{read}".encode(), prepend=True)
        pdf.save(path)
    return path


async def test_words_read_from_a_picture_are_asked_for_and_can_be_corrected_at_once(tmp_path: Path) -> None:
    misread, typed = "the Counci] of Presidants met", "Received by the Counci] office"
    path = _read_scan(tmp_path / "scan.pdf", [(misread, 600)], [(typed, 400)])
    plan = await _compiled(path, _structure([_element("paragraph", misread, 600), _element("paragraph", typed, 400)]))
    assert await plan.recognized_to_check(0) == ([0], [])
    assert await plan.has_recognized_words(0)

    edits = [{"id": 0, "actual_text": "the Council of Presidents met"}, {"id": 1, "actual_text": "Received by the Council"}]
    answer = plan.handle_update_elements(edits)

    # What a person typed is asked about first, and what a machine read is shown again.
    assert answer["applied"] == 1 and "office" in " ".join(answer["errors"])
    assert answer["changed_words"]["0"] == ['"Counci]" is now "Council"', '"Presidants" is now "Presidents"']
    assert await plan.recognized_to_check(0) == ([], [])
    await plan.handle_compile_and_verify()
    assert "the Council of Presidents met" in plan.reading(0) and typed in plan.reading(0)


async def test_lines_can_be_heard_where_their_author_ended_them(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "verse.pdf", [[("I kept a stick", 12, 600), ("beside the oar", 12, 585)]])
    verse = _element("paragraph", "I kept a stick beside the oar", 600)
    verse["bbox"]["b"] = 581.0
    plan = await _compiled(path, _structure([verse]))
    assert "I kept a stick beside the oar" in plan.reading(0)

    result = plan.handle_update_elements([{"id": 0, "actual_text": "I kept a stick\nbeside the oar"}])
    assert result["ok"] and "nothing_replaced" not in result
    await plan.read_back()
    assert "I kept a stick\nbeside the oar" in plan.reading(0)


async def test_words_read_from_a_picture_are_not_lost_unasked(tmp_path: Path) -> None:
    """A page of sixty names was given three of them. Correcting a word is no loss."""
    names = "Lorna Avery, Kim Sorel, Dana Whitlock, Pat Osei, Robin Castellanos"
    path = _read_scan(tmp_path / "scan.pdf", [(names, 600)])
    plan = await _compiled(path, _structure([_element("paragraph", names, 600)]))
    corrected = names.replace("Sorel", "Sorell")
    assert plan.handle_update_elements([{"id": 0, "actual_text": corrected}])["ok"]
    short = [{"id": 0, "actual_text": "Lorna Avery, Kim Sorell"}]
    asked = plan.handle_update_elements(short)
    assert asked["applied"] == 0 and "Robin Castellanos" in asked["errors"][0]
    assert plan.elements[0]["actual_text"] == corrected
    assert plan.handle_update_elements(short)["applied"] == 1


async def test_words_read_from_a_picture_that_are_right_can_be_given_back(tmp_path: Path) -> None:
    path = _read_scan(tmp_path / "scan.pdf", [(BODY, 600)])
    plan = await _compiled(path, _structure([_element("paragraph", BODY, 600)]))
    assert await plan.recognized_to_check(0) == ([0], [])
    assert plan.handle_update_elements([{"id": 0, "actual_text": BODY}])["ok"]
    assert await plan.recognized_to_check(0) == ([], []) and "actual_text" not in plan.elements[0]


async def test_both_a_fixer_and_a_reader_are_told_that_words_were_read_from_a_picture(tmp_path: Path) -> None:
    fixer, reader = Model("fixer", lambda text: _say("Done.")), Model("a", lambda text: _found())
    path = _read_scan(tmp_path / "scan.pdf", [(BODY, 600)])
    await _run(path, _structure([_element("paragraph", BODY, 600)]), fixer, [reader])
    assert any("text recognition" in text for text in fixer.sent)
    assert any("text recognition" in text for text in reader.sent)

    fixer, reader = Model("fixer", lambda text: _say("Done.")), Model("a", lambda text: _found())
    path = _pdf(tmp_path / "typed.pdf", [[(BODY, 12, 600)]])
    await _run(path, _structure([_element("paragraph", BODY, 600)]), fixer, [reader])
    assert not any("text recognition" in text for text in [*fixer.sent, *reader.sent])


async def test_a_report_is_asked_about_again_once_the_rest_of_the_document_has_changed(tmp_path: Path) -> None:
    """A page can come back to how it was when something was reported on it,
    while what made that wrong, elsewhere, is gone."""
    path = _pdf(tmp_path / "steps.pdf", [[("Step 1", 12, 600)], [("Step 2", 12, 600)]])
    steps = [_element("heading", "Step 1", 600, level=1), _element("paragraph", "Step 2", 600, page=1)]
    plan = await _compiled(path, _structure(steps))
    problem = {"page": 2, "kind": "heading", "quote": "Step 2", "problem": "Step 1 is a heading"}
    reader = Model("a", lambda text: _found(problem))
    judge = Model("j", lambda text: _say(json.dumps({"real": "# Step 1" in text, "why": "as it is now"})))
    reviewers = Reviewers(plan, [cast(Any, reader)], "low", cast(Any, judge))

    await reviewers.review([1])
    await reviewers.review([1])
    assert reviewers.problems([1]) and not judge.sent

    plan.handle_update_elements([{"id": 0, "type": "paragraph"}])
    await plan.read_back()
    await reviewers.review([1])
    assert not reviewers.problems([1]) and len(judge.sent) == len(reader.sent) == 1


async def test_words_can_be_added_from_a_box_that_runs_past_the_edge_of_their_picture(tmp_path: Path) -> None:
    path = _scan(tmp_path / "inset.pdf")
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        pdf.pages[0].Contents = pdf.make_stream(b"q 306 0 0 396 0 396 cm /Im0 Do Q")
        pdf.save(path)
    plan = await _compiled(path, _structure([]))
    # The picture is the page's upper left quarter.
    assert plan.handle_speak_drawn_words(0, [50, 200, 700, 260], NOTICE, "paragraph")["ok"]
    assert not plan.handle_speak_drawn_words(0, [550, 200, 700, 260], NOTICE, "paragraph")["ok"]
    checked = await plan.handle_compile_and_verify()
    assert plan.reading(0).count(NOTICE) == 1 and checked["visual_fidelity"]["zero_diff"]


async def test_a_letter_of_mathematics_can_be_given_a_name(tmp_path: Path) -> None:
    """Its number is above U+FFFF, so PDFium counts it as two characters."""
    path = _pdf(tmp_path / "symbols.pdf", [[("The value of Q for some property", 12, 600)]])
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        pdf.pages[0].Resources.Font.F1.ToUnicode = pdf.make_stream(
            b"1 begincodespacerange\n<00> <FF>\nendcodespacerange\n"
            b"1 beginbfrange\n<20> <50> <0020>\nendbfrange\n1 beginbfchar\n<51> <D835DC39>\nendbfchar\n"
            b"1 beginbfrange\n<52> <7E> <0052>\nendbfrange"
        )
        pdf.save(path)
    plan = await _compiled(path, _structure([_element("paragraph", "The value of \U0001d439 for some property", 600)]))
    assert "of \U0001d439 for" in plan.reading(0)
    assert (await plan.handle_replace_words(0, "\U0001d439", "F"))["ok"]
    # No P is printed, though "property" has the letter twice.
    assert not (await plan.handle_replace_words(0, "\U0001d443", "P", occurrence=1))["ok"]
    await plan.read_back()
    assert plan.reading(0) == "The value of F for some property"


def _split_line(path: Path) -> tuple[Path, dict[str, Any]]:
    """A paragraph whose box stops short of its line's last word."""
    path = _pdf(path, [[(TITLE, 12, 700), ("These courses", 12, 600)]], shapes="BT /F1 12 Tf 156 600 Td (are) Tj ET\n")
    short = _element("paragraph", "These courses", 600)
    short["bbox"]["r"] = 148.0
    return path, _structure([_element("heading", TITLE, 700, level=1), short])


async def test_a_word_is_not_read_again_after_text_that_says_it(tmp_path: Path) -> None:
    plan = await _compiled(*_split_line(tmp_path / "courses.pdf"))
    assert plan.reading(0).split("\n\n")[1].strip() == "These courses are"
    assert plan.handle_update_elements([{"id": 1, "actual_text": "These Courses are"}])["ok"]
    await plan.read_back()
    assert plan.reading(0).split("\n\n")[1:] == ["These Courses are"]


async def test_a_word_an_edit_leaves_in_no_element_gets_one_of_its_own(tmp_path: Path) -> None:
    """Otherwise it is read out where no fixer can change it."""
    plan = await _compiled(*_split_line(tmp_path / "courses.pdf"))
    assert plan.handle_update_elements([{"id": 1, "actual_text": "These two courses"}])["ok"]
    await plan.read_back()
    assert plan.reading(0).split("\n\n")[1:] == ["These two courses", "are"]
    left_over = next(e for e in plan.serialize_page_elements(0) if e["text"] == "are")
    assert plan.handle_merge_elements([1, left_over["id"]])["ok"]
    checked = await plan.handle_compile_and_verify()
    assert plan.reading(0).split("\n\n")[1:] == ["These two courses are"]
    assert [e["id"] for e in plan.serialize_page_elements(0)] == [0, 1] and checked["visual_fidelity"]["zero_diff"]


# What a tool does with what it was not made for


async def _prices(tmp_path: Path) -> RemediationPlan:
    """A heading, a table of three rows and a note under it."""
    cells = [("Item", 72, 700), ("Price", 200, 700), ("Desk", 72, 680), ("40", 200, 680), ("Lamp", 72, 660), ("15", 200, 660)]
    drawn = "".join(f"BT /F1 12 Tf {x} {y} Td ({text}) Tj ET\n" for text, x, y in [*cells, ("Al1 prices in do11ars", 72, 640)])
    path = _pdf(tmp_path / "prices.pdf", [[("Prices", 20, 740)]], shapes=drawn)
    words = "Item Price Desk 40 Lamp 15 Al1 prices in do11ars"
    return await _compiled(
        path,
        _structure(
            [
                _element("heading", "Prices", 740, size=20, level=1),
                {"type": "paragraph", "text": words, "page": 0, "bbox": {"l": 70, "b": 635, "r": 300, "t": 714}},
            ]
        ),
    )


PRICES = "<table><tr><th>Item</th><th>Price</th></tr><tr><td>Desk</td><td>40</td></tr><tr><td>Lamp</td><td>15</td></tr>{more}</table>"


@pytest.mark.parametrize("more", [{}, {"type": "table"}])
async def test_a_table_is_not_joined_to_text_as_if_it_were_text(tmp_path: Path, more: dict[str, Any]) -> None:
    plan = await _prices(tmp_path)
    [table, note] = [made["_id"] for made in _written(plan, await plan.handle_write_table([1], PRICES.format(more="")))]
    await plan.read_back()
    before = plan.reading(0)

    for ids in ([table, note], [note, table]):
        assert "write_table" in plan.handle_merge_elements(ids, more.get("type"))["error"]
    await plan.read_back()
    assert plan.reading(0) == before


def _written(plan: RemediationPlan, answer: dict[str, Any]) -> list[dict[str, Any]]:
    assert answer["ok"], answer
    return [elem for elem in plan.elements if elem["type"] != "heading"]


async def test_a_picture_is_not_lost_in_text_it_is_joined_to(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "boats.pdf", [[("Seen from the pier.", 12, 300)]], shapes="1 0 0 rg 72 550 200 100 re f\n0 0 1 rg 72 400 200 100 re f\n")
    pictures = [
        {"type": "figure", "text": "", "page": 0, "figure_index": n, "bbox": {"l": 72, "b": b, "r": 272, "t": b + 100}}
        for n, b in enumerate((550, 400))
    ]
    plan = await _compiled(path, _structure([*pictures, _element("paragraph", "Seen from the pier.", 300)]))
    described = [{"id": 0, "alt_text": "A red boat."}, {"id": 1, "alt_text": "A blue boat."}]
    assert plan.handle_update_elements(described)["ok"]

    assert not plan.handle_merge_elements([2, 0])["ok"]
    joined = plan.handle_merge_elements([0, 1])
    assert joined["ok"]
    assert "A blue boat." in json.dumps(joined)


async def test_what_was_corrected_outside_a_table_stays_corrected(tmp_path: Path) -> None:
    plan = await _prices(tmp_path)
    for words, spoken in (("do11ars", "dollars"), ("Al1", "All")):
        assert (await run_tool(plan, "replace_words", {"id": 1, "words": words, "spoken": spoken}))[0]["ok"]
    assert (await plan.handle_write_table([1], PRICES.format(more="")))["ok"]
    await plan.read_back()

    assert "All prices in dollars" in plan.reading(0)


async def test_a_page_given_as_text_is_a_page(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "pages.pdf", [[(BODY, 12, 600), (NOTICE, 12, 400)]] * 2)
    elements = [_element("paragraph", BODY, 600, page=page) for page in range(2)]
    plan = await _compiled(path, _structure(elements, pages=2))

    order = {"page": "2", "element_ids": ["1"]}
    with pytest.raises(ToolError):
        await run_tool(plan, "reorder_page_elements", order, pages={0})
    assert (await run_tool(plan, "reorder_page_elements", order, pages={1}))[0]["page"] == 2


async def test_a_fixer_sees_what_was_not_done_before_it_is_finished(tmp_path: Path) -> None:
    plan = await _prices(tmp_path)
    written = PRICES.format(more="<tr><td>Chair</td><td>99</td></tr>")
    fixer = Model(
        "fixer",
        _script(
            _call(("write_table", {"ids": [1], "html": written}), ("finish", {"summary": "Wrote the table"})),
            _call(("finish", {"summary": "The chair is not printed"})),
        ),
    )
    reviewers = Reviewers(plan, [_happy("a")], "low")  # type: ignore[list-item]
    run = await Fixers(plan, fixer, reviewers, "", "low").fix((0,))  # type: ignore[arg-type]

    assert "Chair 99" in fixer.sent[1]
    assert run.summary == "The chair is not printed"


async def test_html_that_is_printed_is_not_read_as_marks(tmp_path: Path) -> None:
    lines = ["Type <h1>My Page</h1> at the top.", 'Then <link rel="icon"> and <p>, once 3 < 4.']
    path = _pdf(tmp_path / "html.pdf", [[(line, 12, 600 - 40 * n) for n, line in enumerate(lines)]])
    plan = await _compiled(path, _structure([_element("paragraph", line, 600 - 40 * n) for n, line in enumerate(lines)]))

    assert plan.outline() == []
    assert [shown["text"] for shown in plan.serialize_page_elements(0)] == lines
    assert without_marks(plan.reading(0)).split() == " ".join(lines).split()
