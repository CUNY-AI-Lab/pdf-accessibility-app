"""Lists and contents follow the order a model decided, not the layout step's groups."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pikepdf
import pytest

from app.pipeline.tagger import tag_pdf


def _line(text: str, y: int, kind: str = "list_item", *, page: int = 0, **more: Any) -> dict[str, Any]:
    box = {"l": 70.0, "b": y - 4.0, "r": 500.0, "t": y + 12.0}
    return {"type": kind, "text": text, "page": page, "bbox": box, **more}


def _in_list(group: str | None, inside: str | None = None) -> dict[str, Any]:
    return {"list_group_ref": group, "parent_list_group_ref": inside}


async def _tagged(tmp_path: Path, decided: list[dict[str, Any]], drawn: list[str]) -> list[Any]:
    """The tags made for elements in a decided order, on pages that draw their
    lines in another. Each tag is its type and what is in it."""
    source, output = tmp_path / "input.pdf", tmp_path / "output.pdf"
    place = {elem["text"]: (elem["page"], round(elem["bbox"]["b"] + 4)) for elem in decided}
    pdf = pikepdf.Pdf.new()
    font = pikepdf.Dictionary(
        Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1, BaseFont=pikepdf.Name.Helvetica,
        Encoding=pikepdf.Name.WinAnsiEncoding,
    )
    for number in range(1 + max(page for page, _ in place.values())):
        page = pdf.add_blank_page(page_size=(612, 792))
        page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))
        page.Contents = pdf.make_stream(
            "".join(
                f"BT /F1 12 Tf 72 {place[text][1]} Td ({text}) Tj ET\n"
                for text in drawn
                if place[text][0] == number
            ).encode()
        )
    pdf.save(source)
    await tag_pdf(source, output, {"title": "Lists", "elements": decided, "plan_decided": True}, [])

    with pikepdf.open(output) as tagged:
        words: dict[tuple[Any, int], str] = {}
        for page in tagged.pages:
            mcid = None
            for operands, operator in pikepdf.parse_content_stream(page):
                if str(operator) == "BDC":
                    mcid = operands[1].get("/MCID")
                elif str(operator) == "Tj" and mcid is not None:
                    words[page.objgen, int(mcid)] = str(operands[0])

        def read(node: Any) -> Any:
            if node.get("/Type") == "/MCR":
                return words[node.Pg.objgen, int(node.MCID)]
            kids = node.K if isinstance(node.K, pikepdf.Array) else [node.K]
            inside = [read(kid) for kid in kids]
            # An entry with nothing but its own words is written as those words.
            if len(inside) == 1 and node.S in ("/LBody", "/LI", "/TOCI"):
                return inside[0]
            return (str(node.S), *inside)

        [document] = tagged.Root.StructTreeRoot.K
        return [read(kid) for kid in document.K]


async def test_a_heading_between_two_lists_divides_them(tmp_path: Path) -> None:
    group = _in_list("#/groups/0")
    decided = [
        _line("Skills", 700, **group),
        _line("Knowledge", 680, **group),
        _line("Badges", 600, "heading", level=1),
        _line("Signal achievement", 560, **group),
        _line("Build community", 540, **group),
    ]
    drawn = ["Build community", "Skills", "Signal achievement", "Knowledge", "Badges"]
    assert await _tagged(tmp_path, decided, drawn) == [
        ("/L", "Skills", "Knowledge"),
        ("/H1", "Badges"),
        ("/L", "Signal achievement", "Build community"),
    ]


async def test_entries_a_model_makes_list_items_are_one_list(tmp_path: Path) -> None:
    decided = [_line("First", 700), _line("Second", 680, **_in_list("#/groups/4")), _line("Third", 660)]
    assert await _tagged(tmp_path, decided, ["Third", "First", "Second"]) == [
        ("/L", "First", "Second", "Third")
    ]


async def test_two_lists_side_by_side_stay_two(tmp_path: Path) -> None:
    decided = [_line("Apples", 700, **_in_list("a")), _line("Boats", 680, **_in_list("b"))]
    assert await _tagged(tmp_path, decided, ["Boats", "Apples"]) == [("/L", "Apples"), ("/L", "Boats")]


@pytest.mark.parametrize("inner_first", [False, True])
async def test_a_list_inside_another_hangs_from_the_entry_before_it(tmp_path: Path, inner_first: bool) -> None:
    outer, inner = _in_list("outer"), _in_list("inner", "outer")
    decided = [
        _line("One", 700, **outer),
        _line("Two", 680, **outer),
        _line("Two a", 660, **inner),
        _line("Two b", 640, **inner),
        _line("Three", 620, **outer),
    ]
    drawn = ["One", "Two", "Three", "Two b", "Two a"]
    assert await _tagged(tmp_path, decided, drawn[::-1] if inner_first else drawn) == [
        ("/L", "One", "Two", ("/L", "Two a", "Two b"), "Three")
    ]


@pytest.mark.parametrize("backwards", [False, True])
@pytest.mark.parametrize(
    ("entries", "lists"),
    [
        ([("A", 1), ("A", 2), ("A", 2), ("A", 1)], [("/L", "1", ("/L", "2", "3"), "4")]),
        # The layout step can take a change of indent for a new list.
        ([("A", 1), ("B", 2), ("C", 1)], [("/L", "1", ("/L", "2"), "3")]),
        ([("A", 1), ("B", 2), ("C", 1), ("C", 1)], [("/L", "1", ("/L", "2"), "3", "4")]),
        ([("A", 1), ("A", 2), ("A", 3), ("A", 1)], [("/L", "1", ("/L", "2", ("/L", "3")), "4")]),
        ([("A", 1), ("B", 1)], [("/L", "1"), ("/L", "2")]),
        ([(None, 1), ("A", 1), (None, 1)], [("/L", "1", "2", "3")]),
        # There is nothing for these to be inside.
        ([("A", 2), ("A", 2)], [("/L", "1", "2")]),
    ],
)
async def test_levels_say_which_list_is_inside_which(
    tmp_path: Path, entries: list[tuple[str | None, int]], lists: list[Any], backwards: bool
) -> None:
    decided = [
        _line(str(number), 720 - 20 * number, list_group_ref=group, list_level=level)
        for number, (group, level) in enumerate(entries, 1)
    ]
    drawn = [elem["text"] for elem in decided]
    assert await _tagged(tmp_path, decided, drawn[::-1] if backwards else drawn) == lists


@pytest.mark.parametrize("backwards", [False, True])
async def test_a_list_inside_another_can_begin_on_the_next_page(tmp_path: Path, backwards: bool) -> None:
    decided = [
        _line("One", 100, list_level=1),
        _line("One a", 700, page=1, list_level=2),
        _line("Two", 680, page=1, list_level=1),
    ]
    drawn = ["One", "One a", "Two"]
    assert await _tagged(tmp_path, decided, drawn[::-1] if backwards else drawn) == [
        ("/L", "One", ("/L", "One a"), "Two")
    ]


@pytest.mark.parametrize("drawn", [[0, 1, 2, 3, 4, 5], [5, 4, 3, 2, 1, 0], [0, 4, 2, 1, 5, 3], [2, 5, 0, 4, 1, 3]])
async def test_lines_are_in_the_entry_they_are_read_after_however_they_are_drawn(
    tmp_path: Path, drawn: list[int]
) -> None:
    decided = [
        _line("1. Address", 700, list_level=1),
        _line("Street", 680, "paragraph", list_level=1),
        _line("a. City", 660, list_level=2),
        _line("Or town", 640, "paragraph", list_level=2),
        _line("In full.", 620, "paragraph", list_level=1),
        _line("2. Phone", 600, list_level=1),
    ]
    assert await _tagged(tmp_path, decided, [decided[number]["text"] for number in drawn]) == [
        (
            "/L",
            (
                "/LBody", "1. Address", ("/P", "Street"),
                ("/L", ("/LBody", "a. City", ("/P", "Or town"))), ("/P", "In full."),
            ),
            "2. Phone",
        )
    ]


async def test_an_entry_goes_on_after_the_page_break_and_its_inner_list(tmp_path: Path) -> None:
    decided = [
        _line("1. Choose", 100, list_level=1),
        _line("a. red", 80, list_level=2),
        _line("Say why.", 700, "paragraph", page=1, list_level=1),
        _line("2. Next", 680, page=1, list_level=1),
    ]
    assert await _tagged(tmp_path, decided, ["1. Choose", "a. red", "2. Next", "Say why."]) == [
        ("/L", ("/LBody", "1. Choose", ("/L", "a. red"), ("/P", "Say why.")), "2. Next")
    ]


async def test_a_list_goes_on_over_the_page_past_the_footer(tmp_path: Path) -> None:
    group = _in_list("#/groups/0")
    decided = [
        _line("One", 100, **group),
        _line("Page footer", 30, "artifact"),
        _line("Two", 700, page=1, **group),
        _line("Three", 680, page=1, **group),
        _line("After", 600, "paragraph", page=1),
    ]
    assert await _tagged(tmp_path, decided, ["One", "Page footer", "After", "Three", "Two"]) == [
        ("/L", "One", "Two", "Three"),
        ("/P", "After"),
    ]


async def test_contents_entries_are_in_the_order_decided(tmp_path: Path) -> None:
    decided = [
        _line("Contents", 700, "toc_caption", toc_group_ref="toc-0"),
        _line("Introduction", 680, "toc_item", toc_group_ref="toc-0"),
        _line("Failure Conditions", 660, "toc_item"),
        _line("Checkpoint 01", 640, "toc_item", toc_group_ref="toc-0"),
    ]
    drawn = ["Checkpoint 01", "Introduction", "Contents", "Failure Conditions"]
    assert await _tagged(tmp_path, decided, drawn) == [
        ("/TOC", ("/Caption", "Contents"), "Introduction", "Failure Conditions", "Checkpoint 01")
    ]
