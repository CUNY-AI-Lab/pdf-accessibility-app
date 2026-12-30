"""A table a model writes out: which cell each word of the page goes in."""

from __future__ import annotations

import json
import random
import re
from pathlib import Path
from typing import Any, cast

import pytest

from app.pipeline.tagger import tag_pdf
from app.services.model_led_plan import _ByHeight, _is_in_cell
from app.services.model_led_remediation import Reviewers
from app.services.structure_text import CONTENTS_ENTRY, CONTINUED, CONTINUES
from app.services.table_writing import Glyph, cell_boxes, divided_by_lines, parse_table, place_words
from tests.test_model_led_remediation import (
    BODY,
    Model,
    _compiled,
    _element,
    _found,
    _pdf,
    _structure,
)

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


# The schedule as text recognition read it: letters taken for others, a mark for the edge of the paper,
# two words run together.
MISREAD = [
    [("Oay", 72), ("Time", 172), ("Activity |", 272)],
    [("Monday", 72), ("9:0O am", 172), ("Codreview", 272)],
    [("1O:00 am", 172), ("Lunch", 272)],
    [("Tuesday", 72), ("9:00 arn", 172), ("Cod review", 272)],
]
AS_PRINTED = [
    "<tr><th>Day</th><th>Time</th><th>Activity</th></tr>",
    "<tr><th>Monday</th><td>9:00 am</td><td>Cod review</td></tr>",
    "<tr><td></td><td>10:00 am</td><td>Lunch</td></tr>",
    "<tr><th>Tuesday</th><td>9:00 am</td><td>Cod review</td></tr>",
]


def _scanned(path: Path, read_as: list[list[tuple[str, float]]] | None = None) -> Path:
    """The schedule as a picture, with what was read from it as text behind it."""
    import pikepdf
    from PIL import Image, ImageDraw

    paper = Image.new("RGB", (612, 792), "white")
    for r, row in enumerate(SCHEDULE):
        for text, x in row:
            ImageDraw.Draw(paper).text((x, 82 + 20 * r), text, fill="black")
    _draw(path, read_as or MISREAD)
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        image = pdf.make_stream(paper.tobytes())
        image.Type, image.Subtype = pikepdf.Name.XObject, pikepdf.Name.Image
        image.Width, image.Height, image.BitsPerComponent = 612, 792, 8
        image.ColorSpace = pikepdf.Name.DeviceRGB
        page = pdf.pages[0]
        page.Resources.XObject = pikepdf.Dictionary(Im0=image)
        read = page.Contents.read_bytes().replace(b"BT ", b"BT 3 Tr ")
        page.Contents = pdf.make_stream(b"q 612 0 0 792 0 0 cm /Im0 Do Q\n" + read)
        pdf.save(path)
    return path


def _read_grid() -> dict[str, Any]:
    """The same as the layout step got it, with the words as they were read."""
    grid = _joined_grid()
    words = [
        ["Oay", "Time", "Activity |"],
        ["Monday Tuesday", "9:0O am 1O:00 am 9:00 arn", "Codreview Lunch Cod review"],
    ]
    for cell in grid["cells"]:
        cell["text"] = words[cell["row"]][cell["col"]]
    return grid


async def test_a_table_read_from_a_scan_says_what_was_written_for_it_at_once(tmp_path: Path) -> None:
    plan = await _compiled(_scanned(tmp_path / "scan.pdf"), _structure([_read_grid()]))
    assert "9:0O am 1O:00 am" in plan.reading(0)

    made = await plan.handle_write_table([0], WRITTEN)
    assert made["ok"] and "not_said_yet" not in made and "not_in_the_file" not in made
    # What is only spaced otherwise is no other word to look at again.
    changed = {(cell["row"], cell["col"]): cell["changes"] for cell in made["changed_words"]["cells"]}
    assert changed.keys() == {(0, 0), (0, 2), (1, 1), (2, 1), (3, 1)}
    assert changed[2, 1] == ['"1O:00" is now "10:00"']
    checked = await plan.handle_compile_and_verify()
    assert [line for line in plan.reading(0).splitlines() if line.startswith("<tr>")] == AS_PRINTED
    assert not plan.given_but_unheard(0)
    assert checked["visual_fidelity"]["zero_diff"] and not checked["verapdf"]["failed_rules"]


async def test_a_word_read_from_a_scan_that_was_left_out_stays_until_its_cell_is_settled(tmp_path: Path) -> None:
    plan = await _compiled(_scanned(tmp_path / "scan.pdf"), _structure([_read_grid()]))
    made = await plan.handle_write_table([0], WRITTEN.replace("Lunch", ""))
    [waiting] = made["not_said_yet"]["cells"]
    assert made["ok"] and "Lunch" in waiting
    await plan.read_back()
    read = plan.reading(0)
    assert "Lunch" in read and "<th>Day</th>" in read and "<td>Lunch</td>" not in read

    [row, col] = map(int, re.findall(r"row (\d), column (\d)", waiting)[0])
    words = {(1, 2): "Cod review", (2, 1): "10:00 am", (3, 2): "Cod review"}[row, col]
    settled = await plan.handle_write_cells(
        0, [{"row": row, "col": col, "html": words}, {"row": 2, "col": 2, "html": "Lunch"}]
    )
    assert settled["ok"], settled
    await plan.read_back()
    assert [line for line in plan.reading(0).splitlines() if line.startswith("<tr>")] == AS_PRINTED


async def test_a_cell_read_from_a_scan_can_be_written_whatever_it_was_read_as(tmp_path: Path) -> None:
    plan = await _compiled(_scanned(tmp_path / "scan.pdf"), _structure([_read_grid()]))
    assert (await plan.handle_write_table([0], WRITTEN))["ok"]
    written = await plan.handle_write_cells(
        0, [{"row": 0, "col": 0, "html": "Weekday"}, {"row": 2, "col": 1, "html": "11:30 pm"}]
    )
    assert written["ok"], written
    await plan.read_back()
    assert "<th>Weekday</th>" in plan.reading(0) and "<td>11:30 pm</td><td>Lunch</td>" in plan.reading(0)


# Barely read at all: most words as others, and nothing for one cell.
GARBLED = [
    [("Oav", 72), ("Tnne", 150), ("Aciiviiv", 250)],
    [("M0nd4v", 72), ("9:OO arn", 150), ("Codreview", 250)],
    [("lO:OO 4rn", 150)],
    [("Tuesday", 72), ("9:OO arn", 150), ("C0d", 250), ("rev1evv", 280)],
]


def _garbled_grid() -> dict[str, Any]:
    grid = _joined_grid()
    words = [["Oav", "Tnne", "Aciiviiv"], ["M0nd4v Tuesday", "9:OO arn lO:OO 4rn 9:OO arn", "Codreview C0d rev1evv"]]
    for cell in grid["cells"]:
        cell["text"] = words[cell["row"]][cell["col"]]
    return grid


async def test_a_scanned_table_can_be_written_however_little_of_it_was_read(tmp_path: Path) -> None:
    plan = await _compiled(_scanned(tmp_path / "scan.pdf", GARBLED), _structure([_garbled_grid()]))
    made = await plan.handle_write_table([0], WRITTEN)
    assert made["ok"] and "not_said_yet" not in made and "not_in_the_file" not in made
    checked = await plan.handle_compile_and_verify()
    # Lunch was not read, so it is heard for the picture where its row and column are.
    assert [line for line in plan.reading(0).splitlines() if line.startswith("<tr>")] == AS_PRINTED
    assert not plan.given_but_unheard(0)
    assert checked["visual_fidelity"]["zero_diff"] and not checked["verapdf"]["failed_rules"]
    # What can't be written there leaves it as it was.
    assert not (await plan.handle_write_cells(0, [{"row": 2, "col": 2, "html": "<ul><li>Soup</li><li>Tea</li></ul>"}]))["ok"]
    assert (await plan.handle_write_cells(0, [{"row": 0, "col": 0, "html": "Day"}]))["ok"]
    await plan.read_back()
    assert [line for line in plan.reading(0).splitlines() if line.startswith("<tr>")] == AS_PRINTED
    # It can be changed again, by itself or with the whole table.
    assert (await plan.handle_write_cells(0, [{"row": 2, "col": 2, "html": "Dinner"}]))["ok"]
    await plan.read_back()
    assert "<td>Dinner</td>" in plan.reading(0) and "Lunch" not in plan.reading(0)
    assert (await plan.handle_write_table([0], WRITTEN))["ok"]
    await plan.read_back()
    assert [line for line in plan.reading(0).splitlines() if line.startswith("<tr>")] == AS_PRINTED
    assert "Dinner" not in plan.reading(0)


async def test_words_added_from_the_picture_do_not_empty_other_cells_nothing_was_read_in(tmp_path: Path) -> None:
    """In a December 2026 trial a fixer gave two numbers that were not read an
    element each, as it was told to, and wrote the table with them. Fifteen
    other cells that had not been read either then said nothing."""
    read = [row if at != 2 else [] for at, row in enumerate(MISREAD)]
    plan = await _compiled(_scanned(tmp_path / "scan.pdf", read), _structure([_read_grid()]))
    added = plan.handle_speak_drawn_words(0, [275, 150, 380, 172], "10:00 am", "paragraph", None, None)
    assert added["ok"], added
    html = f"<table>{''.join(AS_PRINTED)}</table>"
    made = await plan.handle_write_table([0, added["id"]], html)
    assert made["ok"] and "not_in_the_file" not in made
    await plan.read_back()
    assert [line for line in plan.reading(0).splitlines() if line.startswith("<tr>")] == AS_PRINTED


async def test_a_cell_nothing_was_read_in_says_what_is_written_for_it(tmp_path: Path) -> None:
    plan = await _compiled(_scanned(tmp_path / "scan.pdf", GARBLED), _structure([_garbled_grid()]))
    assert (await plan.handle_write_table([0], WRITTEN.replace("Lunch", "")))["ok"]
    # Words that the cell beside it says are asked about first.
    asked = await plan.handle_write_cells(0, [{"row": 2, "col": 2, "html": "10:00 am"}])
    assert not asked["ok"] and "column 1" in asked["error"]
    assert (await plan.handle_write_cells(0, [{"row": 2, "col": 2, "html": "Lunch"}]))["ok"]
    await plan.read_back()
    assert [line for line in plan.reading(0).splitlines() if line.startswith("<tr>")] == AS_PRINTED
    # Where the file has the letters, a blank cell is blank.
    plan = await _compiled(_draw(tmp_path / "set.pdf", GARBLED), _structure([_garbled_grid()]))
    assert (await plan.handle_write_table([0], WRITTEN.replace("Lunch", "")))["ok"] is False


# Lines of a transcript, as text recognition can draw them: the time over the number after it.
LINES = [("9:36:14", "11", "you know"), ("9:36:15", "12", "we did"), ("9:36:23", "13", "at once"), ("9:36:26", "3", "yes")]


@pytest.mark.parametrize("missed", [None, 0, 1, 3])
async def test_cells_whose_words_were_read_over_each_other_keep_their_own(tmp_path: Path, missed: int | None) -> None:
    read = [
        [(f"{time} ", 72), *([] if row == missed else [(f"{number} ", 101)]), (said, 172)]
        for row, (time, number, said) in enumerate(LINES)
    ]
    table = _element("table", "", 640) | {
        "bbox": {"l": 70.0, "b": 636.0, "r": 400.0, "t": 712.0}, "num_rows": 1, "num_cols": 1,
    }
    table["cells"] = [{"row": 0, "col": 0, "text": " ".join(map(" ".join, LINES)), "bbox": table["bbox"]}]
    plan = await _compiled(_scanned(tmp_path / "scan.pdf", read), _structure([table]))
    rows = ["<tr>" + "".join(f"<td>{words}</td>" for words in line) + "</tr>" for line in LINES]
    assert (await plan.handle_write_table([0], f"<table>{''.join(rows)}</table>"))["ok"]
    await plan.read_back()
    assert [line for line in plan.reading(0).splitlines() if line.startswith("<tr>")] == rows
    # They can be written again one by one.
    assert (await plan.handle_write_cells(0, [{"row": 2, "col": 0, "html": "9:36:28"}, {"row": 2, "col": 1, "html": "18"}]))["ok"]
    await plan.read_back()
    assert "<tr><td>9:36:28</td><td>18</td><td>at once</td></tr>" in plan.reading(0)


async def test_each_paragraph_or_item_of_a_scanned_cell_says_what_was_written_for_it(tmp_path: Path) -> None:
    read = [
        [("1:04 Tne owls", 72), ("- bring a coal", 250)],
        [("4:05 hunt at night.", 72), ("- bring a hat", 250)],
        [("1:06 Hcrons fish", 72)],
        [("1:07 until dawn.", 72)],
    ]
    table = _element("table", "", 640) | {
        "bbox": {"l": 70.0, "b": 636.0, "r": 420.0, "t": 712.0}, "num_rows": 1, "num_cols": 2,
        "cells": [
            {"row": 0, "col": 0, "text": "", "bbox": {"l": 70.0, "b": 636.0, "r": 240.0, "t": 712.0}},
            {"row": 0, "col": 1, "text": "", "bbox": {"l": 245.0, "b": 636.0, "r": 420.0, "t": 712.0}},
        ],
    }
    plan = await _compiled(_scanned(tmp_path / "scan.pdf", read), _structure([table]))
    html = (
        "<table><tr><td><p>1:04 The owls 1:05 hunt at night.</p><p>1:06 Herons fish 1:07 until dawn.</p></td>"
        "<td><ul><li>bring a coat</li><li>bring a hat</li></ul></td></tr></table>"
    )
    done = await plan.handle_write_table([0], html)
    assert done["ok"] and [cell["col"] for cell in done["changed_words"]["cells"]] == [0, 1]
    await plan.read_back()
    says = plan.reading(0)
    assert "<p>1:04 The owls 1:05 hunt at night.</p> <p>1:06 Herons fish 1:07 until dawn.</p>" in says
    assert "<ul><li>bring a coat</li> <li>bring a hat</li></ul>" in says
    assert plan.given_but_unheard(0) == []
    # One can be written again, and words that nothing stands for are asked about first.
    again = "<p>1:04 The owls 1:05 hunt at night.</p><p>1:06 Herons fish</p>"
    asked = await plan.handle_write_cells(0, [{"row": 0, "col": 0, "html": again}])
    assert not asked["ok"] and "until dawn" in asked["error"]
    again = again.replace("fish", "wade 1:07 until dawn.")
    assert (await plan.handle_write_cells(0, [{"row": 0, "col": 0, "html": again}]))["ok"]
    await plan.read_back()
    assert "Herons wade 1:07 until dawn.</p>" in plan.reading(0) and "fish" not in plan.reading(0)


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


def _grid(words: list[list[str]], **more: Any) -> dict[str, Any]:
    """A table as a layout step gives it, which leaves blank cells out."""
    rows, columns = len(words), max(map(len, words))
    bottom = 696.0 - 20 * (rows - 1)
    return _element("table", "", 700) | {
        "bbox": {"l": 70.0, "b": bottom, "r": 70.0 + 100 * columns, "t": 712.0},
        "num_rows": rows,
        "num_cols": columns,
        "cells": [
            {
                "row": r, "col": c, "text": text,
                "bbox": {"l": 70.0 + 100 * c, "b": 696.0 - 20 * r, "r": 165.0 + 100 * c, "t": 712.0 - 20 * r},
            }
            for r, row in enumerate(words)
            for c, text in enumerate(row)
            if text
        ],
    } | more


def _draw_grid(path: Path, words: list[list[str]]) -> Path:
    return _draw(path, [[(text, 72 + 100 * c) for c, text in enumerate(row) if text] for row in words])


HOURS = [["Room", "Opens", ""], ["Library", "9:30", "daily"], ["Lab", "10:45", "weekdays"], ["Studio", "12:15", ""]]


@pytest.mark.parametrize("before", ["guessed", "chosen"])
async def test_a_table_has_the_headers_the_model_gave_it_or_none(tmp_path: Path, before: str) -> None:
    """The draft guesses at headers, or an earlier step chose some. From there
    on the model decides."""
    grades = [["MIDTERM", "FINAL"], ["98", "87"], ["76", "65"], ["54", "43"]]
    more: dict[str, Any] = {}
    if before == "chosen":
        grades[0] = ["Midterm", "Final"]
        more["table_llm_decisions"] = [
            {"suggested_action": "set_table_headers", "header_rows": [0], "row_header_columns": []}
        ]
    top = "".join(f"<th>{word}</th>" for word in grades[0])
    plan = await _compiled(_draw_grid(tmp_path / "t.pdf", grades), _structure([_grid(grades, **more)]))
    assert top in plan.reading(0)

    # The guess is part of the plan, so other changes leave it.
    assert plan.handle_update_table(0, header_cols=1)["ok"]
    await plan.read_back()
    assert top in plan.reading(0)
    assert "<tr><th>98</th><td>87</td></tr>" in plan.reading(0)

    assert plan.handle_update_table(0, header_rows=0, header_cols=0)["ok"]
    await plan.handle_compile_and_verify()
    assert top.replace("th>", "td>") in plan.reading(0) and "<th" not in plan.reading(0)


async def test_what_the_draft_took_for_a_list_can_be_said_to_be_a_table(tmp_path: Path) -> None:
    words = [["1. Read the chapter"], ["2. Write a reply"], ["3. Post it"]]
    plan = await _compiled(_draw_grid(tmp_path / "t.pdf", words), _structure([_grid(words)]))
    assert "<table>" not in plan.reading(0)
    assert plan.handle_update_table(0, is_layout_table=False)["ok"]
    await plan.read_back()
    assert "<table>" in plan.reading(0) and "<td>2. Write a reply</td>" in plan.reading(0)


@pytest.mark.parametrize("how", ["update_table", "update_cells", "write_table"])
async def test_a_blank_cell_can_be_a_header(tmp_path: Path, how: str) -> None:
    plan = await _compiled(_draw_grid(tmp_path / "t.pdf", HOURS), _structure([_grid(HOURS)]))
    if how == "update_table":
        done = plan.handle_update_table(0, header_rows=1)
    elif how == "update_cells":
        done = plan.handle_update_cells(0, [{"row": 0, "col": -1, "header": "column"}])
    else:
        written = "".join(
            "<tr>" + "".join(f"<{tag}>{text}</{tag}>" for text in row) + "</tr>"
            for tag, row in zip(["th", "td", "td", "td"], HOURS, strict=True)
        )
        done = await plan.handle_write_table([0], f"<table>{written}</table>")
    assert done["ok"], done
    checked = await plan.handle_compile_and_verify()
    assert "<tr><th>Room</th><th>Opens</th><th></th></tr>" in plan.reading(0)
    assert "<tr><td>Studio</td><td>12:15</td><td></td></tr>" in plan.reading(0)
    assert not checked["verapdf"]["failed_rules"]


async def test_a_blank_cell_takes_no_words_from_the_cells_around_it(tmp_path: Path) -> None:
    """Where a blank cell is can only be guessed, by sharing the table out
    evenly. Beside a tall row that guess lands on another cell's words."""
    words = [["Room", ""], ["Lab", "Ask the front desk"]]
    table = _grid(words)
    for tall in (table, table["cells"][-1]):
        tall["bbox"]["b"] -= 160
    plan = await _compiled(_draw_grid(tmp_path / "t.pdf", words), _structure([table]))
    assert plan.handle_update_table(0, header_rows=1, header_cols=1)["ok"]
    await plan.read_back()
    assert "<tr><th>Room</th><th></th></tr>" in plan.reading(0)
    assert "<tr><th>Lab</th><td>Ask the front desk</td></tr>" in plan.reading(0)


FEES = [["Fee", "Full"], ["In state", "9.50"], ["Out of state", ""], ["Tuition", "12.75"], ["Service", "3.25"]]


async def test_rows_of_a_table_can_be_made_ordinary_elements(tmp_path: Path) -> None:
    plan = await _compiled(_draw_grid(tmp_path / "t.pdf", FEES), _structure([_grid(FEES)]))
    refused = await plan.handle_split_element(0, [{"starts_with": "Fee"}, {"starts_with": "Out"}])
    assert not refused["ok"] and "take_apart_table" in refused["error"]
    assert not plan.handle_take_apart_table(0, [9])["ok"]

    done = plan.handle_take_apart_table(0, [2])
    assert [e["type"] for e in done["elements"]] == ["table", "paragraph", "table"]
    first, words, last = (e["id"] for e in done["elements"])
    assert first == 0 and [e.get("rows") for e in done["elements"]] == [2, None, 2]
    assert plan.handle_update_elements([{"id": words, "type": "heading", "level": 1}])["ok"]
    await plan.handle_compile_and_verify()
    spoken = plan.reading(0)
    assert spoken.count("<table>") == 2 and "# Out of state" in spoken
    assert spoken.index("9.50") < spoken.index("Out of state") < spoken.index("Tuition")
    assert not plan.undecided_lines(0)

    # All of what is left, too.
    done = plan.handle_take_apart_table(last, None)
    assert [e["text"] for e in done["elements"]] == ["Tuition", "12.75", "Service", "3.25"]
    await plan.read_back()
    assert plan.reading(0).count("<table>") == 1 and not plan.undecided_lines(0)


# The whole of the word, or half of it.
@pytest.mark.parametrize("edge", [125.0, 133.0])
async def test_a_word_in_the_boxes_of_two_cells_goes_to_the_one_it_is_written_in(
    tmp_path: Path, edge: float
) -> None:
    """A layout model's box for a cell can take in a word at the edge of the
    next, which is then spoken there."""
    lines = [[("Act", 72), ("Penalty", 172)], [("Anyone", 72), ("is", 130), ("A felony", 172)], [("guilty", 72)]]
    table = _grid([["Act", "Penalty"], ["Anyone is guilty", "A felony"]])
    first, second = (cell["bbox"] for cell in table["cells"][2:])
    table["bbox"]["b"] = first["b"] = 656.0
    second["l"] = edge
    plan = await _compiled(_draw(tmp_path / "t.pdf", lines), _structure([table]))
    assert ">Anyone guilty</td><td>is A felony</td>" in plan.reading(0)

    # These are heard one after another, but aren't printed so.
    refused = await plan.handle_replace_words(0, "Anyone guilty", "Anyone is guilty", row=1, col=0)
    assert not refused["ok"] and "update_cells" in refused["error"]
    unheard = await plan.handle_replace_words(0, "Anyone was guilty", "Anyone is guilty", row=1, col=0)
    assert not unheard["ok"] and "update_cells" not in unheard["error"]

    cells = [{"row": 1, "col": 0, "html": "Anyone is guilty"}, {"row": 1, "col": 1, "html": "A felony"}]
    written = await plan.handle_write_cells(0, cells)
    assert written["ok"], written
    await plan.read_back()
    assert ">Anyone is guilty</td><td>A felony</td>" in plan.reading(0)


LATE = "Rule 6: Late work policy for every course"


def _box_that_stops_short(tmp_path: Path) -> tuple[Path, dict[str, Any]]:
    """A cell whose last line is under its box, though in the table's."""
    lines = [
        [("Topic", 72), ("What to say", 172)],
        [("Grades", 72), ("* Post them every week and give everyone time to ask", 172)],
        [("about them", 172)],
        [(f"* {LATE}", 172)],
    ]
    table = _grid([["Topic", "What to say"], ["Grades", "* Post them every week and give everyone time to ask about them"]])
    table["bbox"] |= {"b": 632.0, "r": 520.0}
    table["cells"][1]["bbox"]["r"] = 520.0
    table["cells"][3]["bbox"] |= {"b": 654.0, "r": 520.0}
    return _draw(tmp_path / "t.pdf", lines), table


async def test_a_line_under_a_cells_box_can_be_changed_where_it_is_heard(tmp_path: Path) -> None:
    path, table = _box_that_stops_short(tmp_path)
    plan = await _compiled(path, _structure([table]))
    assert f"about them * {LATE}</td>" in plan.reading(0)

    asks = "Post them every week and give everyone time to ask about them"
    html = f"<ul><li>{asks}</li><li>{LATE}</li></ul>"
    written = await plan.handle_write_cells(0, [{"row": 1, "col": 1, "html": html}])
    assert written["ok"], written
    await plan.read_back()
    assert f"<ul><li>* {asks}</li> <li>* {LATE}</li></ul>" in plan.reading(0)
    asked, changed = [await plan.handle_replace_words(0, "Late work", "Overdue work", row=1, col=1) for _ in range(2)]
    assert "misspellings" in asked["error"] and changed["ok"], changed


@pytest.mark.parametrize(
    ("kind", "items", "numbering"),
    [
        ("ol", ["1. Write your response", "2. Answer one other student"], "/Decimal"),
        ("ol", ["b. Write your response", "c. Answer one other student"], "/LowerAlpha"),
        ("ul", ["J. Smith, editor", "A. Jones, printer"], None),
    ],
)
async def test_a_list_in_a_cell_is_numbered_when_it_is_written_so(
    tmp_path: Path, kind: str, items: list[str], numbering: str | None
) -> None:
    """Every list in a cell was read as one with bullets, so a reader kept
    reporting numbered ones that a fixer had set right."""
    import pikepdf

    path = _draw(tmp_path / "t.pdf", [[("Week", 72), ("Assignment", 172)], [("13", 72), (items[0], 172)], [(items[1], 172)]])
    table = _grid([["Week", "Assignment"], ["13", " ".join(items)]])
    table["bbox"] |= {"b": 654.0, "r": 400.0}
    table["cells"][3]["bbox"] |= {"b": 654.0, "r": 400.0}
    plan = await _compiled(path, _structure([table]))
    html = f"<{kind}><li>{items[0]}</li><li>{items[1]}</li></{kind}>"
    written = await plan.handle_write_cells(0, [{"row": 1, "col": 1, "html": html}])
    assert written["ok"], written
    await plan.read_back()
    assert f"<{kind}><li>{items[0]}</li> <li>{items[1]}</li></{kind}>" in plan.reading(0)

    structure, descriptions, _ = plan.export_clean_plan()
    tagged = tmp_path / "tagged.pdf"
    await tag_pdf(
        input_path=path, output_path=tagged, structure_json=structure, alt_texts=descriptions, original_filename="t.pdf",
    )
    with pikepdf.open(tagged) as pdf:
        [found] = [node for node in pdf.objects if isinstance(node, pikepdf.Dictionary) and node.get("/S") == "/L"]
        assert (str(found.A.ListNumbering) if "/A" in found else None) == numbering


async def test_a_line_in_no_part_of_a_cell_is_read_as_it_is_printed(tmp_path: Path) -> None:
    """Its end is nearer to a longer line above than to the short one before it."""
    path, table = _box_that_stops_short(tmp_path)
    boxes = [{"l": 172.0, "b": 676.0, "r": 470.0, "t": 692.0}, {"l": 172.0, "b": 656.0, "r": 232.0, "t": 672.0}]
    table["cells"][3]["items"] = [{"path": [["L", 0], ["LI", 1]], "boxes": boxes, "page": 0}]
    plan = await _compiled(path, _structure([table]))
    assert LATE in plan.reading(0)


async def test_rows_that_share_a_cell_are_taken_apart_together(tmp_path: Path) -> None:
    table = _grid(FEES)
    table["cells"][0]["row_span"] = 2
    table["cells"] = [c for c in table["cells"] if c["text"] != "In state"]
    plan = await _compiled(_draw_grid(tmp_path / "t.pdf", FEES), _structure([table]))
    refused = plan.handle_take_apart_table(0, [1])
    assert not refused["ok"] and "[0, 1]" in refused["error"]
    assert plan.handle_take_apart_table(0, [0, 1])["ok"]


async def test_what_was_taken_for_one_table_can_be_written_as_two(tmp_path: Path) -> None:
    plan = await _compiled(_draw(tmp_path / "t.pdf", SCHEDULE), _structure([_joined_grid()]))
    rows = WRITTEN.removeprefix("<table>").removesuffix("</table>").split("</tr>")
    first, second = ("</tr>".join(part) for part in (rows[:3], rows[3:]))
    made = await plan.handle_write_table([0], f"<table>{first}</tr></table><table>{second}</table>")
    assert made["ok"], made
    assert [(t["rows"], t["columns"]) for t in made["tables"]] == [(3, 3), (1, 3)]
    assert [eid for eid, _ in plan.page_elements(0)] == [t["id"] for t in made["tables"]]
    await plan.handle_compile_and_verify()
    spoken = plan.reading(0)
    assert spoken.count("<table>") == 2
    assert spoken.index("Lunch") < spoken.rindex("<table>") < spoken.index("Tuesday")


def test_tables_side_by_side_take_no_words_from_each_other() -> None:
    glyphs = _set_in_lines([
        "1  A. Yes.             1  A. No.",
        "2  Q. And the boat?    2  Q. And the dock?",
        "3  A. Yes. The         3  A. The",
        "4  boat was there.     4  dock was gone.",
        "1  Q. The boat?        1  A. Yes.",
        "2  A. Yes. The         2  Q. The dock?",
        "3  boat.               3  A. No.",
    ])
    # The left side to its end, then the right.
    sides = [
        ["A. Yes.", "Q. And the boat?", "A. Yes. The", "boat was there."], ["Q. The boat?", "A. Yes. The", "boat."],
        ["A. No.", "Q. And the dock?", "A. The", "dock was gone."], ["A. Yes.", "Q. The dock?", "A. No."],
    ]
    table = parse_table("".join(
        "<table>" + "".join(f"<tr><td>{n}</td><td>{said}</td></tr>" for n, said in enumerate(side, 1)) + "</table>"
        for side in sides
    ))
    found = place_words(table, glyphs)
    assert found.share == 1.0 and not found.unwritten and not found.missing
    assert [cell.spoken for cell in table.cells] == [cell.text for cell in table.cells]
    boxes = cell_boxes(table.cells)
    left, right = boxes[: len(boxes) // 2], boxes[len(boxes) // 2 :]
    assert max(box["r"] for own in left for box in own) < min(box["l"] for own in right for box in own)


def test_a_cell_that_shares_a_misread_word_with_the_next_says_all_that_was_written() -> None:
    glyphs = _set_in_lines(["Logan Airport.10:53  Q. Yes."])
    for glyph in glyphs:
        glyph.recognized = True
    table = parse_table("<table><tr><td>Logan Airport.</td><td>10:53</td><td>Q. Yes.</td></tr></table>")
    place_words(table, glyphs)
    says = [{item: made.written for item, made in cell.corrections.items()} for cell in table.cells]
    assert says == [{None: "Logan Airport."}, {None: "10:53"}, {}]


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


def test_what_is_outside_a_table_in_a_cell_is_not_ended_from_inside_it() -> None:
    [cell] = parse_table(
        "<table><tr><td><ul><li>Dates <table><tr><td rowspan=2>May</td><td>1<li>2</li></ul></td></tr>"
        "<tr><td></td></tr></table> are set</li><li>Rooms</li></ul></td></tr></table>"
    ).cells
    outer, within = ["L", "LI"], ["L", "LI", "Table", "TD"]
    assert cell.text.split() == ["Dates", "May", "1", "2", "are", "set", "Rooms"]
    assert [[role for role, _ in place] for _, place in filter(None, cell.items)] == [
        outer, *[within] * 2, [*within, "L", "LI"], *[outer] * 3
    ]
    [inner] = cell.tables
    assert (inner["num_rows"], inner["num_cols"]) == (2, 2)
    assert [(c["row"], c["col"], c["row_span"]) for c in inner["cells"]] == [(0, 0, 2), (0, 1, 1), (1, 1, 1)]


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
    for wrong in ("Name, Score", "<table></table>"):
        with pytest.raises(ValueError):
            parse_table(wrong)


def _set_in_lines(lines: list[str]) -> list[Glyph]:
    glyphs = []
    for r, line in enumerate(lines):
        for i, char in enumerate(line):
            if char != " ":
                box = {"l": 6.0 * i, "b": -20.0 * r, "r": 6.0 * i + 6, "t": 10.0 - 20 * r}
                glyphs.append(Glyph(char, box, i == 0 or line[i - 1] == " "))
    return glyphs


def _upright(x: float, top: float, bottom: float) -> dict[str, float]:
    return {"l": x, "r": x, "b": bottom, "t": top}


@pytest.mark.parametrize(
    ("lines", "parts"),
    [
        ([_upright(45, 10, 0)], [["Year 5", "Internship"]]),
        # The edges of a box around every line, or one line drawn twice.
        ([_upright(-1, 10, -20), _upright(110, 10, -20)], []),
        ([_upright(45, 10, 0), _upright(45.4, 10, -20)], [["Year 5 Fall", "Internship Spring"]]),
        # Each row's own line, not in the same place.
        ([_upright(45, 10, 0), _upright(30, -10, -20)], [["Year 5", "Internship"], ["Fall", "Spring"]]),
        # A line through a word, or between two of its letters, is not between words.
        ([_upright(57, 10, 0), _upright(60, 10, 0)], []),
    ],
)
def test_the_words_a_line_is_drawn_between_are_told_apart(
    lines: list[dict[str, float]], parts: list[list[str]]
) -> None:
    assert divided_by_lines(_set_in_lines(["Year 5  Internship", "Fall    Spring"]), lines) == parts


def test_the_letters_of_a_cell_are_found_by_their_height() -> None:
    """In the order the text runs, on the edges of its boxes too, and none
    that is another's: the same as from a look at every letter."""
    rng = random.Random(1)
    spots = [(rng.randrange(0, 100, 5), rng.randrange(0, 100, 5)) for _ in range(400)]
    glyphs = [
        Glyph("x", {"l": x - 1.0, "b": y - 1.0, "r": x + 1.0, "t": y + 1.0}, at=(float(x), float(y))) for x, y in spots
    ]
    letters = _ByHeight(glyphs)

    def box() -> dict[str, float]:
        (left, right), (low, high) = (sorted(rng.sample(range(0, 105, 5), 2)) for _ in range(2))
        return {"l": float(left), "b": float(low), "r": float(right), "t": float(high)}

    for _ in range(200):
        cell: dict[str, Any] = {"bbox": box(), "extra_bboxes": [box() for _ in range(rng.randrange(3))]}
        if rng.random() < 0.3:
            cell |= {"letters": [{"l": 20.0, "b": 20.0}], "other_letters": [{"l": 60.0, "b": 60.0}]}
        found = letters.in_cell(cell)
        looked = [glyph for glyph in glyphs if _is_in_cell(cell, glyph)]
        assert list(map(id, found)) == list(map(id, looked))
    assert letters.in_cell({}) == [] and _ByHeight([]).in_cell({"bbox": box()}) == []


async def test_a_line_drawn_through_a_cell_is_shown_to_the_fixer_and_the_readers(tmp_path: Path) -> None:
    words = [["Term", "Course"], ["Year 5 Internship", ""]]
    drawn = [[("Term", 72), ("Course", 172)], [("Year 5", 72), ("Internship", 172)]]
    table = _grid(words)
    table["cells"][-1]["bbox"]["r"] = 270.0
    plan = await _compiled(_draw(tmp_path / "t.pdf", drawn, "165 676 m 165 712 l S\n"), _structure([table]))
    readers = Reviewers(plan, [cast(Any, Model("a", lambda text: _found()))], "low")

    [shown], _ = await plan.page_view(0)
    assert shown["line_drawn_between"] == [{"row": 1, "col": 0, "words": ["Year 5", "Internship"]}]
    assert '\\"Year 5\\" | \\"Internship\\"' in json.dumps(await readers.page_content(0))

    html = "<table><tr><th>Term</th><th>Course</th></tr><tr><td>Year 5</td><td>Internship</td></tr></table>"
    assert (await plan.handle_write_table([0], html))["ok"]
    await plan.handle_compile_and_verify()
    [shown], _ = await plan.page_view(0)
    assert "line_drawn_between" not in shown and not await plan.divided_note(0)


def test_an_ordered_list_stands_for_the_numbers_printed_before_its_items() -> None:
    glyphs = _set_in_lines(["1. Boats", "2. Docks", "a. North", "b. South", "Step 3. Nets"])
    items = "<li>Boats</li><li>Docks<{0}><li>North</li><li>South</li></{0}></li><li>Nets</li>"
    for kind, left_out in (("ol", ["Step"]), ("ul", ["1.", "2.", "a.", "b.", "Step", "3."])):
        table = parse_table(f"<table><tr><td><{kind}>{items.format(kind)}</{kind}></td></tr></table>")
        found = place_words(table, glyphs, all_its_own=True)
        assert sorted([*found.kept, *found.unwritten]) == sorted(left_out)
        # Whether or not anyone is told, no printed word is lost.
        assert sum(len(line) for line in table.cells[0].lines) == len(glyphs)


async def test_a_cell_the_file_reads_in_another_order_than_written_is_reported(tmp_path: Path) -> None:
    """Such as in a scan whose words were recognized out of order."""
    grid = [["Kind", "Effects"], ["Loss", "rhythms Circadian"]]
    plan = await _compiled(_draw_grid(tmp_path / "t.pdf", grid), _structure([_grid(grid)]))
    reported = []
    for effects in ("Circadian rhythms", "rhythms Circadian"):
        before = plan.page_snapshot(0)
        written = f"<tr><td>Loss</td><td>{effects}</td></tr>"
        result = await plan.handle_write_table([0], f"<table><tr><th>Kind</th><th>Effects</th></tr>{written}</table>")
        assert result["ok"], result
        await plan.read_back()
        reported.append([(cell["row"], cell["col"], cell["is_read_as"]) for cell in plan.out_of_order(0, before)])
        assert not plan.out_of_order(0, plan.page_snapshot(0))
    assert reported == [[(1, 1, "rhythms Circadian")], []]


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


DUTIES = [
    [("Role", 72), ("Duties", 222)],
    [("Editor", 72), ("Before print:", 222)],
    [("- Check the", 222)],
    [("proofs", 232)],
    [("- Sign off", 222)],
    [("Then archive it.", 222)],
    [("Printer", 72), ("Prints it", 222)],
]
DUTIES_WRITTEN = (
    "<table><tr><th>Role</th><th>Duties</th></tr>"
    "<tr><td>Editor</td><td>Before print:<ul><li>Check the proofs</li><li>Sign off</li></ul>Then archive it.</td></tr>"
    "<tr><td>Printer</td><td>Prints it</td></tr></table>"
)


def _duties() -> dict[str, Any]:
    table = _element("table", "", 640, size=12)
    words = [["Role", "Duties"], ["Editor Printer", "Before print: - Check the proofs - Sign off Then archive it. Prints it"]]
    return {
        **table,
        "bbox": {"l": 70.0, "b": 576.0, "r": 400.0, "t": 712.0},
        "num_rows": 2,
        "num_cols": 2,
        "cells": [
            {
                "row": r,
                "col": c,
                "text": words[r][c],
                "bbox": {"l": 70.0 + 150 * c, "b": 696.0 if r == 0 else 576.0, "r": 210.0 + 190 * c, "t": 712.0 if r == 0 else 692.0},
            }
            for r in range(2)
            for c in range(2)
        ],
    }


async def test_a_list_inside_a_cell_is_spoken_as_a_list(tmp_path: Path) -> None:
    import pikepdf

    path = _draw(tmp_path / "t.pdf", DUTIES)
    plan = await _compiled(path, _structure([_duties()]))
    assert (await plan.handle_write_table([0], DUTIES_WRITTEN))["ok"]
    checked = await plan.handle_compile_and_verify()
    spoken = " ".join(plan.reading(0).split())
    cell = spoken[spoken.index("Before print:") : spoken.index("</td>", spoken.index("Before print:"))]
    assert cell.count("<ul>") == 1 and cell.count("<li>") == 2
    assert cell.index("<li>Check the proofs") < cell.index("<li>Sign off") < cell.index("Then archive it.")
    assert cell.endswith("</ul> Then archive it.") or cell.endswith("</ul>Then archive it.")
    assert "<td>Prints it</td>" in spoken
    assert not checked["verapdf"]["failed_rules"]

    structure, descriptions, _ = plan.export_clean_plan()
    tagged = tmp_path / "tagged.pdf"
    await tag_pdf(
        input_path=path, output_path=tagged, structure_json=structure,
        alt_texts=descriptions, original_filename="t.pdf",
    )
    with pikepdf.open(tagged) as pdf:
        kinds: list[tuple[str, str]] = []

        def walk(node: Any, parent: str) -> None:
            if isinstance(node, pikepdf.Array):
                for kid in node:
                    walk(kid, parent)
            elif isinstance(node, pikepdf.Dictionary) and "/S" in node:
                kinds.append((parent, str(node.S)))
                walk(node.get("/K"), str(node.S))

        walk(pdf.Root.StructTreeRoot.K, "")
    assert kinds.count(("/TD", "/L")) == 1 and kinds.count(("/L", "/LI")) == 2
    assert kinds.count(("/LI", "/LBody")) == 2


async def test_a_word_in_a_cell_goes_with_the_nearest_line_of_its_list(tmp_path: Path) -> None:
    """The letters of the last line are tall enough to reach over the one above."""
    import pikepdf

    path = _draw(tmp_path / "t.pdf", [[("Kind", 72), ("Effects", 172)]])
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        pdf.pages[0].contents_add(
            b"BT /F1 12 Tf 72 680 Td (Loss) Tj ET BT /F1 12 Tf 172 680 Td (Circadian rhythms) Tj ET "
            b"BT /F1 20 Tf 172 667 Td (Eggs) Tj ET"
        )
        pdf.save(path)
    table = _grid([["Kind", "Effects"], ["Loss", "Circadian rhythms Eggs"]])
    for box in (table["bbox"], *(cell["bbox"] for cell in table["cells"][2:])):
        box |= {"b": 660.0, "r": 280.0 if box["l"] > 100 or box is table["bbox"] else 165.0}
    plan = await _compiled(path, _structure([table]))
    written = "<tr><td>Loss</td><td><ul><li>Circadian rhythms</li><li>Eggs</li></ul></td></tr>"
    result = await plan.handle_write_table([0], f"<table><tr><th>Kind</th><th>Effects</th></tr>{written}</table>")
    assert result["ok"], result
    await plan.read_back()
    assert re.findall(r"<li>(.*?)</li>", plan.reading(0)) == ["Circadian rhythms", "Eggs"]


async def test_markup_in_a_cells_replacement_is_read_out_as_characters(tmp_path: Path) -> None:
    path = _draw(tmp_path / "t.pdf", DUTIES)
    plan = await _compiled(path, _structure([_duties()]))
    assert (await plan.handle_write_table([0], DUTIES_WRITTEN))["ok"]
    faked = "Before print:<ul><li>Check the proofs</li><li>Sign off</li></ul>Then archive it."
    assert plan.handle_update_cells(0, [{"row": 1, "col": 1, "actual_text": faked}])["ok"]
    await plan.handle_compile_and_verify()
    spoken = " ".join(plan.reading(0).split())
    assert "&lt;ul&gt;&lt;li&gt;Check the proofs" in spoken and "<ul>" not in spoken


def test_the_words_of_each_list_item_are_told_apart() -> None:
    table = parse_table(
        "<table><tr><td>a<ul><li>b<ul><li>c</li></ul></li></ul>d<ol><li>e</li></ol></td><td><li>f</li></td></tr></table>"
    )
    assert table.cells[0].text == "a b c d e"
    outer = (("L", 0), ("LI", 1))
    assert table.cells[0].items == [
        (0, ()), (1, outer), (2, (*outer, ("L", 2), ("LI", 3))), (3, ()), (4, (("L", 4), ("LI", 5)))
    ]
    # An item written without its list is still an item.
    assert table.cells[1].items == [(0, (("L", 0), ("LI", 1)))]


@pytest.mark.parametrize(
    ("html", "places"),
    [
        ("the rest</li><li>next</li></ul>", {"the rest": "L LI", "next": "L LI"}),
        ("the rest</li></ul></li><li>next</li></ul>after", {"the rest": "L LI L LI", "next": "L LI", "after": ""}),
        ("the rest</p><p>next</p>", {"the rest": "P", "next": "P"}),
        ("the rest</p>", {"the rest": "P"}),
        ("the rest</p></li><li>next</li></ul>", {"the rest": "L LI", "next": "L LI"}),
        ("<ul continued><li continued>the rest</li><li>next</li></ul>", {"the rest": "L LI", "next": "L LI"}),
        ("<p continued>the rest</p>", {"the rest": "P"}),
    ],
)
def test_a_cell_can_begin_with_the_rest_of_an_item_or_paragraph(html: str, places: dict[str, str]) -> None:
    [cell] = parse_table(f"<table><tr><td>{html}</td></tr></table>").cells
    found: dict[str, list[str]] = {}
    for word, piece in zip(cell.text.split(), cell.items, strict=True):
        found.setdefault(" ".join(role for role, _ in piece[1]), []).append(word)
    wanted: dict[str, list[str]] = {}
    for words, inside in places.items():
        wanted.setdefault(inside, []).extend(words.split())
    assert found == wanted and cell.goes_on


@pytest.mark.parametrize("html", ["<p>a<ul><li>b</li></ul></p>", "<ul><li>a</li></li><li>b</li></ul></ul>", "a<br>b", "a<p>b</p></p>", "a<p continued>b</p>"])
def test_only_its_beginning_says_that_a_cell_goes_on(html: str) -> None:
    [cell] = parse_table(f"<table><tr><td>{html}</td></tr></table>").cells
    assert not cell.goes_on


def test_the_words_of_each_paragraph_in_a_cell_are_told_apart() -> None:
    table = parse_table(
        "<table><tr><td>a<p>b c</p><p>d<ul><li>e<p>f</p></li></ul></td><td><p>g h</p></td></tr></table>"
    )
    item = (("L", 2), ("LI", 3))
    assert table.cells[0].items == [
        (0, ()), (1, (("P", 0),)), (1, (("P", 0),)), (2, (("P", 1),)), (3, item), (4, (*item, ("P", 4)))
    ]
    # One paragraph is all the cell is.
    assert table.cells[1].items == [None, None]


async def test_the_paragraphs_of_a_cell_are_heard_apart(tmp_path: Path) -> None:
    lines = [[("Week 1", 72), ("Concept map", 172)], [("Case studies", 172)], [("Week 2", 72), ("Lab visit", 172)]]
    table = _grid([["Week 1", "Concept map Case studies"], ["", ""], ["Week 2", "Lab visit"]])
    plan = await _compiled(_draw(tmp_path / "t.pdf", lines), _structure([table]))
    written = (
        '<table><tr><th scope="row">Week 1</th><td><p>Concept map</p><p>Case studies</p></td></tr>'
        '<tr><th scope="row">Week 2</th><td><p>Lab visit</p></td></tr></table>'
    )
    assert (await plan.handle_write_table([0], written))["ok"]
    checked = await plan.handle_compile_and_verify()
    spoken = " ".join(plan.reading(0).split())
    assert "<td><p>Concept map</p> <p>Case studies</p></td>" in spoken
    assert "<td>Lab visit</td>" in spoken
    assert not checked["verapdf"]["failed_rules"]


async def test_a_cell_keeps_its_headings_and_the_lists_inside_its_lists(tmp_path: Path) -> None:
    words = [["Policy", "Late work"], ["", "Hand in:"], ["", "one draft"], ["", "one essay"], ["", "Ask early"], ["Grades", "On Fridays"]]
    path = _draw(
        tmp_path / "t.pdf", [[(text, 72 + 100 * c) for c, text in enumerate(row) if text] for row in words],
        "BT /F1 20 Tf 72 740 Td (Syllabus) Tj ET\n",
    )
    title = _element("heading", "Syllabus", 740, size=20, level=1)
    plan = await _compiled(path, _structure([title, _grid(words)]))
    cell = (
        "<td><h2>Late work</h2> <ul><li>Hand in: <ul><li>one draft</li> <li>one essay</li></ul></li> "
        "<li>Ask early</li></ul></td>"
    )
    written = (
        f'<table><tr><th scope="row">Policy</th>{cell}</tr>'
        '<tr><th scope="row">Grades</th><td>On Fridays</td></tr></table>'
    )
    assert (await plan.handle_write_table([1], written))["ok"]
    checked = await plan.handle_compile_and_verify()
    assert cell in " ".join(plan.reading(0).split())
    assert [(h["level"], h["text"]) for h in plan.outline()] == [(1, "Syllabus"), (2, "Late work")]
    assert plan.bookmarks_are_the_headings()
    assert not checked["verapdf"]["failed_rules"]


@pytest.mark.parametrize("how", ["the table", "the cell"])
async def test_a_table_printed_inside_a_cell_is_a_table_there(tmp_path: Path, how: str) -> None:
    words = [["Grading", "Sample:", ""], ["", "", "Points"], ["", "Essay", "40"], ["", "Bonus", ""], ["", "Total", "100"], ["Support", "Ask early", ""]]
    path = _draw(tmp_path / "t.pdf", [[(text, 72 + 100 * c) for c, text in enumerate(row) if text] for row in words])
    plan = await _compiled(path, _structure([_grid(words)]))
    inner = (
        '<p>Sample:</p> <table><tr><th></th> <th>Points</th></tr> <tr><th scope="row">Essay</th> <td>40</td></tr> '
        '<tr><th scope="row">Bonus</th> <td></td></tr> <tr><th scope="row">Total</th> <td>100</td></tr></table>'
    )
    cell = inner if how == "the table" else "Sample: Points Essay 40 Bonus Total 100"
    written = (
        f'<table><tr><th scope="row">Grading</th><td>{cell}</td></tr>'
        '<tr><th scope="row">Support</th><td>Ask early</td></tr></table>'
    )
    made = await plan.handle_write_table([0], written)
    assert made["ok"], made
    if how == "the cell":
        assert (await plan.handle_write_cells(made["id"], [{"row": 0, "col": 1, "html": inner}]))["ok"]
    checked = await plan.handle_compile_and_verify()
    spoken = " ".join(plan.reading(0).split())
    assert f"<th>Grading</th><td>{inner}</td>".replace(' scope="row"', "") in spoken
    assert "<th>Support</th><td>Ask early</td>" in spoken
    assert not checked["verapdf"]["failed_rules"]


async def test_words_a_table_was_written_without_stay_elements_and_can_go_back(tmp_path: Path) -> None:
    plan = await _compiled(_draw(tmp_path / "t.pdf", SCHEDULE), _structure([_joined_grid()]))
    header = WRITTEN[WRITTEN.index("<tr>") : WRITTEN.index("</tr>") + len("</tr>")]
    done = await plan.handle_write_table([0], WRITTEN.replace(header, ""))
    assert done["ok"], done
    left = done["left_out"]["elements"]
    assert " ".join(e["text"] for e in left) == "Day Time Activity"
    await plan.read_back()
    assert plan.reading(0).index("Activity") < plan.reading(0).index("<table>")

    # Without them the table would have a blank header row.
    refused = await plan.handle_write_table([0], WRITTEN)
    assert not refused["ok"] and str([e["id"] for e in left]) in refused["error"]
    assert (await plan.handle_write_table([*(e["id"] for e in left), 0], WRITTEN))["ok"]
    await plan.read_back()
    assert "<tr><th>Day</th><th>Time</th><th>Activity</th></tr>" in plan.reading(0)
    assert plan.reading(0).count("Activity") == 1


async def test_what_is_silent_beside_a_table_stays_silent_when_it_is_written(tmp_path: Path) -> None:
    number = _element("artifact", "Page 7", 720) | {"bbox": {"l": 70.0, "b": 716.0, "r": 130.0, "t": 732.0}}
    path = _draw(tmp_path / "t.pdf", SCHEDULE, "BT /F1 12 Tf 72 720 Td (Page 7) Tj ET\n")
    table = _joined_grid()
    table["bbox"]["t"] = 734.0
    plan = await _compiled(path, _structure([number, table]))
    done = await plan.handle_write_table([1], WRITTEN)
    assert done["ok"] and "left_out" not in done
    await plan.read_back()
    assert "Page 7" not in plan.reading(0)


@pytest.mark.parametrize("before", ["no headers", "headers"])
@pytest.mark.parametrize("after", ["guessed", "headers"])
async def test_a_table_said_to_go_on_from_the_page_before_does(tmp_path: Path, before: str, after: str) -> None:
    """Whatever headers either part has: the fixer that sees both pages says."""
    import pikepdf

    path = _draw_grid(tmp_path / "t.pdf", FEES)
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        pdf.pages.append(pdf.pages[0])
        pdf.pages[1].Contents = pdf.make_stream(
            b"".join(
                b"BT /F1 12 Tf %d %d Td (%s) Tj ET\n" % (72 + 100 * c, 700 - 20 * r, text.encode())
                for r, row in enumerate(HOURS[1:]) for c, text in enumerate(row[:2])
            )
        )
        pdf.save(path)
    first, rest = _grid(FEES), _grid([row[:2] for row in HOURS[1:]], page=1)
    plan = await _compiled(path, _structure([first, rest], pages=2))
    assert plan.handle_update_table(0, header_rows=1 if before == "headers" else 0)["ok"]
    if after == "headers":
        assert plan.handle_update_table(1, header_rows=1)["ok"]
    assert plan.handle_update_table(1, continued_from_page_before=True)["ok"]
    checked = await plan.handle_compile_and_verify()
    assert "<table continued>" in plan.reading(1)
    assert "Studio" in plan.reading(1) and "<table continued>" not in plan.reading(0)
    if after == "guessed":
        assert "<th>" not in plan.reading(1)
    assert not checked["verapdf"]["failed_rules"]


async def test_a_header_printed_again_is_silent_whichever_of_its_rows_a_label_is_in(tmp_path: Path) -> None:
    """A label as tall as two rows is in the first of them on one page, as the
    layout step has it, and in the second on the next."""
    import pikepdf

    tops = ([["", "Fall", "Spring"], ["Account", "Budget", "Budget"]], [["Account", "Fall", "Spring"], ["", "Budget", "Budget"]])
    rows = [[["5100", "12.50", "13.75"]], [["5200", "8.25", "9.10"]]]
    first, second = (top + own for top, own in zip(tops, rows, strict=True))
    path, later = _draw_grid(tmp_path / "t.pdf", first), _draw_grid(tmp_path / "later.pdf", second)
    with pikepdf.open(path, allow_overwriting_input=True) as pdf, pikepdf.open(later) as rest:
        pdf.pages.extend(rest.pages)
        pdf.save(path)
    plan = await _compiled(path, _structure([_grid(first), _grid(second, page=1)], pages=2))
    for table in (0, 1):
        assert plan.handle_update_table(table, header_rows=2, header_cols=1)["ok"]
    assert plan.handle_update_table(1, continued_from_page_before=True)["ok"]
    await plan.read_back()
    assert plan.reading(0).count("Budget") == 2 and "Budget" not in plan.reading(1)
    assert "<tr><th>5200</th><td>8.25</td><td>9.10</td></tr>" in plan.reading(1)

    # Another header is not a repeat of it, and is read.
    plan = await _compiled(path, _structure([_grid(first), _grid(second, page=1)], pages=2))
    assert plan.handle_update_table(0, header_rows=1)["ok"] and plan.handle_update_table(1, header_rows=2)["ok"]
    assert plan.handle_update_table(1, continued_from_page_before=True)["ok"]
    await plan.read_back()
    assert plan.reading(1).count("Budget") == 2


async def test_a_table_can_be_said_to_end_on_its_page_when_no_other_follows(tmp_path: Path) -> None:
    plan = await _compiled(_draw_grid(tmp_path / "t.pdf", HOURS), _structure([_grid(HOURS)]))
    ends = {"continues_on_next_page": False, "row_continues_on_next_page": False, "continued_from_page_before": False}
    assert plan.handle_update_table(0, header_rows=1, **ends)["ok"]
    assert not plan.handle_update_table(0, continues_on_next_page=True)["ok"]


async def test_words_of_a_cell_are_found_beside_a_mark_of_the_next_one(tmp_path: Path) -> None:
    """The mark is printed within the room a cell is given around its box."""
    lines = [[("Week", 72), ("Plan", 172)], [("3", 72), (".", 167), (": Field trip on May 4: meet at noon", 177)]]
    table = _grid([["Week", "Plan"], ["3 .", ": Field trip on May 4: meet at noon"]])
    table["bbox"]["r"] = table["cells"][3]["bbox"]["r"] = 400.0
    table["cells"][2]["bbox"]["r"] = 170.5
    table["cells"][3]["bbox"]["l"] = 171.0
    plan = await _compiled(_draw(tmp_path / "t.pdf", lines), _structure([table]))
    for words, spoken in ((": Field", "Field"), ("4:", "4"), ("4 meet", "4, meet")):
        done = await plan.handle_replace_words(0, words, spoken, row=1, col=1)
        assert done["ok"], (words, done)
        await plan.read_back()
    assert "<td>Field trip on May 4, meet at noon</td>" in plan.reading(0)


async def test_a_cell_is_found_by_its_words_when_one_has_them(tmp_path: Path) -> None:
    plan = await _compiled(_draw_grid(tmp_path / "t.pdf", HOURS), _structure([_grid(HOURS)]))
    assert (await plan.handle_replace_words(0, "weekdays", "on weekdays"))["ok"]
    await plan.read_back()
    assert "on weekdays" in plan.reading(0)
    nowhere = await plan.handle_replace_words(0, "Sunday", "Monday")
    elsewhere = await plan.handle_replace_words(0, "Studio", "The studio", row=1, col=0)
    twice = await plan.handle_replace_words(0, "5", "five")
    assert not nowhere["ok"] and not elsewhere["ok"] and not twice["ok"]
    assert "row 3, column 0" in elsewhere["error"]
    assert "row 2, column 1; row 3, column 1" in twice["error"]


def _two_pages(path: Path, head: list[list[str]], tail: list[list[str]]) -> Path:
    """A table that goes on over the page."""
    import pikepdf

    _draw_grid(path, head)
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        pdf.pages.append(pdf.pages[0])
        pdf.pages[1].Contents = pdf.make_stream(
            b"".join(
                b"BT /F1 12 Tf %d %d Td (%s) Tj ET\n" % (72 + 100 * c, 700 - 20 * r, text.encode())
                for r, row in enumerate(tail) for c, text in enumerate(row) if text
            )
        )
        pdf.save(path)
    return path


async def test_words_corrected_in_a_row_cut_by_a_page_break_are_known_to_be_heard(tmp_path: Path) -> None:
    """In a December 2026 trial a fixer was told that none of these were heard,
    though they all were, and spent 125 requests on putting that right."""
    head, tail = [["29", "Swifts nest"], ["29", "Owls hunt"]], [["1", "after dark"], ["2", "Herons fish"]]
    path = _two_pages(tmp_path / "t.pdf", head, tail)
    plan = await _compiled(path, _structure([_grid(head), _grid(tail, page=1)], pages=2))
    assert plan.handle_update_cells(0, [{"row": row, "col": 0, "actual_text": "25"} for row in (0, 1)])["ok"]
    done = plan.handle_update_table(0, continues_on_next_page=True, row_continues_on_next_page=True)
    assert done["joined_to_next_page"]["cells_heard_as_one"] == ["25 + 1", "Owls hunt + after dark"]
    await plan.read_back()
    assert f"<td>25 {CONTINUES}</td>" in plan.reading(0) and "29" not in plan.reading(0)
    assert plan.given_but_unheard(0) == []


async def test_a_row_cut_by_a_page_break_is_one_row(tmp_path: Path) -> None:
    import pikepdf

    head = [["Day", "Rules"], ["Monday", "Bring a card, and"]]
    tail = [["", "sign in at the desk"], ["Tuesday", "Closed"]]
    path = _two_pages(tmp_path / "t.pdf", head, tail)
    plan = await _compiled(path, _structure([_grid(head), _grid(tail, page=1)], pages=2))
    assert plan.handle_update_table(0, header_rows=1, header_cols=1)["ok"]
    assert plan.handle_update_table(1, header_rows=0, header_cols=1)["ok"]
    joined = plan.handle_update_table(1, continued_from_page_before=True)["joined_to_page_before"]
    assert joined["last_row_before_break"] == head[1] and joined["first_row_after_break"] == tail[0]
    await plan.read_back()
    assert f"<td>Bring a card, and</td></tr>\n{CONTINUES}</table>" in plan.reading(0)

    joined = plan.handle_update_table(1, row_continued_from_page_before=True)["joined_to_page_before"]
    assert joined["cells_heard_as_one"] == ["Monday + ", "Bring a card, and + sign in at the desk"]
    checked = await plan.handle_compile_and_verify()
    assert f"<th>Monday</th><td>Bring a card, and {CONTINUES}</td></tr>" in plan.reading(0)
    first, second = re.findall("<tr.*</tr>", plan.reading(1))
    assert first == f"<tr continued><th></th><td>{CONTINUED} sign in at the desk</td></tr>"
    assert second == "<tr><th>Tuesday</th><td>Closed</td></tr>"
    assert checked["visual_fidelity"]["zero_diff"] and not checked["verapdf"]["failed_rules"]
    # One row in the file, with one cell for the rule.
    made = tmp_path / "made.pdf"
    await tag_pdf(path, made, plan.structure, [], language="en")
    with pikepdf.open(made) as pdf:
        [document] = pdf.Root.StructTreeRoot.K
        [table] = [node for node in document.K if node.S == "/Table"]
        assert len(table.K) == 3
        assert {mcr.Pg.objgen for mcr in table.K[1].K[1].K} == {page.obj.objgen for page in pdf.pages}

    # So is one whose cell goes on with a list: its items are read where they are printed.
    html = (
        "<table><tr><td></td><td><ul><li>sign in</li><li>at the desk</li></ul></td></tr>"
        '<tr><th scope="row">Tuesday</th><td>Closed</td></tr></table>'
    )
    assert (await plan.handle_write_table([1], html))["ok"]
    assert plan.handle_update_table(1, continued_from_page_before=True, row_continued_from_page_before=True)["ok"]
    await plan.read_back()
    assert "sign in" not in plan.reading(0) and f"Bring a card, and {CONTINUES}" in plan.reading(0)
    assert f"<td>{CONTINUED} <ul><li>sign in</li> <li>at the desk</li></ul></td>" in plan.reading(1)
    # When the cell ends in a list on the first page too, the two are one list.
    html = (
        '<table><tr><th>Day</th><th>Rules</th></tr><tr><th scope="row">Monday</th>'
        "<td><ul><li>Bring a card, and</li></ul></td></tr></table>"
    )
    assert (await plan.handle_write_table([0], html))["ok"]
    checked = await plan.handle_compile_and_verify()
    assert re.search(rf"<ul><li>Bring a card, and</li>\s*</ul> {CONTINUES}", plan.reading(0))
    assert f"<td>{CONTINUED} <ul continued><li>sign in</li> <li>at the desk</li></ul></td>" in plan.reading(1)
    assert not checked["verapdf"]["failed_rules"]
    await tag_pdf(path, made, plan.export_clean_plan()[0], [], language="en")
    with pikepdf.open(made) as pdf:
        [document] = pdf.Root.StructTreeRoot.K
        [table] = [node for node in document.K if node.S == "/Table"]
        [rules] = [kid for kid in table.K[1].K[1].K if kid.get("/S") == "/L"]
        assert len(rules.K) == 3 and all(item.P.objgen == rules.objgen for item in rules.K)


@pytest.mark.parametrize(
    ("ends", "begins", "first", "second", "tags"),
    [
        (
            "<ul><li>Bring a card</li><li>and then</li></ul>",
            "sign in</li><li>at the desk</li></ul>",
            "<ul><li>Bring a card</li> <li>and then</li></ul>",
            "<ul continued><li continued>sign in</li> <li>at the desk</li></ul>",
            {"/L": 1, "/LI": 3, "/LBody": 3},
        ),
        (
            "<ul><li>Bring a card<ul><li>and then",
            "sign in</li></ul></li><li>at the desk</li></ul>",
            "<ul><li>Bring a card <ul><li>and then</li></ul></li></ul>",
            "<ul continued><li continued><ul continued><li continued>sign in</li></ul></li> <li>at the desk</li></ul>",
            {"/L": 2, "/LI": 3, "/LBody": 3},
        ),
        (
            "<p>Bring a card</p><p>and then",
            "sign in</p><p>at the desk</p>",
            "<p>Bring a card</p> <p>and then</p>",
            "<p continued>sign in</p> <p>at the desk</p>",
            {"/P": 3},
        ),
        # One page's fixer calls it a paragraph, and the other's an item.
        (
            "<ul><li>Bring a card</li><li>and then</li></ul>",
            "<p continued>sign in</p><ul><li>at the desk</li></ul>",
            "<ul><li>Bring a card</li> <li>and then</li></ul>",
            "<ul continued><li continued>sign in</li> <li>at the desk</li></ul>",
            {"/L": 1, "/LI": 3, "/LBody": 3},
        ),
        # Told only that the row was cut, what each page has stays apart.
        (
            "<p>Bring a card</p><p>and then</p>",
            "<p>sign in</p><p>at the desk</p>",
            "<p>Bring a card</p> <p>and then</p>",
            "<p>sign in</p> <p>at the desk</p>",
            {"/P": 4},
        ),
    ],
)
async def test_what_a_page_break_cuts_inside_a_cell_is_one(
    tmp_path: Path, ends: str, begins: str, first: str, second: str, tags: dict[str, int]
) -> None:
    import pikepdf

    head = [["Day", "Rules"], ["Monday", "Bring a card"], ["", "and then"]]
    tail = [["", "sign in"], ["", "at the desk"], ["Tuesday", "Closed"]]
    path = _draw_grid(tmp_path / "t.pdf", head)
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        pdf.pages.append(pdf.pages[0])
        pdf.pages[1].Contents = pdf.make_stream(
            b"".join(
                b"BT /F1 12 Tf %d %d Td (%s) Tj ET\n" % (72 + 100 * c, 700 - 20 * r, text.encode())
                for r, row in enumerate(tail) for c, text in enumerate(row) if text
            )
        )
        pdf.save(path)
    plan = await _compiled(path, _structure([_grid(head), _grid(tail, page=1)], pages=2))
    top = f'<table><tr><th>Day</th><th>Rules</th></tr><tr><th scope="row">Monday</th><td>{ends}</td></tr></table>'
    rest = f'<table><tr><td></td><td>{begins}</td></tr><tr><th scope="row">Tuesday</th><td>Closed</td></tr></table>'
    assert (await plan.handle_write_table([0], top))["ok"] and (await plan.handle_write_table([1], rest))["ok"]
    assert plan.handle_update_table(1, continued_from_page_before=True, row_continued_from_page_before=True)["ok"]
    checked = await plan.handle_compile_and_verify()
    assert f"<td>{first} {CONTINUES}</td>" in " ".join(plan.reading(0).split())
    assert f"<td>{CONTINUED} {second}</td>" in re.sub(r"(<(?:p|li)[^>]*>) ", r"\1", plan.reading(1))
    assert checked["visual_fidelity"]["zero_diff"] and not checked["verapdf"]["failed_rules"]

    made = tmp_path / "made.pdf"
    await tag_pdf(path, made, plan.export_clean_plan()[0], [], language="en")
    counts: dict[str, int] = {}

    def count(node) -> None:
        for kid in node.K:
            if isinstance(kid, pikepdf.Dictionary) and "/S" in kid:
                assert kid.P.objgen == node.objgen
                counts[str(kid.S)] = counts.get(str(kid.S), 0) + 1
                count(kid)

    with pikepdf.open(made) as pdf:
        [document] = pdf.Root.StructTreeRoot.K
        [table] = [node for node in document.K if node.S == "/Table"]
        count(table.K[1].K[1])
    assert counts == tags


@pytest.mark.parametrize("own_header", [False, True])
async def test_a_table_in_a_cell_cut_by_a_page_break_is_one_table(tmp_path: Path, own_header: bool) -> None:
    import pikepdf

    head = [["Dates", "Week", "Topic"], ["", "One", "Boats"]]
    tail = [["", "Two", "Docks"], ["Help", "Ask early", ""]]
    path = _draw_grid(tmp_path / "t.pdf", head)
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        pdf.pages.append(pdf.pages[0])
        pdf.pages[1].Contents = pdf.make_stream(
            b"".join(
                b"BT /F1 12 Tf %d %d Td (%s) Tj ET\n" % (72 + 100 * c, 700 - 20 * r, text.encode())
                for r, row in enumerate(tail) for c, text in enumerate(row) if text
            )
        )
        pdf.save(path)
    plan = await _compiled(path, _structure([_grid(head), _grid(tail, page=1)], pages=2))
    began = (
        '<table><tr><th scope="row">Dates</th><td><table><tr><th>Week</th><th>Topic</th></tr>'
        "<tr><td>One</td><td>Boats</td></tr></table></td></tr></table>"
    )
    cell = "th" if own_header else "td"
    rest = (
        f"<table><tr><td></td><td><table><tr><{cell}>Two</{cell}><{cell}>Docks</{cell}></tr></table></td></tr>"
        '<tr><th scope="row">Help</th><td>Ask early</td></tr></table>'
    )
    assert (await plan.handle_write_table([0], began))["ok"]
    assert (await plan.handle_write_table([1], rest))["ok"]
    assert plan.handle_update_table(1, continued_from_page_before=True, row_continued_from_page_before=True)["ok"]
    checked = await plan.handle_compile_and_verify()
    assert not checked["verapdf"]["failed_rules"]
    assert "Boats" in plan.reading(0) and "Docks" not in plan.reading(0)
    heard = [re.sub(r"\s*(<[^>]*>)\s*", r"\1", plan.reading(page)) for page in (0, 1)]
    begun = "<table>" if own_header else "<table continued>"
    assert f"{CONTINUED}{begun}<tr><{cell}>Two</{cell}><{cell}>Docks</{cell}></tr></table></td>" in heard[1]
    goes_on = "" if own_header else CONTINUES
    assert f"<td>One</td><td>Boats</td></tr>{goes_on}</table>{CONTINUES}" in heard[0]
    made = tmp_path / "made.pdf"
    await tag_pdf(path, made, plan.export_clean_plan()[0], [], language="en")
    with pikepdf.open(made) as pdf:
        [document] = pdf.Root.StructTreeRoot.K
        [table] = [node for node in document.K if node.S == "/Table"]
        inner = [kid for kid in table.K[0].K[1].K if kid.get("/S") == "/Table"]
        assert [len(kid.K) for kid in inner] == ([2, 1] if own_header else [3])
        assert all(row.P.objgen == kid.objgen for kid in inner for row in kid.K)


async def test_a_table_in_a_cell_is_joined_as_it_is_written(tmp_path: Path) -> None:
    """The rest of a table inside a cell, and of the row the break cut, are
    written as a page is read, and whatever headers its first row was given."""
    import pikepdf

    head = [["Dates", "Week", "Topic"], ["", "One", "Boats, and"]]
    tail = [["", "", "docks"], ["", "Two", "Ferries"], ["Help", "Ask early", ""]]
    path = _draw_grid(tmp_path / "t.pdf", head)
    with pikepdf.open(path, allow_overwriting_input=True) as pdf, pikepdf.open(
        _draw_grid(tmp_path / "rest.pdf", tail)
    ) as rest:
        pdf.pages.extend(rest.pages)
        pdf.save(path)
    plan = await _compiled(path, _structure([_grid(head), _grid(tail, page=1)], pages=2))
    began = (
        '<table><tr><th scope="row">Dates</th><td><table><tr><th>Week</th><th>Topic</th></tr>'
        "<tr><td>One</td><td>Boats, and</td></tr></table></td></tr></table>"
    )
    rest_of_it = (
        "<table continued><tr continued><td></td><td><table continued><tr continued><td></td><th>docks</th></tr>"
        "<tr><td>Two</td><td>Ferries</td></tr></table></td></tr>"
        '<tr><th scope="row">Help</th><td>Ask early</td></tr></table>'
    )
    assert (await plan.handle_write_table([0], began))["ok"]
    done = await plan.handle_write_table([1], rest_of_it)
    assert done["ok"] and "cells_heard_as_one" in done["joined_to_page_before"]
    checked = await plan.handle_compile_and_verify()
    assert not checked["verapdf"]["failed_rules"] and checked["visual_fidelity"]["zero_diff"]
    assert f"<td>Boats, and {CONTINUES}</td></tr> {CONTINUES}</table>" in plan.reading(0)
    heard = re.sub(r"\s*(<[^>]*>)\s*", r"\1", plan.reading(1))
    assert heard.startswith(
        f"<table continued><tr continued><th></th><td>{CONTINUED}<table continued><tr continued><td></td>"
        f"<td>{CONTINUED}docks</td></tr>"
        "<tr><td>Two</td><td>Ferries</td></tr></table></td></tr>"
    )
    made = tmp_path / "made.pdf"
    await tag_pdf(path, made, plan.export_clean_plan()[0], [], language="en")
    with pikepdf.open(made) as pdf:
        [document] = pdf.Root.StructTreeRoot.K
        [table] = [node for node in document.K if node.S == "/Table"]
        [inner] = [kid for kid in table.K[0].K[1].K if kid.get("/S") == "/Table"]
        assert [len(row.K) for row in inner.K] == [2, 2, 2]
        names = [str(cell.ID) for cell in inner.K[0].K]
        assert [str(name) for cell in inner.K[2].K for name in cell.A.Headers] == names


async def test_blank_rows_to_fill_in_are_heard_on_their_own_page(tmp_path: Path) -> None:
    """A row with no words has nothing in the file to say where it is."""
    import pikepdf

    head, tail = [["Place", "Ranking"], ["", ""]], [["", ""], ["Other", ""]]
    path = _draw_grid(tmp_path / "t.pdf", head)
    with pikepdf.open(path, allow_overwriting_input=True) as pdf, pikepdf.open(
        _draw_grid(tmp_path / "rest.pdf", tail)
    ) as rest:
        pdf.pages.extend(rest.pages)
        pdf.save(path)
    plan = await _compiled(path, _structure([_grid(head), _grid(tail, page=1)], pages=2))
    assert plan.handle_update_table(0, header_rows=1)["ok"]
    assert plan.handle_update_table(1, continued_from_page_before=True)["ok"]
    checked = await plan.handle_compile_and_verify()
    assert not checked["verapdf"]["failed_rules"] and checked["visual_fidelity"]["zero_diff"]
    blank = "<tr><td></td><td></td></tr>"
    first, second = (re.sub(r"\s*(<[^>]*>)\s*", r"\1", plan.reading(page)) for page in (0, 1))
    assert first == f"<table><tr><th>Place</th><th>Ranking</th></tr>{blank}{CONTINUES}</table>"
    assert second == f"<table continued>{blank}<tr><td>Other</td><td></td></tr></table>"


@pytest.mark.parametrize("html", ["<table><tr continued><td>a</td></tr></table>", "<table continued><tr><td>a</td></tr></table>"])
async def test_a_table_said_to_go_on_from_nowhere_is_made_and_the_fixer_told(tmp_path: Path, html: str) -> None:
    path = _draw_grid(tmp_path / "t.pdf", [["a"]])
    plan = await _compiled(path, _structure([_grid([["a"]])]))
    done = await plan.handle_write_table([0], html)
    assert done["ok"] and done["rows"] == 1 and "first page" in done["not_joined"]


async def test_what_was_said_last_of_a_cut_cell_counts_for_all_of_it(tmp_path: Path) -> None:
    """Whoever sees its rest can say it heads nothing, though the row begins
    on another page. An empty part that is only written out says nothing."""
    path, structure = _table_over_two_pages(tmp_path, (True, True))
    plan = await _compiled(path, structure)
    assert plan.handle_update_table(0, header_rows=1, header_cols=1)["ok"]
    assert plan.handle_update_table(1, row_continued_from_page_before=True)["ok"]
    assert plan.handle_update_cells(1, [{"row": 1, "col": 0, "header": "row"}])["ok"]
    await plan.read_back()
    assert "<th>Library" in plan.reading(0)
    assert plan.handle_update_cells(1, [{"row": 0, "col": 0, "header": "none"}])["ok"]
    await plan.read_back()
    assert "<td>Library" in plan.reading(0) and "<th>Studio</th>" in plan.reading(1)
    assert plan.handle_update_cells(0, [{"row": 1, "col": 0, "header": "row"}])["ok"]
    await plan.read_back()
    assert "<th>Library" in plan.reading(0)


def _table_over_two_pages(tmp_path: Path, headed: tuple[bool, bool]) -> tuple[Path, dict[str, Any]]:
    """Opening hours that go on over a page, and whether each page's part has
    the names in its first column as headers."""
    import pikepdf

    parts = [[["Room", "Opens"], ["Library", "9:30"]], [["Lab", "10:45"], ["Studio", "12:15"]]]
    path = _draw_grid(tmp_path / "t.pdf", parts[0])
    with pikepdf.open(path, allow_overwriting_input=True) as pdf, pikepdf.open(
        _draw_grid(tmp_path / "rest.pdf", parts[1])
    ) as rest:
        pdf.pages.extend(rest.pages)
        pdf.save(path)
    tables = [_grid(part, page=page) | {"table_decided": True} for page, part in enumerate(parts)]
    tables[1]["continues"] = True
    for page, table in enumerate(tables):
        for cell in table["cells"]:
            cell["column_header"] = page == 0 and cell["row"] == 0
            cell["row_header"] = headed[page] and cell["col"] == 0 and not cell["column_header"]
            cell["is_header"] = cell["column_header"] or cell["row_header"]
    return path, _structure(tables, pages=2)


async def test_a_table_that_goes_on_has_the_header_column_it_began_with(tmp_path: Path) -> None:
    plan = await _compiled(*_table_over_two_pages(tmp_path, (True, False)))
    assert "<th>Lab</th><td>10:45</td>" in plan.reading(1) and "<th>Studio</th>" in plan.reading(1)
    checked = await plan.handle_compile_and_verify()
    assert not checked["verapdf"]["failed_rules"] and checked["visual_fidelity"]["zero_diff"]

    # A cell told apart from the rest of its column stays so.
    assert plan.handle_update_cells(1, [{"row": 0, "col": 0, "header": "row"}])["ok"]
    assert plan.handle_update_cells(1, [{"row": 1, "col": 0, "header": "none"}])["ok"]
    await plan.read_back()
    assert "<th>Library</th>" in plan.reading(0)
    assert "<th>Lab</th>" in plan.reading(1) and "<td>Studio</td>" in plan.reading(1)


@pytest.mark.parametrize("last", [0, 1])
async def test_what_was_said_last_about_a_header_column_counts_on_every_page(tmp_path: Path, last: int) -> None:
    """The fixers of a table's pages each see one of them, and can disagree."""
    plan = await _compiled(*_table_over_two_pages(tmp_path, (False, False)))
    assert plan.handle_update_table(1 - last, header_cols=0)["ok"]
    assert plan.handle_update_table(last, header_cols=1)["ok"]
    await plan.read_back()
    assert "<th>Library</th>" in plan.reading(0) and "<th>Lab</th>" in plan.reading(1)
    assert "<th>Room</th><th>Opens</th>" in plan.reading(0)

    assert plan.handle_update_table(1 - last, header_cols=0)["ok"]
    await plan.read_back()
    assert "<td>Library</td>" in plan.reading(0) and "<td>Lab</td>" in plan.reading(1)
    assert "<th>Room</th><th>Opens</th>" in plan.reading(0)


@pytest.mark.parametrize("again", ["Room", "Office"])
async def test_a_fixer_that_joins_tables_with_other_headers_is_told(tmp_path: Path, again: str) -> None:
    import pikepdf

    parts = [[["Room", "Opens"], ["Library", "9:30"]], [[again, "Opens"], ["Lab", "10:45"]]]
    path = _draw_grid(tmp_path / "t.pdf", parts[0])
    with pikepdf.open(path, allow_overwriting_input=True) as pdf, pikepdf.open(
        _draw_grid(tmp_path / "rest.pdf", parts[1])
    ) as rest:
        pdf.pages.extend(rest.pages)
        pdf.save(path)
    plan = await _compiled(path, _structure([_grid(part, page=page) for page, part in enumerate(parts)], pages=2))
    assert plan.handle_update_table(0, header_rows=1)["ok"]
    done = plan.handle_update_table(1, header_rows=1, continued_from_page_before=True)
    await plan.read_back()
    heard = "<th>Opens</th>" in plan.reading(1)
    assert heard is (again == "Office")
    if heard:
        told = done["joined_to_page_before"]["header_rows"]
        assert (told["where_the_table_begins"], told["after_the_break"]) == (parts[0][0], parts[1][0])
    else:
        assert "header_rows" not in done["joined_to_page_before"]


async def test_the_headings_in_a_cell_can_be_made_plain_text(tmp_path: Path) -> None:
    """In a cell with other things in it too, which stay as they are."""
    path = _draw_grid(tmp_path / "t.pdf", [["Week", "Topic"], ["One", "Reading list"], ["", "Chapter two"]])
    plan = await _compiled(path, _structure([_grid([["Week", "Topic"], ["One", "Reading list"], ["", "Chapter two"]])]))
    html = (
        "<table><tr><th>Week</th><th>Topic</th></tr>"
        "<tr><th>One</th><td><h3>Reading list</h3><ul><li>Chapter two</li></ul></td></tr></table>"
    )
    assert (await plan.handle_write_table([0], html))["ok"]
    await plan.read_back()
    assert re.search(r"<h\d> ?Reading list</h\d> <ul><li>Chapter two</li></ul>", plan.reading(0))
    assert [heading["text"] for heading in plan.outline()] == ["Reading list"]

    assert plan.handle_update_cells(0, [{"row": 1, "col": 1, "heading": 0}])["ok"]
    checked = await plan.handle_compile_and_verify()
    assert "Reading list" in plan.reading(0) and "<ul><li>Chapter two</li></ul>" in plan.reading(0)
    assert not re.search(r"<h\d>", plan.reading(0)) and not plan.outline()
    assert not checked["verapdf"]["failed_rules"]


async def test_a_header_row_after_a_page_break_is_pointed_out_to_whoever_looks_there(tmp_path: Path) -> None:
    plan = await _compiled(*_table_over_two_pages(tmp_path, (True, True)))
    assert plan.handle_update_table(0, header_rows=1, continues_on_next_page=True)["ok"]
    assert plan.handle_update_table(1, header_rows=0)["ok"] and not plan.second_header_note(1)
    assert plan.handle_update_table(1, header_rows=1)["ok"]
    [shown] = (await plan.page_view(1))[0]
    assert shown["header_rows"]["after_the_break"][0] == "Lab" and "Lab" in plan.second_header_note(1)
    assert not plan.second_header_note(0)


@pytest.mark.parametrize("key_is_table", [False, True])
async def test_a_table_goes_on_past_what_is_printed_at_the_foot_of_its_page(tmp_path: Path, key_is_table: bool) -> None:
    """As a key to it can be, on every page. Whoever joins the parts is told
    that those words are heard after the table now."""
    import pikepdf

    path = _draw_grid(tmp_path / "t.pdf", FEES)
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        pdf.pages.append(pdf.pages[0])
        pdf.pages[0].Contents = pdf.make_stream(
            pdf.pages[0].Contents.read_bytes() + b"BT /F1 12 Tf 72 300 Td (These fees may change.) Tj ET\n"
        )
        pdf.save(path)
    after = _element("paragraph", "These fees may change.", 300)
    if key_is_table:
        cells = [{"row": 0, "col": 0, "text": "These fees may change.", "bbox": after["bbox"]}]
        after = {"type": "table", "page": 0, "bbox": after["bbox"], "num_rows": 1, "num_cols": 1, "cells": cells}
    plan = await _compiled(path, _structure([_grid(FEES), after, _grid(FEES, page=1)], pages=2))
    assert plan.reading(1).startswith("<table>") and CONTINUES not in plan.reading(0)

    done = plan.handle_update_table(2, header_rows=0, continued_from_page_before=True)
    assert done["ok"]
    [between] = done["joined_to_page_before"]["printed_between"]
    assert between["id"] == 1 and between["text"] == "These fees may change."
    checked = await plan.handle_compile_and_verify()
    assert plan.reading(1).startswith("<table continued>") and CONTINUES in plan.reading(0)
    assert not checked["verapdf"]["failed_rules"]
    assert plan.reading(0).index(CONTINUES) < plan.reading(0).index("These fees may change.")
    made = tmp_path / "made.pdf"
    await tag_pdf(path, made, plan.export_clean_plan()[0], [], language="en")
    with pikepdf.open(made) as pdf:
        [document] = pdf.Root.StructTreeRoot.K
        assert [str(node.S) for node in document.K] == ["/Table", "/Table" if key_is_table else "/P"]


@pytest.mark.parametrize("goes_on", ["continued_from_page_before", "continues_on_next_page"])
async def test_a_table_can_be_joined_or_parted_from_either_page(tmp_path: Path, goes_on: str) -> None:
    """Each fixer has one page, and either may be the one to see that the
    draft is wrong about the page break between them."""
    plan = await _compiled(*_table_over_two_pages(tmp_path, (True, True)))
    mine = 1 if goes_on == "continued_from_page_before" else 0
    [table] = plan.serialize_page_elements(mine)
    was = bool(table.get(goes_on))
    for joined in (not was, was):
        done = plan.handle_update_table(mine, **{goes_on: joined})
        assert done["ok"]
        await plan.read_back()
        [table] = plan.serialize_page_elements(mine)
        assert bool(table.get(goes_on)) == joined
        assert (CONTINUES in plan.reading(0)) == joined == plan.reading(1).startswith("<table continued>")

    cut = plan.handle_update_table(mine, **{f"row_{goes_on}": True})
    [sides] = (value for key, value in cut.items() if key.startswith("joined_to_"))
    assert sides["cells_heard_as_one"][0] == "Library + Lab"
    await plan.read_back()
    assert "<tr continued>" in plan.reading(1)
    assert plan.handle_update_table(mine, **{f"row_{goes_on}": False})["ok"]
    await plan.read_back()
    assert plan.reading(1).startswith("<table continued>") and "<tr continued>" not in plan.reading(1)


async def test_what_is_printed_between_two_tables_stays_between_them(tmp_path: Path) -> None:
    """It counted as inside, so both tables had to be written again."""
    lines = [("2023", "31", 700), ("2024", "48", 680), ("Boats are counted in May", "", 650),
             ("2023", "7", 620), ("2024", "9", 600), ("Ferries are not", "", 570)]
    path = _pdf(tmp_path / "two.pdf", [[(a, 12, y) for a, _, y in lines]],
                shapes="".join(f"BT /F1 12 Tf 240 {y} Td ({b}) Tj ET\n" for _, b, y in lines if b))
    words = " ".join(f"{a} {b}".strip() for a, b, _ in lines)
    whole = {"type": "paragraph", "text": words, "page": 0, "bbox": {"l": 70.0, "b": 565.0, "r": 300.0, "t": 715.0}}
    plan = await _compiled(path, _structure([whole]))
    first, second = (
        "<table>" + "".join(f"<tr><td>{a}</td><td>{b}</td></tr>" for a, b, _ in rows) + "</table>"
        for rows in (lines[:2], lines[3:5])
    )
    made = await plan.handle_write_table([0], first + second)
    assert made["ok"], made
    assert [e["text"] for e in made["left_out"]["elements"]] == [lines[2][0], lines[5][0]]
    await plan.read_back()
    spoken = re.sub(r"\s+", "", plan.reading(0))
    assert spoken == re.sub(r"\s+", "", f"{first}{lines[2][0]}{second}{lines[5][0]}")


@pytest.mark.parametrize("dots", ["." * 40, ". " * 20])
async def test_the_rows_of_a_contents_table_can_be_made_its_entries(tmp_path: Path, dots: str) -> None:
    """The dots before a page number are decoration in a table of contents,
    however they are spaced, and stay where they are in other text."""
    words = [["Course policies", "4"], ["Wait... what is due?", "12"]]
    grid = _grid(words)
    grid["bbox"]["r"] = 500.0
    for cell in grid["cells"]:
        cell["bbox"] |= {"r": 400.0} if cell["col"] == 0 else {"l": 410.0, "r": 500.0}
    path = _draw(
        tmp_path / "t.pdf",
        [[(f"{title} {dots}", 80), (page, 420)] for title, page in words] + [[(f"Signed {dots}", 80)]],
    )
    signed = _element("paragraph", f"Signed {dots}", 660)
    plan = await _compiled(path, _structure([grid, signed]))
    done = plan.handle_take_apart_table(0, None, "toc_item", True)
    assert [e["type"] for e in done["elements"]] == ["toc_item", "toc_item"]
    checked = await plan.handle_compile_and_verify()
    spoken = plan.reading(0)
    assert "<contents entry> Course policies 4" in spoken
    assert "<contents entry> Wait... what is due? 12" in spoken
    assert "Signed ." in spoken
    assert not plan.undecided_lines(0) and not checked["verapdf"]["failed_rules"]


async def test_a_contents_entry_set_in_under_another_is_in_a_contents_inside_it(tmp_path: Path) -> None:
    """As the PDF Association's guide has them (4.1.4.1, example A), and in reading
    order even where the file draws the inner entries first."""
    titles = ["Policies 2", "Attendance 3", "Late work 4", "Resources 9", "Library 10"]
    elements = [_element("toc_item", title, 700 - 20 * i) | {"toc_group_ref": "toc-0"} for i, title in enumerate(titles)]
    drawn = [(titles[i], 12, 700 - 20 * i) for i in (1, 2, 4, 0, 3)]
    plan = await _compiled(_pdf(tmp_path / "t.pdf", [drawn]), _structure(elements))
    assert plan.reading(0) == "\n\n".join(f"{CONTENTS_ENTRY} {title}" for title in titles)
    inner = [{"id": i, "level": 2} for i in (1, 2, 4)]
    assert plan.handle_update_elements(inner)["ok"]
    checked = await plan.handle_compile_and_verify()
    assert plan.reading(0) == "\n\n".join(
        f"{'  ' if i in (1, 2, 4) else ''}{CONTENTS_ENTRY} {title}" for i, title in enumerate(titles)
    )
    assert not checked["verapdf"]["failed_rules"]
