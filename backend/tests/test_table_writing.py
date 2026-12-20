"""A table a model writes out: which cell each word of the page goes in."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from app.services.table_writing import Glyph, cell_boxes, parse_table, place_words
from tests.test_model_led_remediation import BODY, _compiled, _element, _pdf, _structure

SCHEDULE = [
    [("Day", 72), ("Time", 172), ("Activity", 272)],
    [("Monday", 72), ("9:00 am", 172), ("Cod review", 272)],
    [("10:00 am", 172), ("Lunch", 272)],
    [("Tuesday", 72), ("9:00 am", 172), ("Cod review", 272)],
]
WRITTEN = (
    "<table><tr><th>Day</th><th>Time</th><th>Activity</th></tr>"
    '<tr><th scope="row">Monday</th><td>9:00 am</td><td>Cod review</td></tr>'
    "<tr><td></td><td>10:00 am</td><td>Lunch</td></tr>"
    '<tr><th scope="row">Tuesday</th><td>9:00 am</td><td>Cod review</td></tr></table>'
)


def _draw(path: Path, rows: list[list[tuple[str, int]]], extra: str = "") -> Path:
    import pikepdf

    _pdf(path, [[]])
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        drawn = "".join(
            f"BT /F1 12 Tf {x} {700 - 20 * r} Td ({text}) Tj ET\n"
            for r, row in enumerate(rows)
            for text, x in row
        )
        pdf.pages[0].Contents = pdf.make_stream((drawn + extra).encode())
        pdf.save(path)
    return path


def _joined_grid(rows: int = 2) -> dict[str, Any]:
    """The schedule as a layout step got it: every row under the header in one."""
    table = _element("table", "", 640, size=12)
    table["bbox"] = {"l": 70.0, "b": 636.0, "r": 400.0, "t": 712.0}
    words = [["Day", "Time", "Activity"], ["Monday Tuesday", "9:00 am 10:00 am 9:00 am", "Cod review Lunch Cod review"]]
    return {
        **table,
        "num_rows": rows,
        "num_cols": 3,
        "cells": [
            {
                "row": r,
                "col": c,
                "text": words[r][c],
                "bbox": {"l": 70.0 + 100 * c, "b": 696.0 if r == 0 else 636.0, "r": 160.0 + 100 * c, "t": 712.0 if r == 0 else 692.0},
            }
            for r in range(rows)
            for c in range(3)
        ],
    }


async def test_rows_run_together_can_be_written_out(tmp_path: Path) -> None:
    plan = await _compiled(_draw(tmp_path / "t.pdf", SCHEDULE), _structure([_joined_grid()]))
    assert "9:00 am 10:00 am" in plan.reading(0)

    assert (await plan.handle_write_table([0], WRITTEN))["ok"]
    await plan.handle_compile_and_verify()
    spoken = " ".join(plan.reading(0).split())
    assert "<tr><th>Monday</th><td>9:00 am</td><td>Cod review</td></tr>" in spoken
    assert "<tr><td></td><td>10:00 am</td><td>Lunch</td></tr>" in spoken
    assert "<tr><th>Tuesday</th><td>9:00 am</td><td>Cod review</td></tr>" in spoken


async def test_words_left_out_are_asked_about_and_never_lost(tmp_path: Path) -> None:
    plan = await _compiled(_draw(tmp_path / "t.pdf", SCHEDULE), _structure([_joined_grid()]))
    before = plan.plan_digest()
    short = WRITTEN.replace("Lunch", "")
    refused = await plan.handle_write_table([0], short)
    assert not refused["ok"] and "Lunch" in refused["error"]
    assert plan.plan_digest() == before

    assert (await plan.handle_write_table([0], short))["ok"]
    await plan.read_back()
    assert "<td>10:00 am</td><td>Lunch</td>" in plan.reading(0)


async def test_the_files_own_words_are_spoken_not_the_models(tmp_path: Path) -> None:
    rows = [[("Presentationes", 72), ("Week", 272)], [("Essay", 72), ("Nine", 272)]]
    table = _element("table", "", 680)
    table |= {"bbox": {"l": 70.0, "b": 676.0, "r": 400.0, "t": 712.0}, "num_rows": 1, "num_cols": 1}
    table["cells"] = [{"row": 0, "col": 0, "text": "Presentationes Week Essay Nine", "bbox": table["bbox"]}]
    plan = await _compiled(_draw(tmp_path / "t.pdf", rows), _structure([table]))
    html = "<table><tr><th>Presentations</th><th>Week</th></tr><tr><td>Essay</td><td>Nine</td></tr></table>"
    if not (await plan.handle_write_table([0], html))["ok"]:
        assert (await plan.handle_write_table([0], html))["ok"]
    await plan.read_back()
    assert "Presentationes" in plan.reading(0) and "Presentations" not in plan.reading(0)


async def test_cells_drawn_with_no_gap_between_them_are_told_apart(tmp_path: Path) -> None:
    # Helvetica's "Evidence" is 48.7 points wide at this size, so "Data" touches it.
    rows = [[("Goal", 72), ("Plan", 120)], [("Evidence", 72), ("Data collection", 120)]]
    table = _element("table", "", 680)
    table |= {"bbox": {"l": 70.0, "b": 676.0, "r": 400.0, "t": 712.0}, "num_rows": 2, "num_cols": 2}
    table["cells"] = [
        {"row": 0, "col": 0, "text": "Goal Plan", "bbox": {"l": 70.0, "b": 696.0, "r": 400.0, "t": 712.0}},
        {"row": 1, "col": 0, "text": "EvidenceData collection", "bbox": {"l": 70.0, "b": 676.0, "r": 400.0, "t": 692.0}},
    ]
    plan = await _compiled(_draw(tmp_path / "t.pdf", rows), _structure([table]))
    html = "<table><tr><th>Goal</th><th>Plan</th></tr><tr><td>Evidence</td><td>Data collection</td></tr></table>"
    assert (await plan.handle_write_table([0], html))["ok"]
    await plan.read_back()
    assert "<td>Evidence</td><td>Data collection</td>" in plan.reading(0)


async def test_paragraphs_can_be_made_one_table_and_others_keep_their_words(tmp_path: Path) -> None:
    rows = [[("Name", 72), ("Score", 272)], [("Alice", 72), ("98", 272)]]
    path = _draw(tmp_path / "t.pdf", rows, f"BT /F1 12 Tf 72 600 Td ({BODY}) Tj ET\n")
    plan = await _compiled(
        path,
        _structure([_element("heading", "Name Score", 700, level=1), _element("paragraph", "Alice 98", 680), _element("paragraph", BODY, 600)]),
    )
    html = "<table><tr><th>Name</th><th>Score</th></tr><tr><td>Alice</td><td>98</td></tr></table>"
    unknown = await plan.handle_write_table([2], html)
    assert not unknown["ok"]
    made = await plan.handle_write_table([0, 1], html)
    assert made["ok"] and [e["type"] for _, e in plan.page_elements(0)] == ["table", "paragraph"]
    await plan.handle_compile_and_verify()
    spoken = plan.reading(0)
    assert "<th>Name</th><th>Score</th>" in spoken and "<td>Alice</td><td>98</td>" in spoken
    assert "#" not in spoken and BODY in spoken


def test_headers_and_spans_are_read_from_html() -> None:
    table = parse_table(
        "<table><tr><th rowspan=2>Year</th><th colspan='2'>M=0.2</th></tr><tr><th>Catch</th><th>SSB</th></tr>"
        "<tr><th>2020</th><td>409</td><td>2,635</td></tr><tr><th colspan=3>Later</th></tr></table>"
    )
    assert (table.num_rows, table.num_cols) == (4, 3)
    assert [(c.row, c.col, c.row_span, c.col_span, c.text, c.header) for c in table.cells] == [
        (0, 0, 2, 1, "Year", "column"),
        (0, 1, 1, 2, "M=0.2", "column"),
        (1, 1, 1, 1, "Catch", "column"),
        (1, 2, 1, 1, "SSB", "column"),
        (2, 0, 1, 1, "2020", "row"),
        (2, 1, 1, 1, "409", None),
        (2, 2, 1, 1, "2,635", None),
        (3, 0, 1, 3, "Later", "column"),
    ]
    for wrong in ("Name, Score", "<table></table>", "<table><tr><td>a</td></tr></table>" * 2):
        with pytest.raises(ValueError):
            parse_table(wrong)


@pytest.mark.parametrize("way", ["across", "up", "down", "leftward"])
def test_words_that_repeat_are_told_apart_by_where_they_are(way: str) -> None:
    grid = [["Item", "Pass", "Note"], ["One", "yes", "no"], ["Two", "no", "yes"], ["Three", "yes", "yes"]]
    glyphs = []
    for c in range(3):
        # Drawn a column at a time, so the order of the text says little.
        for r, row in enumerate(grid):
            for i, char in enumerate(row[c]):
                x, y = 100 * c + 6 * i, -20 * r
                if way == "leftward":
                    x = -100 * c + 6 * i
                box = {"l": x, "b": y, "r": x + 6, "t": y + 10}
                if way == "up":
                    box = {"l": -y - 10, "b": x, "r": -y, "t": x + 6}
                elif way == "down":
                    box = {"l": y, "b": -x - 6, "r": y + 10, "t": -x}
                glyphs.append(Glyph(char, {k: float(v) for k, v in box.items()}, i == 0))
    table = parse_table("".join(f"<tr>{''.join(f'<td>{text}</td>' for text in row)}</tr>" for row in grid))
    found = place_words(table, glyphs)
    assert found.share == 1.0 and not found.missing and not found.unwritten
    for cell in table.cells:
        assert cell.spoken == grid[cell.row][cell.col] and len(cell.lines) == 1
    assert all(len(boxes) == 1 for boxes in cell_boxes(table.cells))
