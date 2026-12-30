from __future__ import annotations

from typing import Any

import pytest

from app.services.changed_numbers import changed_numbers

FEE = "The fee is 450 dollars, not refundable."


def _said_for(text: str, words: str, spoken: str) -> dict[str, Any]:
    replaced = {"words": words, "spoken": spoken, "silent": not spoken, "boxes": []}
    return {"type": "paragraph", "page": 2, "text": text, "passages": [replaced]}


def test_a_changed_number_is_listed_with_its_page_and_the_words_around_it() -> None:
    [change] = changed_numbers([_said_for(FEE, "450", "540")])
    assert (change["page"], change["was"], change["now"], change["times"]) == (3, "450", "540", 1)
    assert change["before"].endswith("fee is") and change["after"].startswith("dollars,")

    # The same where all the words were given again.
    whole = {"type": "paragraph", "page": 2, "text": FEE, "actual_text": FEE.replace("450", "540")}
    assert changed_numbers([whole]) == [change]


@pytest.mark.parametrize(
    ("was", "now"),
    [
        ("450", ""),  # no longer said
        ("|", "1"),
        ("3.18", "318"),
        ("−1", "1"),
        ("1/2", "1/3"),
        ("٤٥", "٥٤"),
    ],
)
def test_numbers_that_differ_are_listed(was: str, now: str) -> None:
    [change] = changed_numbers([_said_for(f"It says {was} here", was, now)])
    assert (change["was"], change["now"]) == (was, now)


@pytest.mark.parametrize(
    ("was", "now"),
    [
        ("teh", "the"),
        ("15:20:3115", "15:20:31 15"),  # only the space between them was lost
        ("311-17", "311–17"),
        ("½", "1/2"),
        ("Room 12", "room 12."),
    ],
)
def test_words_with_the_same_numbers_are_not(was: str, now: str) -> None:
    assert not changed_numbers([_said_for(f"It says {was} here", was, now)])


def test_a_number_changed_before_all_the_words_were_given_again_is_listed() -> None:
    """The text is what was said by then, and the words the file has are in the passages."""
    fee = {**_said_for(FEE, "450", "540"), "text": FEE.replace("450", "540")}
    [change] = changed_numbers([fee | {"actual_text": "The fee is 540 dollars, not refundable at all."}])
    assert (change["was"], change["now"]) == ("450", "540")
    assert not changed_numbers([fee | {"actual_text": FEE}])

    # Also where it stands there twice, so nothing tells which one it was.
    twice = {**_said_for("", "450", "540"), "text": "Once 540 and now 540 too", "actual_text": "Once 540 and now 540 also"}
    [change] = changed_numbers([twice])
    assert (change["was"], change["now"]) == ("450", "540")

    dropped = {**_said_for(FEE, "450", ""), "text": FEE.replace("450 ", "")}
    [change] = changed_numbers([dropped | {"actual_text": "The fee is dollars, not refundable at all."}])
    assert (change["was"], change["now"]) == ("450", "")
    taken_back = changed_numbers([dropped | {"actual_text": FEE}])
    assert not any(change["was"] for change in taken_back)


def test_a_number_in_a_table_is_listed_with_its_cell() -> None:
    cells = [{"row": 0, "col": 0, "text": "Fee"}, {"row": 0, "col": 1, "text": "Bll", "actual_text": "811"}]
    [change] = changed_numbers([{"type": "table", "page": 0, "text": "", "cells": cells}])
    assert (change["row"], change["column"], change["was"], change["now"]) == (1, 2, "Bll", "811")


def test_a_formula_is_listed_only_when_it_says_a_number_it_did_not_have() -> None:
    """It is always given in words, and "squared" is no digit."""
    formula = {"type": "formula", "page": 0, "text": "x2 + y2 = 25"}
    assert not changed_numbers([formula | {"actual_text": "x squared plus y squared equals 25"}])
    [change] = changed_numbers([formula | {"actual_text": "x squared plus y squared equals 52"}])
    assert change["was"] == formula["text"]


def test_the_same_change_all_over_a_page_is_one_entry() -> None:
    page = [{**_said_for("l0 or l0", "l0", "10"), "passages": _said_for("", "l0", "10")["passages"] * 2}]
    [change] = changed_numbers(page)
    assert change["times"] == 2 and not change["before"]


def test_what_has_no_text_in_the_file_is_left_out() -> None:
    silent = _said_for(FEE, "450", "540") | {"type": "artifact"}
    drawn = {"type": "paragraph", "page": 0, "text": "Room 12", "actual_text": "Room 21", "drawn_words": True}
    picture = {"type": "figure", "page": 0, "text": "12", "actual_text": "21"}
    assert not changed_numbers([silent, drawn, picture])
