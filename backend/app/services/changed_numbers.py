"""The numbers a finished file says that its own text does not have, or that it
no longer says, for a person to check against the page.

The page looks as it did. What changes is what a screen reader says and what is
copied or searched. Most of these are misreadings put right, and only a person
with the page in front of them can tell which are not."""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from difflib import SequenceMatcher
from typing import Any, NamedTuple

from app.pipeline.tagger_ownership import is_replaced
from app.services.model_led_review import spoken_for_review

# Words shown on each side of a number, to find it by.
_AROUND = 5
# One sign for every dash, and one for the slash of a fraction.
_SIGNS = dict.fromkeys(map(ord, "\u2010\u2011\u2012\u2013\u2014\u2212"), "-") | {ord("\u2044"): "/"}
# Digits, the marks between them, and a minus sign before them.
_NUMBER = re.compile(r"-?\d(?:[.,:;/-]?\d)*")


class _Change(NamedTuple):
    was: str
    now: str
    before: str = ""
    after: str = ""


def _plain(text: str) -> str:
    return unicodedata.normalize("NFKC", text).translate(_SIGNS)


def _numbers(text: str) -> list[str]:
    """The numbers in some words, however they are spaced: "31 15" and "3115"
    are the same digits, and only the space between them was lost."""
    return _NUMBER.findall("".join(_plain(text).split()))


def _counted(words: list[str]) -> Counter[str]:
    return Counter(re.findall(r"\d+", _plain(" ".join(words))))


def _stretches(
    was: list[str], now: list[str], before: Sequence[str] = (), after: Sequence[str] = ()
) -> Iterator[_Change]:
    """Each stretch of words that differs, with the words around it."""
    for same, i, j, k, m in SequenceMatcher(None, was, now, autojunk=False).get_opcodes():
        if same != "equal":
            yield _Change(
                " ".join(was[i:j]),
                " ".join(now[k:m]),
                " ".join([*before, *now[:k]][-_AROUND:]),
                " ".join([*now[m:], *after][:_AROUND]),
            )


def _beside(words: list[str], text: list[str]) -> tuple[list[str], list[str]] | None:
    """The words before and after some words of a text, unless it has them more
    than once, or not in one piece."""
    size = len(words)
    at = [i for i in range(len(text) - size + 1) if text[i : i + size] == words]
    return (text[: at[0]], text[at[0] + size :]) if size and len(at) == 1 else None


def _changes_in(owner: dict[str, Any], *, formula: bool) -> Iterator[_Change]:
    """What an element or a table cell says other than its own text.

    The text of an element is what it said when it was last read, with the words
    replaced by then (RemediationPlan._take_in_words). That of a cell stays."""
    text = str(owner.get("text") or "").split()
    replaced = [
        (str(passage["words"]).split(), str(passage.get("spoken") or "").split())
        for passage in owner.get("passages") or []
        if is_replaced(passage)
    ]
    says = str(owner.get("actual_text") or "").split()
    if not says:
        for was, now in replaced:
            around = (None if "row" in owner else _beside(now, text)) or _beside(was, text) or ([], [])
            yield from _stretches(was, now, *around)
        return
    # All of it was given again since.
    for was, now in replaced:
        if around := _beside(now, text):
            text = [*around[0], *was, *around[1]]
        elif not (_counted(says) - _counted(text)) & _counted(was):  # not taken back
            yield _Change(" ".join(was), " ".join(now))
    if not formula:
        yield from _stretches(text, says)
    # A formula is always given in words, and as one piece. Its powers are no
    # longer digits then, so only a number it did not have counts.
    elif _counted(says) - _counted(text):
        yield _Change(" ".join(text), " ".join(says))


def changed_numbers(elements: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every place on the pages where the numbers differ, in reading order.
    Pictures, and words read from one, are left out: the file has no text there
    to differ from."""
    found: Counter[tuple[tuple[str, Any], ...]] = Counter()
    for elem in elements:
        if elem.get("type") in {"artifact", "figure"} or elem.get("drawn_words"):
            continue
        formula = elem.get("type") == "formula"
        for owner in (elem, *(elem.get("cells") or [])):
            for change in _changes_in(owner, formula=formula):
                if _numbers(change.was) == _numbers(change.now):
                    continue
                shown = {key: " ".join(spoken_for_review(said).split()) for key, said in change._asdict().items()}
                where = {"row": owner["row"] + 1, "column": owner.get("col", 0) + 1} if "row" in owner else {}
                found[tuple(({"page": int(elem.get("page", 0)) + 1} | where | shown).items())] += 1
    return [dict(entry) | {"times": times} for entry, times in found.items()]
