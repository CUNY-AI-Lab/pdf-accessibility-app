"""Page reading order from layout, independent of text and model output.

``xycut_plus_plus_order`` is XY-Cut++ (Liu, Li and Wei, arXiv:2504.10258),
run through the authors' own code (``app.pipeline.xycut_plus_plus``) on the
element boxes and their types. ``xy_cut_order`` is a plain recursive XY-cut
kept for the drawing-order vote below.

Boxes are in Docling's frame: the page as displayed, origin at the bottom left.
"""

import math

from app.pipeline.xycut_plus_plus import get_layout_ordering

# The layout labels XY-Cut++ reads its shallow semantics from (PP-DocLayout's),
# for each element type the app has. Captions are figure or table titles,
# by their neighbor (see xycut_labels). Types not listed are left out.
XYCUT_LABELS = {
    "paragraph": "text",
    "list_item": "text",
    "heading": "paragraph_title",
    "toc_caption": "paragraph_title",
    "toc_item": "content",
    "toc_item_table": "content",
    "bib_entry": "reference",
    "note": "footnote",
    "code": "algorithm",
    "formula": "formula",
    "figure": "image",
    "table": "table",
    "caption": "figure_title",
}
# How the authors call get_layout_ordering in their DocBench-100 evaluation
# (PaddleXrc utils.single_page_direct_test and test_layout_parsing.py).
XYCUT_TEXT_LABELS = ["text", "formula", "algorithm", "reference", "content", "abstract"]
XYCUT_MIN_GAP_X = 1000
XYCUT_MIN_GAP_Y = 6000
# PaddleX renders a PDF page at zoom 2.0 before layout detection, so the
# code's distances (in pixels) are two to a PDF point.
XYCUT_PIXELS_PER_POINT = 2.0


def _valid_box(box) -> bool:
    return (
        isinstance(box, dict)
        and all(isinstance(box.get(k), (int, float)) and math.isfinite(box[k]) for k in "lbrt")
        and box["r"] > box["l"] and box["t"] > box["b"]
    )


def xycut_labels(types: list[str]) -> list[str | None]:
    """XY-Cut++ labels for one page's element types in Docling's order. A
    caption next to a table is a table title, which the code places above
    its table; any other caption is a figure title."""
    labels: list[str | None] = [XYCUT_LABELS.get(kind) for kind in types]
    for index, kind in enumerate(types):
        if kind == "caption":
            neighbors = types[max(0, index - 1):index] + types[index + 1:index + 2]
            if "table" in neighbors:
                labels[index] = "table_title"
    return labels


def xycut_plus_plus_order(
    boxes: list[dict | None], labels: list[str | None], *, page_height: float | None = None
) -> list[int]:
    """XY-Cut++ order of one page's elements, as indices into ``boxes``.

    Elements without a usable box or label keep their slots. Each box is
    turned into the code's frame (pixels at zoom 2, origin at the top left)
    and rounded to whole pixels. A box under two pixels (one point) wide or
    tall has no usable geometry: no text fits in it, and the code's
    projection segments end one pixel short, so it would lose such a box.
    Overlapping boxes are kept, so every element is placed.
    """
    usable: dict[int, list[int]] = {}
    top = page_height if page_height else max(
        (box["t"] for box in boxes if _valid_box(box)), default=0.0
    )
    left = min((box["l"] for box in boxes if _valid_box(box)), default=0.0)
    shift = min(0.0, left)
    for index, (box, label) in enumerate(zip(boxes, labels, strict=True)):
        if label is None or not _valid_box(box):
            continue
        pixels = [
            round((box["l"] - shift) * XYCUT_PIXELS_PER_POINT),
            round(max(0.0, top - box["t"]) * XYCUT_PIXELS_PER_POINT),
            round((box["r"] - shift) * XYCUT_PIXELS_PER_POINT),
            round(max(0.0, top - box["b"]) * XYCUT_PIXELS_PER_POINT),
        ]
        if pixels[2] - pixels[0] >= 2 and pixels[3] - pixels[1] >= 2:
            usable[index] = pixels
    if len(usable) < 2:
        return list(range(len(boxes)))
    blocks = [
        {
            "block_bbox": list(pixels),
            "block_label": labels[index],
            "block_content": index,
            "seg_start_flag": False,
            "seg_end_flag": False,
        }
        for index, pixels in usable.items()
    ]
    ordered = get_layout_ordering(
        blocks,
        no_mask_labels=list(XYCUT_TEXT_LABELS),
        min_gap_x=XYCUT_MIN_GAP_X,
        min_gap_y=XYCUT_MIN_GAP_Y,
        is_only_x=True,
        remove_overlaps=False,
    )
    order = [block["block_content"] for block in ordered]
    if sorted(order) != sorted(usable):
        raise ValueError("XY-Cut++ did not place every block exactly once")
    return _fill_slots(list(range(len(boxes))), order)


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
    boxes: list[dict | None], first_operators: dict[int, tuple[int, int]]
) -> tuple[list[int], dict]:
    """Only replace Docling when drawing and layout independently agree.

    Up to 5 elements, agreement means exact equality. Otherwise tau >= .9
    agrees, tau <= .8 disagrees; the intervening grey zone keeps Docling.
    Require >= 2 elements with both drawn content and valid geometry, and
    apply the same vote to that evidence subset, so fixed slots cannot
    manufacture corroboration on a sparsely drawn page.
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
    return (drawing if use_drawing else docling), {
        "order_used": "drawing" if use_drawing else "docling",
        "element_count": len(boxes),
        "drawn_element_count": len(first_operators),
        "evidence_element_count": len(evidence),
        "agreement": agreement,
        "evidence_agreement": evidence_agreement,
    }


def page_layout_orders(elements: list) -> dict[int, tuple[list[int], list[int]]]:
    """Each page's readable elements (not artifacts) as indices into
    ``elements``: in the structure's order, and in XY-Cut++ order."""
    pages: dict[int, list[int]] = {}
    for index, element in enumerate(elements):
        if (
            isinstance(element, dict)
            and isinstance(element.get("page"), int)
            and element.get("type") != "artifact"
        ):
            pages.setdefault(element["page"], []).append(index)
    orders: dict[int, tuple[list[int], list[int]]] = {}
    for page, indices in sorted(pages.items()):
        page_elements = [elements[index] for index in indices]
        layout = xycut_plus_plus_order(
            [element.get("bbox") for element in page_elements],
            xycut_labels([str(element.get("type") or "") for element in page_elements]),
        )
        orders[page] = (indices, [indices[position] for position in layout])
    return orders


# Where the pre-tag review records each page it sent to the model, for the
# tagger and the fidelity check. Pages are 1-based, as the model sees them.
READING_ORDER_REVIEW_KEY = "reading_order_review"
# Pages whose order the model decided; the tagger keeps their order.
DECIDED_STATUSES = frozenset({"applied", "confirmed"})

# Text order is compared without figures and tables, as XY-Cut++'s authors
# compare it on OmniDocBench: where those sit has little effect on reading.
NON_TEXT_TYPES = frozenset({"figure", "table"})


def text_order_difference(elements: list, first: list[int], second: list[int]) -> dict:
    """How two orders of one page's elements differ on its text.

    ``moved_chars`` is the text outside the largest set of blocks both orders
    read in the same sequence (a longest common subsequence weighted by each
    block's characters): what one order reads somewhere else.
    """
    text = [index for index in first if elements[index].get("type") not in NON_TEXT_TYPES]
    kept = set(text)
    second_text = [index for index in second if index in kept]
    chars = {index: len(" ".join(str(elements[index].get("text") or "").split())) for index in text}
    rank = {index: position for position, index in enumerate(second_text)}
    best: list[int] = []
    for position, index in enumerate(text):
        earlier = [best[k] for k in range(position) if rank[text[k]] < rank[index]]
        best.append(chars[index] + max(earlier, default=0))
    total = sum(chars.values())
    return {
        "same": text == second_text,
        "text_blocks": len(text),
        "total_chars": total,
        "moved_chars": total - max(best, default=0),
        "kendall_tau": round(kendall_tau(text, second_text), 4),
    }
