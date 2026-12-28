"""Which characters of a contents entry lead to its page number."""

import pytest

from app.pipeline.element_text import in_leaders


@pytest.mark.parametrize(
    ("entry", "heard"),
    [
        ("Course policies........4", "Course policies4"),
        ("Course policies . . . . . 4", "Course policies4"),
        ("Course policies..……………… 4", "Course policies4"),
        ("Course policies ........", "Course policies"),
        ("Wait... what is due? ....... 12", "Wait... what is due?12"),
        ("Course policies 4", "Course policies4"),
        ("Wait... what is due? 12", "Wait... what is due?12"),
        # A draft can put the next entry's dots in this one, or run two together.
        ("Course policies ..... 4 .......", "Course policies4"),
        ("Hours ..... 3 Course policies ..... 4", "Hours3Course policies4"),
    ],
)
def test_only_dots_that_lead_to_a_page_number_are_left_out(entry: str, heard: str) -> None:
    words = [list(word) for word in entry.split()]
    leads = iter(in_leaders(words))
    kept = ["".join(letter for letter in word if not next(leads)) for word in words]
    assert "".join(kept) == heard.replace(" ", "")
