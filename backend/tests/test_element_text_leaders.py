"""Which characters of a contents entry lead to its page number."""

import pytest

from app.pipeline.element_text import in_last_leader


@pytest.mark.parametrize(
    ("entry", "heard"),
    [
        ("Course policies........4", "Course policies4"),
        ("Course policies . . . . . 4", "Course policies4"),
        ("Course policies..……………… 4", "Course policies4"),
        ("Course policies ........", "Course policies"),
        ("Wait... what is due? ....... 12", "Wait... what is due?12"),
        ("Course policies 4", "Course policies4"),
        # Two entries run together by mistake: the first keeps its dots.
        ("Hours ..... 3 Course policies ..... 4", "Hours.....3 Course policies4"),
    ],
)
def test_only_the_dots_before_the_page_number_lead_to_it(entry: str, heard: str) -> None:
    words = [list(word) for word in entry.split()]
    leads = iter(in_last_leader(words))
    kept = ["".join(letter for letter in word if not next(leads)) for word in words]
    assert "".join(kept) == heard.replace(" ", "")
