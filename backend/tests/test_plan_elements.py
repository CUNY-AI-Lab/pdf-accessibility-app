"""A page's elements are found without a search of them all, and are always the list's own."""

from __future__ import annotations

import copy
from collections.abc import Callable
from typing import Any

import pytest

from app.services.plan_elements import PlanElements


def _elements() -> PlanElements:
    return PlanElements({"name": name, "page": page} for name, page in [("a", 0), ("b", 1), ("c", 0), ("d", 2)])


@pytest.mark.parametrize(
    "change",
    [
        lambda e: e.append({"name": "new", "page": 0}),
        lambda e: e.extend([{"name": "new", "page": 0}, {"name": "newer", "page": 3}]),
        lambda e: e.insert(1, {"name": "new", "page": 0}),
        lambda e: e.pop(0),
        lambda e: e.remove(e[2]),
        lambda e: e.clear(),
        lambda e: e.reverse(),
        lambda e: e.sort(key=lambda elem: elem["name"], reverse=True),
        lambda e: e.__setitem__(0, {"name": "new", "page": 1}),
        lambda e: e.__setitem__(slice(None), [e[2], e[0]]),
        lambda e: e.__setitem__(slice(1, 1), [{"name": "new", "page": 0}]),
        lambda e: e.__delitem__(0),
        lambda e: e.__delitem__(slice(0, 3)),
        lambda e: e.__iadd__([{"name": "new", "page": 0}]),
        lambda e: e.__imul__(2),
    ],
)
def test_a_page_has_what_the_list_has_after_any_change(change: Callable[[PlanElements], Any]) -> None:
    elements = _elements()
    assert [e["name"] for e in elements.on(0)] == ["a", "c"]

    change(elements)

    for page in range(4):
        there = [e for e in elements if e["page"] == page]
        assert len(there) == len(elements.on(page))
        assert all(own is other for own, other in zip(there, elements.on(page), strict=True))


def test_what_is_done_to_an_answer_does_not_change_the_page() -> None:
    elements = _elements()
    elements.on(0).clear()
    assert [e["name"] for e in elements.on(0)] == ["a", "c"]


def test_a_copy_is_a_plain_list_of_its_own() -> None:
    elements = _elements()
    elements.on(0)
    [copied] = copy.deepcopy([elements])
    assert type(copied) is list and copied == elements and copied[0] is not elements[0]
