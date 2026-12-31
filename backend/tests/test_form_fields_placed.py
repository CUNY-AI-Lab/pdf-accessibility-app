"""Form fields are announced where they are on the page: among the words of
their line, or in their cell of a table."""

import re
from pathlib import Path
from typing import Any

import pikepdf
import pytest

from app.config import Settings
from app.pipeline.validator import ValidationResult
from app.services import model_led_plan
from app.services.model_led_plan import RemediationPlan

Fields = dict[str, list[float]]


@pytest.fixture(autouse=True)
def _standard_check(monkeypatch: pytest.MonkeyPatch) -> None:
    async def passes(**_: Any) -> ValidationResult:
        return ValidationResult(compliant=True, violations=[], raw_report={})

    monkeypatch.setattr(model_led_plan, "validate_pdf", passes)


def _form(path: Path, words: list[tuple[str, float, float]], fields: Fields, kind: str = "/Tx") -> Path:
    """A page with these words, each at its left end and baseline, and fields."""
    with pikepdf.new() as pdf:
        page = pdf.add_blank_page(page_size=(612, 792))
        font = pikepdf.Dictionary(
            Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1,
            BaseFont=pikepdf.Name.Courier, Encoding=pikepdf.Name.WinAnsiEncoding,
        )
        page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))
        page.Contents = pdf.make_stream(
            "".join(f"BT /F1 10 Tf {x} {y} Td ({text}) Tj ET\n" for text, x, y in words).encode()
        )
        page.Annots = pikepdf.Array(
            pdf.make_indirect(
                pikepdf.Dictionary(
                    Type=pikepdf.Name.Annot, Subtype=pikepdf.Name.Widget, FT=pikepdf.Name(kind),
                    T=pikepdf.String(name), TU=pikepdf.String(name), Rect=rect,
                )
            )
            for name, rect in fields.items()
        )
        pdf.Root.AcroForm = pdf.make_indirect(pikepdf.Dictionary(Fields=page.Annots))
        pdf.save(path)
    return path


async def _compiled(path: Path, elements: list[dict[str, Any]]) -> RemediationPlan:
    structure = {"page_count": 1, "title": "Form", "language": "en", "elements": elements}
    plan = RemediationPlan(path, structure, path.name, Settings(llm_api_key="test-key"))
    await plan.handle_compile_and_verify(adopt=True)
    return plan


def _paragraph(text: str, left: float, bottom: float, right: float, top: float, **more: Any) -> dict[str, Any]:
    box = {"l": left, "b": bottom, "r": right, "t": top}
    return {"type": "paragraph", "text": text, "page": 0, "bbox": box, **more}


def _heard(plan: RemediationPlan) -> str:
    """The page as read, with each field as its name in brackets."""
    named = re.sub(r"\[Field \d+: ([^,\]]+), (?:text field|checkbox), (?:blank|not checked)\]", r"[\1]", plan.reading(0))
    return " ".join(named.split())


# Courier's letters are each 6 points wide at this size.
LINE = "City ____ State ____ Zip"
BLANKS = {"State": [168, 696, 192, 710], "City": [102, 696, 126, 710]}


async def test_what_a_field_holds_is_said_with_it(tmp_path: Path) -> None:
    lines = {"Name": 700, "Campus": 660, "Notes": 620, "Enrolled": 580, "Retired": 540}
    path = _form(
        tmp_path / "in.pdf",
        [(name, 72, y) for name, y in lines.items()],
        {name: [160, y - 4, 260, y + 10] for name, y in lines.items()},
    )
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        name, campus, _notes, enrolled, retired = pdf.pages[0].Annots
        name.V = pikepdf.String("Grace [Hopper]")
        campus.FT, campus.Ff, campus.V = pikepdf.Name.Ch, 1 << 17, pikepdf.String("hc")
        campus.Opt = pikepdf.Array([pikepdf.Array([pikepdf.String("hc"), pikepdf.String("Hunter")])])
        enrolled.FT, enrolled.V, enrolled.AS = pikepdf.Name.Btn, pikepdf.Name.Yes, pikepdf.Name.Yes
        retired.FT, retired.AS = pikepdf.Name.Btn, pikepdf.Name.Off
        pdf.save(path)
    plan = await _compiled(path, [_paragraph(name, 72, y - 4, 130, y + 10) for name, y in lines.items()])
    assert re.findall(r"\[Field \d+: ([^\]]*)\]", plan.reading(0)) == [
        "Name, text field, Grace (Hopper)",
        "Campus, combo box, Hunter",
        "Notes, text field, blank",
        "Enrolled, checkbox, checked",
        "Retired, checkbox, not checked",
    ]


async def test_each_field_on_a_line_comes_after_its_own_label(tmp_path: Path) -> None:
    path = _form(tmp_path / "in.pdf", [(LINE, 72, 700)], BLANKS)
    plan = await _compiled(path, [_paragraph(LINE, 72, 696, 218, 710)])
    assert _heard(plan) == "City [City] ____ State [State] ____ Zip"


async def test_a_field_does_not_cut_the_blank_printed_for_it(tmp_path: Path) -> None:
    path = _form(tmp_path / "in.pdf", [(LINE, 72, 700)], {"City": [111, 696, 130, 710]})
    plan = await _compiled(path, [_paragraph(LINE, 72, 696, 218, 710)])
    assert _heard(plan) == "City [City] ____ State ____ Zip"


async def test_a_field_inside_a_paragraph_is_heard_at_its_words(tmp_path: Path) -> None:
    lines = [("I hereby    do    do not waive", 72, 700), ("my right to see this letter.", 72, 688)]
    path = _form(tmp_path / "in.pdf", lines, {"Waive": [126, 698, 136, 708], "Keep": [162, 698, 172, 708]})
    text = "I hereby do do not waive my right to see this letter."
    plan = await _compiled(path, [_paragraph(text, 72, 684, 254, 710)])
    assert _heard(plan) == "I hereby [Waive] do [Keep] do not waive my right to see this letter."


async def test_a_field_comes_after_words_that_are_replaced(tmp_path: Path) -> None:
    path = _form(tmp_path / "in.pdf", [(LINE, 72, 700)], {"City": BLANKS["City"]})
    plan = await _compiled(path, [_paragraph(LINE, 72, 696, 218, 710, actual_text="City, state and zip code")])
    assert _heard(plan) == "City, state and zip code [City]"


async def test_a_checkbox_outside_any_text_comes_before_the_words_beside_it(tmp_path: Path) -> None:
    words = [("Counselor", 72, 700), ("Date", 300, 700), ("I agree", 90, 680)]
    path = _form(tmp_path / "in.pdf", words, {"Agree": [74, 677, 84, 687]}, kind="/Btn")
    texts = [_paragraph(text, x, y - 3, x + 6 * len(text), y + 9) for text, x, y in words]
    plan = await _compiled(path, texts)
    assert _heard(plan) == "Counselor Date [Agree] I agree"


async def test_a_field_between_the_parts_of_one_text_is_among_its_words(tmp_path: Path) -> None:
    words = [("Action: Add", 72, 700), ("Drop", 170, 700), ("Swap", 230, 700)]
    boxes = [{"l": x, "b": y - 3, "r": x + 6 * len(text), "t": y + 9} for text, x, y in words]
    path = _form(tmp_path / "in.pdf", words, {"A": [145, 697, 155, 707], "D": [205, 697, 215, 707]}, kind="/Btn")
    text = _paragraph("Action: Add Drop Swap", 72, 697, 138, 709, extra_bboxes=boxes[1:])
    assert _heard(await _compiled(path, [text])) == "Action: Add [A] Drop [D] Swap"


async def test_an_entry_with_a_field_is_heard_whole_before_the_lines_in_it(tmp_path: Path) -> None:
    words = [("A. Address ____ in full", 72, 700), ("Street", 90, 688), ("____ City", 90, 676), ("B. Phone", 72, 660)]
    path = _form(tmp_path / "in.pdf", words, {"Address": [138, 696, 162, 710], "City": [90, 672, 114, 686]})
    texts = [_paragraph(text, x, y - 4, x + 6 * len(text), y + 10, list_level=1) for text, x, y in words]
    entries = [text | ({"type": "list_item"} if text["text"][1] == "." else {}) for text in texts]
    heard = "- A. Address [Address] ____ in full Street [City] ____ City - B. Phone"
    assert _heard(await _compiled(path, entries)) == heard

    # What is said for the entry is not said for the lines in it.
    entries[0]["actual_text"] = "A. Your address"
    assert _heard(await _compiled(path, entries)) == "- A. Your address [Address] Street [City] ____ City - B. Phone"


async def test_a_field_over_a_heading_comes_after_it(tmp_path: Path) -> None:
    words = [("Awards received", 72, 700), ("Other talents", 72, 640)]
    path = _form(tmp_path / "in.pdf", words, {"Awards": [72, 670, 300, 704]})
    [title, text] = [_paragraph(text, x, y - 3, x + 6 * len(text), y + 9) for text, x, y in words]
    plan = await _compiled(path, [title | {"type": "heading", "level": 1}, text])
    assert _heard(plan) == "# Awards received [Awards] Other talents"
    assert [entry["title"] for entry in plan.bookmarks] == ["Awards received"]

    [_, last] = [eid for eid, _ in plan.page_elements(0)]
    assert plan.fields_to_name(0) == [0]
    change = {"page": 0, "index": 0, "after_id": last, "tooltip": "Awards you received"}
    assert plan.handle_update_form_fields([change])["ok"]
    await plan.handle_compile_and_verify()
    assert _heard(plan) == "# Awards received Other talents [Awards you received]"
    assert plan.fields_to_name(0) == []


async def test_fields_put_in_one_place_come_in_the_order_given(tmp_path: Path) -> None:
    words = [("Courses taken:", 72, 700), ("High school", 72, 560)]
    boxes = {name: [x, y, x + 90, y + 14] for name, x, y in (("A", 72, 650), ("B", 200, 650), ("C", 72, 620), ("D", 200, 620))}
    path = _form(tmp_path / "in.pdf", words, boxes)
    plan = await _compiled(path, [_paragraph(text, x, y - 3, x + 6 * len(text), y + 9) for text, x, y in words])
    [first, _] = [eid for eid, _ in plan.page_elements(0)]
    for place, given in (("id", [0, 1, 2, 3]), ("id", [0, 2, 1, 3]), ("after_id", [0, 2, 1, 3]), ("after_id", [3, 2, 1, 0])):
        assert plan.handle_update_form_fields([{"page": 0, "index": index, place: first} for index in given])["ok"]
        await plan.handle_compile_and_verify()
        assert _heard(plan) == " ".join(["Courses taken:", *(f"[{'ABCD'[index]}]" for index in given), "High school"])


GRID = [("Name", 72, 700), ("Credits", 200, 700), ("First course", 72, 680), ("Second course", 72, 660)]
CREDITS = {"Second credits": [200, 657, 260, 669], "First credits": [200, 677, 260, 689]}


def _grid(rows: int) -> dict[str, Any]:
    """A table as the layout step gives it: only the cells with words in them."""
    texts = [(0, 0, *GRID[0]), (0, 1, *GRID[1]), (1, 0, *GRID[2]), (2, 0, *GRID[3])]
    cells = [
        {"row": row, "col": col, "text": text, "column_header": row == 0,
         "bbox": {"l": x, "b": y - 3.0, "r": x + 6 * len(text), "t": y + 9.0}}
        for row, col, text, x, y in texts
        if row < rows
    ]
    return {
        "type": "table", "page": 0, "bbox": {"l": 70, "b": 655, "r": 262, "t": 712},
        "num_rows": rows, "num_cols": 2, "cells": cells,
    }


def _cells(plan: RemediationPlan) -> list[str]:
    return [cell.strip() for cell in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", _heard(plan))]


async def test_a_field_is_in_the_empty_cell_it_is_printed_in(tmp_path: Path) -> None:
    path = _form(tmp_path / "in.pdf", GRID, CREDITS)
    plan = await _compiled(path, [_grid(3)])
    assert _cells(plan) == ["Name", "Credits", "First course", "[First credits]", "Second course", "[Second credits]"]


async def test_a_fixer_puts_a_field_in_a_cell_or_among_other_words(tmp_path: Path) -> None:
    note = "Shown at the end:"
    path = _form(tmp_path / "in.pdf", [*GRID, (note, 72, 620)], CREDITS)
    plan = await _compiled(path, [_grid(3), _paragraph(note, 72, 616, 180, 630)])
    [table, last] = [eid for eid, _ in plan.page_elements(0)]

    moved = plan.handle_update_form_fields([{"page": 0, "index": 0, "id": last}])
    assert moved == {"ok": True, "updated": 1, "errors": []}
    await plan.handle_compile_and_verify()
    assert "[Second credits]" not in _cells(plan)
    assert _heard(plan).endswith(f"{note} [Second credits]") or _heard(plan).endswith(f"[Second credits] {note}")

    assert plan.handle_update_form_fields([{"page": 0, "index": 0, "id": table, "row": 0, "col": 1}])["ok"]
    await plan.handle_compile_and_verify()
    assert _cells(plan)[1] in {"Credits [Second credits]", "[Second credits] Credits"}
    assert _heard(plan).count("[Second credits]") == 1

    assert not plan.handle_update_form_fields([{"page": 0, "index": 0, "id": table}])["ok"]
    assert not plan.handle_update_form_fields([{"page": 0, "index": 7, "id": last}])["ok"]


async def test_a_table_is_written_with_a_row_that_holds_only_fields(tmp_path: Path) -> None:
    fields = {"Name one": [72, 637, 132, 649], "Credits one": [200, 637, 260, 649]}
    path = _form(tmp_path / "in.pdf", GRID[:2], fields)
    table = _grid(1) | {"bbox": {"l": 70, "b": 635, "r": 262, "t": 712}}
    plan = await _compiled(path, [table])
    assert _cells(plan) == ["Name", "Credits"] and _heard(plan).endswith("</table> [Name one] [Credits one]")

    [table_id] = [eid for eid, _ in plan.page_elements(0)]
    html = (
        "<table><tr><th>Name</th><th>Credits</th></tr>"
        "<tr><td>[Field 0: Name one, text field]</td><td>[Field 1]</td></tr></table>"
    )
    made = await plan.handle_write_table([table_id], html)
    assert made["ok"] and "not_in_the_file" not in made
    await plan.handle_compile_and_verify()
    assert _cells(plan) == ["Name", "Credits", "[Name one]", "[Credits one]"]

    html = html.replace("[Field 1]", "[Field 8]")
    assert "8" in (await plan.handle_write_table([table_id], html))["no_such_fields"]


async def test_a_field_is_written_into_one_cell(tmp_path: Path) -> None:
    path = _form(tmp_path / "in.pdf", GRID, CREDITS)
    plan = await _compiled(path, [_grid(3)])
    [table_id] = [eid for eid, _ in plan.page_elements(0)]
    edits = [{"row": 1, "col": 1, "html": "[Field 0]"}, {"row": 2, "col": 1, "html": "[Field 1]"}]
    assert (await plan.handle_write_cells(table_id, edits))["ok"]
    await plan.handle_compile_and_verify()
    assert _cells(plan)[3] == "[Second credits]" and _cells(plan)[5] == "[First credits]"
