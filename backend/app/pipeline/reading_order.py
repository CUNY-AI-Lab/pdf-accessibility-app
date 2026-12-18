"""Conservative page order voting, independent of text and model output.

XY-cut uses displayed, bottom-left-origin boxes. It recursively cuts at
projection whitespace, preferring wide vertical gutters. Wide elements are
masked to find columns and reinserted as horizontal bands (the inexpensive
spanning-element refinement of XY-Cut++); this is not the full XY-Cut++ model.
"""

import math
from collections.abc import Collection, Sequence
from typing import TypeGuard


def _fill_slots(original: list[int], ordered: list[int]) -> list[int]:
    """Elements without evidence keep their Docling slots and relative order."""
    movable = set(ordered)
    replacement = iter(ordered)
    return [next(replacement) if index in movable else index for index in original]


def _gaps(indices: list[int], boxes: dict[int, dict], low: str, high: str) -> list[tuple[float, float]]:
    intervals = sorted((boxes[i][low], boxes[i][high]) for i in indices)
    gaps = []
    end = intervals[0][1]
    for start, stop in intervals[1:]:
        if start > end:
            gaps.append((end, start))
        end = max(end, stop)
    return gaps


def xy_cut_order(boxes: list[dict | None]) -> list[int]:
    """Recursive XY-cut. Missing/degenerate boxes keep their original slots.

    A gutter must be >= 6 points and >= 2% of the region width. Mask boxes
    >= 70% of that width only when the remaining boxes support columns with
    overlapping vertical extents. Spanners divide the columns into bands at
    their vertical centres, so a mid-page heading separates two column runs.
    Overlapping leaves use top-to-bottom, left-to-right order, then source
    index. Cap recursion at 64 for pathological layouts.
    """
    valid = {
        i: box for i, box in enumerate(boxes)
        if isinstance(box, dict)
        and all(isinstance(box.get(k), (int, float)) and math.isfinite(box[k]) for k in "lbrt")
        and box["r"] > box["l"] and box["t"] > box["b"]
    }

    def cut(indices: list[int], depth: int = 0) -> list[int]:
        if len(indices) < 2:
            return indices
        by_position = sorted(indices, key=lambda i: (-valid[i]["t"], valid[i]["l"], i))
        if depth >= 64:
            return by_position
        width = max(valid[i]["r"] for i in indices) - min(valid[i]["l"] for i in indices)
        narrow = [i for i in indices if valid[i]["r"] - valid[i]["l"] < 0.7 * width]
        # First try the unmasked projection, then look behind spanning boxes.
        for candidates in (indices, narrow):
            if len(candidates) < 2:
                continue
            gutters = sorted(_gaps(candidates, valid, "l", "r"), key=lambda g: (-(g[1] - g[0]), g[0]))
            for left, right in gutters:
                if right - left < max(6.0, 0.02 * width):
                    continue
                first = [i for i in indices if valid[i]["r"] <= left]
                second = [i for i in indices if valid[i]["l"] >= right]
                if not first or not second:
                    continue
                if min(max(valid[i]["t"] for i in first), max(valid[i]["t"] for i in second)) <= max(
                    min(valid[i]["b"] for i in first), min(valid[i]["b"] for i in second)
                ):
                    continue
                spanners = [i for i in by_position if i not in first and i not in second]
                if spanners:
                    remaining = first + second
                    ordered = []
                    for span in spanners:
                        middle = (valid[span]["b"] + valid[span]["t"]) / 2
                        above = [i for i in remaining if (valid[i]["b"] + valid[i]["t"]) / 2 > middle]
                        ordered.extend(cut(above, depth + 1))
                        ordered.append(span)
                        above_set = set(above)
                        remaining = [i for i in remaining if i not in above_set]
                    return ordered + cut(remaining, depth + 1)
                return cut(first, depth + 1) + cut(second, depth + 1)
        gaps = _gaps(indices, valid, "b", "t")
        if gaps:
            bottom, top = max(gaps, key=lambda g: (g[1] - g[0], g[1]))
            above = [i for i in indices if valid[i]["b"] >= top]
            below = [i for i in indices if valid[i]["t"] <= bottom]
            return cut(above, depth + 1) + cut(below, depth + 1)
        return by_position

    return _fill_slots(list(range(len(boxes))), cut(list(valid)))


_EDGE = 2.0  # points of slack for touching Docling boxes


def _is_box(box: object) -> TypeGuard[dict]:
    return (
        isinstance(box, dict)
        and all(isinstance(box.get(k), (int, float)) and math.isfinite(box[k]) for k in "lbrt")
        and box["r"] > box["l"] and box["t"] > box["b"]
    )


def _enters(box: dict, left: float, bottom: float, right: float, top: float) -> bool:
    return (
        box["l"] < right - _EDGE and box["r"] > left + _EDGE
        and box["b"] < top - _EDGE and box["t"] > bottom + _EDGE
    )


def place_trailing_block(
    order: list[int], boxes: list[dict | None], obstacles: Sequence[dict | None] = (),
    fixed: Collection[int] = (),
) -> list[int]:
    """Read a block that Docling left at the end of the page in its band.

    Docling links each element to the one above it unless an element of
    another column lies between them. A column whose only link to the
    full-width element below it is cut that way is read after everything
    else on the page. The block is the shortest tail of Docling's order that
    lies wholly above the element read just before it. It moves only when:

    - it sits beside content read earlier, and nothing else on the page,
      artifacts and decorative figures included, enters its rectangle;
    - the first element read after it that shares its columns spans it and
      reaches the content beside it, and nothing lies between the two;
    - at the new position, everything read before it and the block lie above
      everything read after it up to the block, with at least the height of
      the shorter of the two facing elements as white space between them.

    Of such positions, the one with the most white space wins. A block
    holding a fixed element, text Docling continues on another page or in
    another place on this one, stays: that text would move with it.
    """
    valid = {i: box for i, box in enumerate(boxes) if _is_box(box)}
    start, bottom = 0, math.inf
    for k in range(len(order) - 1, 0, -1):
        if order[k] not in valid:
            return order
        bottom = min(bottom, valid[order[k]]["b"])
        if order[k - 1] in valid and valid[order[k - 1]]["t"] <= bottom:
            start = k
            break
    if not start:
        return order
    block = order[start:]
    if any(i in fixed for i in block):
        return order
    left, right = min(valid[i]["l"] for i in block), max(valid[i]["r"] for i in block)
    bottom, top = min(valid[i]["b"] for i in block), max(valid[i]["t"] for i in block)
    first = start
    while first > 0 and order[first - 1] in valid and valid[order[first - 1]]["t"] <= bottom:
        first -= 1
    beside = [
        valid[i] for i in order[:first]
        if i in valid and (valid[i]["r"] <= left or valid[i]["l"] >= right)
        and valid[i]["b"] < top and valid[i]["t"] > bottom
    ]
    span = next(
        (k for k in range(first, start) if valid[order[k]]["l"] < right and valid[order[k]]["r"] > left),
        None,
    )
    if not beside or span is None:
        return order
    spanner = valid[order[span]]
    others = [box for i, box in valid.items() if i not in block and i != order[span]]
    others += [box for box in obstacles if _is_box(box)]
    if not (
        spanner["l"] <= left + _EDGE and spanner["r"] >= right - _EDGE
        and any(spanner["l"] < box["r"] and box["l"] < spanner["r"] for box in beside)
        and not any(
            _enters(box, left, bottom, right, top) or _enters(box, left, spanner["t"], right, bottom)
            for box in others
        )
    ):
        return order
    best: tuple[int, float] | None = None
    for k in range(first, span + 1):
        above = [valid[i] for i in order[:k] + block if i in valid]
        lowest = min(above, key=lambda box: box["b"])
        highest = max((valid[i] for i in order[k:start]), key=lambda box: box["t"])
        gap = lowest["b"] - highest["t"]
        if gap >= min(lowest["t"] - lowest["b"], highest["t"] - highest["b"]) and (best is None or gap >= best[1]):
            best = (k, gap)
    if best is None:
        return order
    return order[:best[0]] + block + order[best[0]:start]


def kendall_tau(first: list[int], second: list[int]) -> float:
    """Tau-a over shared elements (orders have no ties), O(n log n)."""
    ranks = {index: rank for rank, index in enumerate(second)}
    shared = [ranks[index] for index in first if index in ranks]
    if len(shared) < 2:
        return 1.0
    tree = [0] * (len(second) + 1)
    inversions = 0
    for seen, rank in enumerate(shared):
        position, prefix = rank + 1, 0
        while position:
            prefix += tree[position]
            position -= position & -position
        inversions += seen - prefix
        position = rank + 1
        while position < len(tree):
            tree[position] += 1
            position += position & -position
    return 1.0 - 4.0 * inversions / (len(shared) * (len(shared) - 1))


def choose_order(
    boxes: list[dict | None], first_operators: dict[int, tuple[int, int]],
    obstacles: Sequence[dict | None] = (), fixed: Collection[int] = (),
) -> tuple[list[int], dict]:
    """Only replace Docling when drawing and layout independently agree.

    Up to 5 elements, agreement means exact equality. Otherwise tau >= .9
    agrees, tau <= .8 disagrees; the intervening grey zone keeps Docling.
    Require >= 2 elements with both drawn content and valid geometry, and
    apply the same vote to that evidence subset, so fixed slots cannot
    manufacture corroboration on a sparsely drawn page. A kept Docling order
    may still move one trailing block (place_trailing_block), given the
    boxes of everything else on the page and the elements that cannot move.
    """
    docling = list(range(len(boxes)))
    drawing = _fill_slots(docling, sorted(first_operators, key=lambda i: (first_operators[i], i)))
    layout = xy_cut_order(boxes)

    def vote(orders: list[list[int]]) -> tuple[bool, dict]:
        d, p, x = orders
        agreement = {
            "docling_drawing": kendall_tau(d, p),
            "docling_xy_cut": kendall_tau(d, x),
            "drawing_xy_cut": kendall_tau(p, x),
        }
        if len(d) <= 5:
            use_drawing = p == x and d != p and d != x
        else:
            use_drawing = (
                agreement["drawing_xy_cut"] >= 0.9
                and agreement["docling_drawing"] <= 0.8
                and agreement["docling_xy_cut"] <= 0.8
            )
        return use_drawing, agreement

    orders = [docling, drawing, layout]
    use_drawing, agreement = vote(orders)
    evidence = {
        i for i in first_operators
        if boxes[i] is not None and all(
            isinstance(boxes[i].get(k), (int, float)) and math.isfinite(boxes[i][k]) for k in "lbrt"
        ) and boxes[i]["r"] > boxes[i]["l"] and boxes[i]["t"] > boxes[i]["b"]
    }
    evidence_vote, evidence_agreement = vote([[i for i in order if i in evidence] for order in orders])
    use_drawing = use_drawing and len(evidence) >= 2 and evidence_vote
    chosen = drawing if use_drawing else place_trailing_block(docling, boxes, obstacles, fixed)
    return chosen, {
        "order_used": "drawing" if use_drawing else "docling",
        "trailing_block_moved": not use_drawing and chosen != docling,
        "element_count": len(boxes),
        "drawn_element_count": len(first_operators),
        "evidence_element_count": len(evidence),
        "agreement": agreement,
        "evidence_agreement": evidence_agreement,
    }
