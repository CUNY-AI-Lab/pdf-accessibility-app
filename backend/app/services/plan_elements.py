"""The elements of a plan, in order, with each page's kept together."""

from __future__ import annotations

import copy
from collections import defaultdict
from collections.abc import Callable, Iterable
from typing import Any


class PlanElements(list[dict[str, Any]]):
    """A list that finds a page's elements without a search of all of them.

    A long document has thousands of elements, and nearly every question about
    them is about one page. An element never moves to another page, so what is
    on each stands until the list itself changes. Copies are plain lists.
    """

    def __init__(self, elements: Iterable[dict[str, Any]] = ()):
        super().__init__(elements)
        self._pages: dict[int, list[dict[str, Any]]] | None = None

    def on(self, page: int) -> list[dict[str, Any]]:
        """The elements of a page, in the order of the list."""
        if self._pages is None:
            pages: dict[int, list[dict[str, Any]]] = defaultdict(list)
            for elem in self:
                pages[int(elem.get("page", 0))].append(elem)
            self._pages = dict(pages)
        return list(self._pages.get(page, ()))

    def __deepcopy__(self, memo: dict[int, Any]) -> list[dict[str, Any]]:
        return copy.deepcopy(list(self), memo)


def _forgets_pages(name: str) -> Callable[..., Any]:
    change = getattr(list, name)

    def changed(self: PlanElements, *args: Any, **kwargs: Any) -> Any:
        try:
            return change(self, *args, **kwargs)
        finally:
            self._pages = None

    changed.__name__ = name
    return changed


for _name in (
    "__setitem__", "__delitem__", "__iadd__", "__imul__", "append", "extend", "insert", "pop",
    "remove", "clear", "sort", "reverse",
):
    setattr(PlanElements, _name, _forgets_pages(_name))
