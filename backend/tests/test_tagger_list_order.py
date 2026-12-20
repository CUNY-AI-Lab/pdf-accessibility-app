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
        ("/L", "One", ("/LI", "Two", ("/L", "Two a", "Two b")), "Three")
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
