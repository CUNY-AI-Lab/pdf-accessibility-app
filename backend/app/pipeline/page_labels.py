"""Page labels that match the numbers printed on the pages.

A reader who is told "see page 12" needs the viewer's page 12 to be the page
printed 12. WTPDF 8.12.3 (PDF/UA-2) requires page labels whenever a page's
printed number is not its index plus one, and requires labels that are present
to show the number a reader sees; the Tagged PDF Best Practice Guide 3.7.2
says labels should match the visible page numbers.

The printed numbers are read from the page-number artifacts (running headers
and footers) the structure step found. A number is a page number only where it
belongs to a run: pages whose numbers advance one per page, at a fixed offset
from the page index, in one style (arabic or roman) after one prefix (the "3-"
of "3-12"). A run needs three pages, or two adjacent pages that show no other
number: two pages can agree by chance when each shows several numbers. A year,
a "Page 3 of 38" total or a volume number stays the same from page to page, so
it never forms a run.

Labels never extrapolate a number past the printed ones. Unnumbered pages
between two numbered pages of a run take the run's number. Before a run's
first printed number, the run counts back only to its own number 1, the
convention of a title page counted as page 1 but left unnumbered. Every other
unnumbered page (a repository cover before an offprint's page 18, a back
cover) is labelled as unnumbered matter: one roman sequence, in a case no run
uses, continued across all such pages so that no two share a label. When
every printed number already equals its page's position, no labels are
written: WTPDF requires them only where the two differ, and a viewer's own
numbering then matches the print.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

import pikepdf

_ROMAN_RE = re.compile(r"^m{0,3}(?:cm|cd|d?c{0,3})(?:xc|xl|l?x{0,3})(?:ix|iv|v?i{0,3})$", re.I)
_ROMAN_VALUES = {"i": 1, "v": 5, "x": 10, "l": 50, "c": 100, "d": 500, "m": 1000}
# Letters and digits, joined without spaces by a dash, period or colon: the
# last part is a number candidate and the rest its prefix ("3-", "A.").
_COMPOUND_RE = re.compile(r"(?:[^\W_]+[-‐-―.:])*[^\W_]+")
PAGE_NUMBER_ARTIFACT_TYPES = frozenset({"page_header", "page_footer"})
# Two pages can agree by chance (each page of a two-page spread shows two
# numbers); a sequence needs a third, unless each of two adjacent pages shows
# only its one number.
MIN_RUN_PAGES = 3
# Arabic "/D", lowercase and uppercase roman "/r" "/R", lowercase letters "/a"
# (ISO 32000-1 12.4.2).
DECIMAL, LOWER_ROMAN, UPPER_ROMAN, LOWER_LETTERS = "/D", "/r", "/R", "/a"

Number = tuple[str, str, int]  # prefix, style, value


@dataclass(frozen=True)
class LabelRange:
    """Pages from ``start`` on are labelled ``prefix`` and ``style`` numbers from ``first``."""

    start: int
    style: str
    first: int
    prefix: str = ""


def _roman_value(token: str) -> int:
    values = [_ROMAN_VALUES[c] for c in token.lower()]
    return sum(-v if i + 1 < len(values) and v < values[i + 1] else v for i, v in enumerate(values))


def _to_roman(value: int) -> str:
    out = []
    for amount, symbol in ((1000, "m"), (900, "cm"), (500, "d"), (400, "cd"), (100, "c"), (90, "xc"),
                           (50, "l"), (40, "xl"), (10, "x"), (9, "ix"), (5, "v"), (4, "iv"), (1, "i")):
        while value >= amount:
            out.append(symbol)
            value -= amount
    return "".join(out)


def _number(token: str) -> tuple[str, int] | None:
    if token.isdigit():
        return (DECIMAL, int(token)) if len(token) <= 4 and int(token) > 0 else None
    if token.isascii() and _ROMAN_RE.fullmatch(token) and (token.islower() or token.isupper()):
        return (LOWER_ROMAN if token.islower() else UPPER_ROMAN, _roman_value(token))
    return None


def number_tokens(text: str) -> set[Number]:
    """Every arabic or roman number in ``text`` that could be a page number."""
    found: set[Number] = set()
    for match in _COMPOUND_RE.finditer(text or ""):
        compound = match.group()
        last = re.search(r"[^\W_]+$", compound)
        number = _number(last.group()) if last else None
        if number and last:
            found.add((compound[:last.start()], *number))
    return found


def printed_numbers(elements: list[dict[str, Any]], page_count: int) -> list[set[Number]]:
    """Candidate printed numbers per page, from its page-number artifacts."""
    pages: list[set[Number]] = [set() for _ in range(page_count)]
    for element in elements:
        if element.get("type") != "artifact" or element.get("artifact_type") not in PAGE_NUMBER_ARTIFACT_TYPES:
            continue
        page = element.get("page")
        if isinstance(page, int) and 0 <= page < page_count:
            pages[page] |= number_tokens(str(element.get("text") or ""))
    return pages


def _split(pages: list[int], taken: list[tuple[int, int]]) -> list[list[int]]:
    """Split the free pages of one numbering into runs.

    A run ends where the next page would leave it numbering fewer than half
    the pages it spans (a stray match far away is not part of it), or where a
    run already placed lies between.
    """
    runs: list[list[int]] = []
    for page in pages:
        run = runs[-1] if runs else None
        if (run and (len(run) + 1) * 2 >= page - run[0] + 1
                and not any(run[-1] < first and last < page for first, last in taken)):
            run.append(page)
        else:
            runs.append([page])
    return runs


def _is_run(run: list[int], numbers: list[set[Number]]) -> bool:
    if len(run) >= MIN_RUN_PAGES:
        return True
    return len(run) == 2 and run[1] == run[0] + 1 and all(len(numbers[page]) == 1 for page in run)


def detect_label_ranges(numbers: list[set[Number]]) -> list[LabelRange]:
    """Label ranges that reproduce the printed numbering, or [] with no run.

    A run is pages showing numbers with one prefix and style at one offset
    (number minus page index). The longest run is placed first and claims the
    pages from its first to its last; the next longest run among the pages
    still free is placed next, and so on. A run counts back over the
    unnumbered pages before it only to its number 1, and never past the
    previous run's last numbered page; other unnumbered pages are labelled as
    unnumbered matter.
    """
    support: dict[tuple[str, str, int], list[int]] = {}
    for page, candidates in enumerate(numbers):
        for prefix, style, value in candidates:
            support.setdefault((prefix, style, value - page), []).append(page)
    placed: list[tuple[tuple[str, str, int], list[int]]] = []
    taken: list[tuple[int, int]] = []
    while True:
        best: tuple[tuple[str, str, int], list[int]] | None = None
        for numbering, pages in support.items():
            free = [page for page in pages if not any(first <= page <= last for first, last in taken)]
            for run in _split(free, taken):
                if _is_run(run, numbers) and (best is None or (len(run), -run[0]) > (len(best[1]), -best[1][0])):
                    best = (numbering, run)
        if best is None:
            break
        placed.append(best)
        taken.append((best[1][0], best[1][-1]))
    if not placed:
        return []
    # Each numbering's pages: from its count-back start to its last printed page.
    spans: list[list[Any]] = []  # [start, end, prefix, style, offset]
    for (prefix, style, offset), pages in sorted(placed, key=lambda run: run[1][0]):
        previous_end = spans[-1][1] if spans else -1
        one_at = 1 - offset  # the page that number 1 would fall on
        start = one_at if previous_end < one_at <= pages[0] else pages[0]
        if spans and spans[-1][2:] == [prefix, style, offset]:
            spans[-1][1] = pages[-1]  # the same numbering resumes after a gap
            continue
        spans.append([start, pages[-1], prefix, style, offset])
    used = {span[3] for span in spans}
    unnumbered_style = next(
        (style for style in (LOWER_ROMAN, UPPER_ROMAN) if style not in used), LOWER_LETTERS
    )
    ranges: list[LabelRange] = []
    unnumbered_next, page = 1, 0
    for start, end, prefix, style, offset in spans:
        if page < start:
            ranges.append(LabelRange(page, unnumbered_style, unnumbered_next))
            unnumbered_next += start - page
        ranges.append(LabelRange(start, style, start + offset, prefix))
        page = end + 1
    if page < len(numbers):  # pages after the last printed number
        ranges.append(LabelRange(page, unnumbered_style, unnumbered_next))
    return ranges


def _format(label_range: LabelRange, page: int) -> str:
    value = label_range.first + page - label_range.start
    if label_range.style == DECIMAL:
        number = str(value)
    elif label_range.style == LOWER_LETTERS:
        number = chr(ord("a") + (value - 1) % 26) * ((value - 1) // 26 + 1)
    else:
        number = _to_roman(value)
    return label_range.prefix + (number.upper() if label_range.style == UPPER_ROMAN else number)


def labels_for(ranges: list[LabelRange], page_count: int) -> list[str]:
    """The label of every page under ``ranges``."""
    labels: list[str] = []
    for page in range(page_count):
        current = next((r for r in reversed(ranges) if r.start <= page), None)
        labels.append(str(page + 1) if current is None else _format(current, page))
    return labels


def _shows(label: str, printed: set[Number]) -> bool:
    """Whether a label names one of the numbers printed on its page."""
    shown = {(style, value) for _, style, value in printed}
    return any((style, value) in shown for _, style, value in number_tokens(label))


def apply_page_labels(pdf: pikepdf.Pdf, elements: list[dict[str, Any]]) -> str:
    """Write /PageLabels for printed numbering that differs from index + 1.

    Existing labels stay when every numbered page's label shows its printed
    number. Returns what happened: "written", "kept", "default" (every printed
    number is its page's index plus one) or "none" (no printed numbering).
    """
    page_count = len(pdf.pages)
    numbers = printed_numbers(elements, page_count)
    ranges = detect_label_ranges(numbers)
    if not ranges:
        return "none"
    wanted = labels_for(ranges, page_count)
    numbered = [page for page, printed in enumerate(numbers) if printed and _shows(wanted[page], printed)]
    if "/PageLabels" in pdf.Root:
        try:
            existing = [page.label for page in pdf.pages]
        except Exception:
            existing = []
        if existing and all(_shows(existing[page], numbers[page]) for page in numbered):
            return "kept"
        del pdf.Root["/PageLabels"]
    if all(wanted[page] == str(page + 1) for page in numbered):
        return "default"
    nums = pikepdf.Array()
    for label_range in ranges:
        entry = pikepdf.Dictionary({"/S": pikepdf.Name(label_range.style)})
        if label_range.first != 1:
            entry["/St"] = label_range.first
        if label_range.prefix:
            entry["/P"] = pikepdf.String(label_range.prefix)
        nums.extend([label_range.start, entry])
    pdf.Root["/PageLabels"] = pdf.make_indirect(pikepdf.Dictionary({"/Nums": nums}))
    return "written"
