"""Compare what a screen reader presents with the reading a PDF's tags intend.

Both sides are a *reading*: a dict with

- ``text``: everything read aloud as page text, in order (figure
  descriptions are not page text and are left out);
- ``headings``: ``[{"level", "text"}]`` in order;
- ``figures``: ``[{"alt"}]``, one per Figure (``alt`` may be empty);
- ``lists``: ``[{"depth", "items": [{"label", "text"}]}]``;
- ``tables``: ``[{"rows", "columns", "cells": [{"row", "column", "text"}]}]``.

The intended reading comes from the tag tree (``screen_reader_check.py``
builds it with ``app/services/structure_text.py``). The presented reading
comes from macOS PDFKit's accessibility tree (``reading_from_pdfkit``) or from
what NVDA said (``reading_from_nvda``). ``compare`` lists the mismatches and
scores each part from 0 to 1:

- ``text``: F1 of the words read (multiset overlap of word tokens);
- ``order``: the share of the words both read that come in the intended
  order (longest common subsequence over the overlap);
- ``headings``: headings presented with the intended text and level, F1;
- ``figures``: share of described Figures whose description is presented;
- ``lists``: share of list items presented as list items, with their label
  when the tags give one;
- ``tables``: share of cells presented in the intended row and column.

The document score is the mean of the parts that apply. This module needs
only the standard library and rapidfuzz, so the Windows NVDA job runs it
without the backend:

    uv run --no-project --with rapidfuzz==3.14.3 python scripts/screen_reader_compare.py \\
        nvda --intended intended.json --transcripts nvda/ --out report.json
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata
from collections import Counter
from pathlib import Path

from rapidfuzz import fuzz
from rapidfuzz.distance import Indel, LCSseq

PARTS = ("text", "order", "headings", "figures", "lists", "tables")
EXAMPLES = 8


# ---------------------------------------------------------------- normalizing


def normalize(text: str | None) -> str:
    """NFKC (ligatures to letters), words hyphenated at a line end joined,
    whitespace collapsed."""
    text = unicodedata.normalize("NFKC", text or "")
    text = re.sub(r"(\w)-\s*\n\s*(\w)", r"\1\2", text)
    return " ".join(text.split())


def words(text: str | None) -> list[str]:
    """Lower-case word tokens; punctuation and symbols are not words."""
    return re.findall(r"\w+", normalize(text).lower())


def _same_text(a: str | None, b: str | None, threshold: float = 90) -> bool:
    a, b = " ".join(words(a)), " ".join(words(b))
    if not a or not b:
        return a == b
    return a == b or fuzz.ratio(a, b) >= threshold


def _f1(correct: int, intended: int, presented: int) -> float | None:
    if intended == 0 and presented == 0:
        return None
    return 2 * correct / (intended + presented)


def _snippet(tokens: list[str], limit: int = 12) -> str:
    text = " ".join(tokens[:limit])
    return text + (" …" if len(tokens) > limit else "")


# ---------------------------------------------------------------- PDFKit tree


def _text_leaves(node: dict, out: list[str]) -> None:
    """Text of the static-text leaves under ``node``, in order. PDFKit gives a
    paragraph as a static text whose children repeat it in runs; the runs are
    the leaves, and the parent's value can be cut short."""
    if node.get("role") == "AXImage":
        return
    kids = [kid for kid in node.get("children", []) if kid.get("role") != "AXImage"]
    if node.get("role") == "AXStaticText" and not any(
        kid.get("role") == "AXStaticText" for kid in kids
    ):
        value = node.get("value")
        if isinstance(value, str) and value.strip():
            out.append(value)
    for kid in kids:
        _text_leaves(kid, out)


def reading_from_pdfkit(tree: dict) -> dict:
    """The reading PDFKit presents, from ``pdfkit_reading.py``'s tree."""
    reading: dict = {"text": [], "headings": [], "figures": [], "lists": [], "tables": []}

    def leaves(node: dict) -> list[str]:
        out: list[str] = []
        _text_leaves(node, out)
        return out

    def walk(node: dict, depth: int) -> None:
        role = node.get("role")
        if role in ("AXScrollBar", "AXButton"):
            return
        if role == "AXImage":
            reading["figures"].append({"alt": node.get("label") or ""})
            return
        if role == "AXHeading":
            text = leaves(node)
            level = node.get("value")
            reading["headings"].append({
                "level": int(level) if isinstance(level, (int, float)) else 0,
                "text": normalize(" ".join(text) or node.get("title")),
            })
            reading["text"].extend(text)
            for kid in node.get("children", []):
                if kid.get("role") == "AXImage":
                    walk(kid, depth)
            return
        if role == "AXList":
            entry = {"depth": depth, "items": []}
            reading["lists"].append(entry)
            for item in node.get("children", []):
                own = {**item, "children": [
                    kid for kid in item.get("children", []) if kid.get("role") != "AXList"
                ]}
                text = leaves(own)
                entry["items"].append({"text": "\n".join(text)})
                reading["text"].extend(text)
                for kid in item.get("children", []):
                    if kid.get("role") in ("AXList", "AXImage"):
                        walk(kid, depth + 1)
            return
        if role == "AXTable":
            cells = []
            for row in node.get("children", []):
                for cell in row.get("children", []) if row.get("role") == "AXRow" else [row]:
                    if cell.get("role") != "AXCell":
                        continue
                    text = leaves(cell)
                    cells.append({
                        "row": cell.get("row", 0),
                        "column": cell.get("column", 0),
                        "text": normalize(" ".join(text)),
                    })
                    reading["text"].extend(text)
            reading["tables"].append({
                "rows": node.get("row_count", 0),
                "columns": node.get("column_count", 0),
                "cells": cells,
            })
            return
        if role == "AXStaticText" and not any(
            kid.get("role") == "AXStaticText" for kid in node.get("children", [])
        ):
            value = node.get("value")
            if isinstance(value, str) and value.strip():
                reading["text"].append(value)
            return
        for kid in node.get("children", []):
            walk(kid, depth)

    walk(tree, 0)
    reading["text"] = "\n".join(reading["text"])
    return reading


# ---------------------------------------------------------------- NVDA speech

# What NVDA adds to page text in browse mode (English speech): roles, states,
# counts and positions. Matched against whole phrases after splitting on commas.
NVDA_HEADING = re.compile(r"^heading(?:\s+level\s+(\d+))?$", re.I)
NVDA_LIST = re.compile(r"^list(?:\s+with\s+(\d+)\s+items?)?$", re.I)
NVDA_TABLE = re.compile(r"^table(?:\s+with\s+(\d+)\s+rows?\s+and\s+(\d+)\s+columns?)?$", re.I)
NVDA_GRAPHIC = re.compile(r"^(?:unlabeled\s+)?graphic$|^image$|^figure$", re.I)
NVDA_NOISE = re.compile(
    r"^(?:link|visited|clickable|out of (?:list|table|figure|block quote|grouping)|"
    r"row\s+\d+|column\s+\d+|row\s+\d+\s+column\s+\d+|level\s+\d+|blank|bullet|"
    r"document|grouping|block quote|figure|article|section|paragraph|"
    r"[\w\s]*\.pdf(?:\s*-.*)?|no next heading|no previous heading|"
    r"browse mode|focus mode|selected|not selected|editable text|read only)$",
    re.I,
)


def _phrases(spoken: list[str]) -> list[str]:
    parts: list[str] = []
    for phrase in spoken:
        parts.extend(part.strip() for part in re.split(r",\s+|\n", phrase) if part.strip())
    return parts


def reading_from_nvda(transcript: dict) -> dict:
    """The reading NVDA presents. ``transcript["lines"]`` is what NVDA said for
    each Down Arrow from the top of the document in browse mode, and
    ``transcript["headings"]`` what it said for each H (next heading)."""
    reading: dict = {"text": [], "headings": [], "figures": [], "lists": [], "tables": []}
    for spoken in transcript.get("lines", []):
        parts = _phrases(spoken if isinstance(spoken, list) else [spoken])
        index = 0
        while index < len(parts):
            part = parts[index]
            if match := NVDA_LIST.match(part):
                if match.group(1):
                    reading["lists"].append({"depth": 0, "count": int(match.group(1)), "items": []})
            elif match := NVDA_TABLE.match(part):
                if match.group(1):
                    reading["tables"].append({
                        "rows": int(match.group(1)), "columns": int(match.group(2)), "cells": [],
                    })
            elif NVDA_GRAPHIC.match(part):
                # NVDA says the description and then "graphic", or "graphic" alone.
                alt = reading["text"].pop() if reading["text"] and index > 0 else ""
                reading["figures"].append({"alt": alt})
            elif NVDA_HEADING.match(part) or NVDA_NOISE.match(part):
                pass
            else:
                reading["text"].append(part)
            index += 1
    for spoken in transcript.get("headings", []):
        parts = _phrases(spoken if isinstance(spoken, list) else [spoken])
        level, text = 0, []
        for part in parts:
            if match := NVDA_HEADING.match(part):
                level = int(match.group(1) or 0)
            elif not NVDA_NOISE.match(part):
                text.append(part)
        if level or text:
            reading["headings"].append({"level": level, "text": normalize(" ".join(text))})
    reading["text"] = "\n".join(reading["text"])
    return reading


# ---------------------------------------------------------------- comparing


def compare_text(intended: str, presented: str) -> dict:
    a, b = words(intended), words(presented)
    common = sum((Counter(a) & Counter(b)).values())
    in_order = LCSseq.similarity(a, b) if a and b else 0
    missing_pool = Counter(a) - Counter(b)
    extra_pool = Counter(b) - Counter(a)
    runs = {"missing": [], "extra": [], "moved": []}
    for op in Indel.opcodes(a, b):
        if op.tag in ("delete", "replace") and op.src_end > op.src_start:
            run = a[op.src_start:op.src_end]
            lost = sum(1 for word in run if missing_pool[word] > 0)
            kind = "missing" if lost * 2 >= len(run) else "moved"
            if kind == "missing" or len(run) >= 3:
                runs[kind].append(_snippet(run))
        if op.tag in ("insert", "replace") and op.dest_end > op.dest_start:
            run = b[op.dest_start:op.dest_end]
            if sum(1 for word in run if extra_pool[word] > 0) * 2 >= len(run):
                runs["extra"].append(_snippet(run))
    recall = common / len(a) if a else None
    precision = common / len(b) if b else None
    return {
        "intended_words": len(a),
        "presented_words": len(b),
        "missing_words": sum(missing_pool.values()),
        "extra_words": sum(extra_pool.values()),
        "moved_words": common - in_order,
        "order_inversions": len(runs["moved"]),
        "recall": recall,
        "precision": precision,
        "text": _f1(common, len(a), len(b)),
        "order": in_order / common if common else (None if not a else 0.0),
        "examples": {kind: found[:EXAMPLES] for kind, found in runs.items() if found},
    }


def compare_headings(intended: list[dict], presented: list[dict]) -> dict:
    used: set[int] = set()
    missing, wrong_level = [], []
    correct = 0
    for heading in intended:
        match = next(
            (index for index, other in enumerate(presented)
             if index not in used and _same_text(heading["text"], other["text"])),
            None,
        )
        if match is None:
            missing.append(f"H{heading['level']} {heading['text'][:80]}")
            continue
        used.add(match)
        if presented[match]["level"] == heading["level"]:
            correct += 1
        else:
            wrong_level.append(
                f"H{heading['level']} presented as level {presented[match]['level']}: "
                f"{heading['text'][:80]}"
            )
    extra = [
        f"level {other['level']} {other['text'][:80]}"
        for index, other in enumerate(presented) if index not in used
    ]
    return {
        "intended": len(intended),
        "presented": len(presented),
        "missing": len(missing),
        "extra": len(extra),
        "level_differs": len(wrong_level),
        "headings": _f1(correct, len(intended), len(presented)),
        "examples": {k: v[:EXAMPLES] for k, v in
                     (("missing", missing), ("extra", extra), ("level_differs", wrong_level)) if v},
    }


def compare_figures(intended: list[dict], presented: list[dict]) -> dict:
    described = [figure for figure in intended if words(figure.get("alt"))]
    labels = [figure.get("alt") or "" for figure in presented]
    used: set[int] = set()
    not_spoken = []
    for figure in described:
        match = next(
            (index for index, label in enumerate(labels)
             if index not in used and _same_text(figure["alt"], label)),
            None,
        )
        if match is None:
            not_spoken.append(normalize(figure["alt"])[:100])
        else:
            used.add(match)
    unlabeled = sum(1 for label in labels if not words(label))
    return {
        "intended": len(intended),
        "described": len(described),
        "presented": len(presented),
        "not_spoken": len(not_spoken),
        "without_description": unlabeled,
        "figures": (len(described) - len(not_spoken)) / len(described) if described else None,
        "examples": {"not_spoken": not_spoken[:EXAMPLES]} if not_spoken else {},
    }


def compare_lists(intended: list[dict], presented: list[dict]) -> dict:
    wanted = [item for entry in intended for item in entry["items"]]
    offered = [item for entry in presented for item in entry.get("items", [])]
    result = {
        "intended_lists": len(intended),
        "presented_lists": len(presented),
        "intended_items": len(wanted),
        "presented_items": len(offered),
    }
    if not offered and any("count" in entry for entry in presented):
        # NVDA announces each list's size; it does not mark items line by line.
        counts = [entry["count"] for entry in presented]
        sizes = [len(entry["items"]) for entry in intended]
        matched = sum((Counter(sizes) & Counter(counts)).values())
        result.update({
            "presented_items": sum(counts),
            "lists_size_differs": len(sizes) - matched,
            "lists": matched / len(sizes) if sizes else None,
        })
        return result
    used: set[int] = set()
    missing, label_lost = [], []
    good = 0
    for item in wanted:
        body = " ".join(words(item["text"]))
        match = next(
            (index for index, other in enumerate(offered) if index not in used and body
             and fuzz.partial_ratio(body, " ".join(words(other["text"]))) >= 90),
            None,
        )
        if match is None:
            missing.append(normalize(item["text"])[:80])
            continue
        used.add(match)
        label = normalize(item.get("label"))
        if label and not normalize(offered[match]["text"]).startswith(label):
            label_lost.append(f"{label!r} before {normalize(item['text'])[:60]}")
        else:
            good += 1
    result.update({
        "items_missing": len(missing),
        "labels_lost": len(label_lost),
        "lists": good / len(wanted) if wanted else None,
        "examples": {k: v[:EXAMPLES] for k, v in
                     (("items_missing", missing), ("labels_lost", label_lost)) if v},
    })
    return result


def compare_tables(intended: list[dict], presented: list[dict]) -> dict:
    used: set[int] = set()
    cells_total = cells_right = 0
    missing, size_differs = [], []
    for table in intended:
        grid = {(cell["row"], cell["column"]): cell["text"] for cell in table["cells"]}
        cells_total += sum(1 for text in grid.values() if words(text))

        def overlap(other: dict) -> int:
            theirs = {(c["row"], c["column"]): c["text"] for c in other.get("cells", [])}
            return sum(1 for key, text in grid.items() if words(text)
                       and _same_text(text, theirs.get(key)))

        candidates = [(overlap(other), index) for index, other in enumerate(presented)
                      if index not in used]
        if not candidates:
            missing.append(f"{table['rows']}x{table['columns']}")
            continue
        best, index = max(candidates, key=lambda pair: (pair[0], -pair[1]))
        other = presented[index]
        if not other.get("cells"):
            # NVDA: only the announced size is compared.
            used.add(index)
            if (other["rows"], other["columns"]) != (table["rows"], table["columns"]):
                size_differs.append(
                    f"{table['rows']}x{table['columns']} presented as "
                    f"{other['rows']}x{other['columns']}"
                )
            else:
                cells_right += sum(1 for text in grid.values() if words(text))
            continue
        if best == 0 and any(words(text) for text in grid.values()):
            missing.append(f"{table['rows']}x{table['columns']}")
            continue
        used.add(index)
        cells_right += best
        if (other["rows"], other["columns"]) != (table["rows"], table["columns"]):
            size_differs.append(
                f"{table['rows']}x{table['columns']} presented as "
                f"{other['rows']}x{other['columns']}"
            )
    return {
        "intended": len(intended),
        "presented": len(presented),
        "missing": len(missing),
        "size_differs": len(size_differs),
        "cells": cells_total,
        "cells_in_place": cells_right,
        "tables": cells_right / cells_total if cells_total else None,
        "examples": {k: v[:EXAMPLES] for k, v in
                     (("missing", missing), ("size_differs", size_differs)) if v},
    }


def compare(intended: dict, presented: dict) -> dict:
    """Mismatches and part scores for one document."""
    parts = {
        "text": compare_text(intended["text"], presented["text"]),
        "headings": compare_headings(intended["headings"], presented["headings"]),
        "figures": compare_figures(intended["figures"], presented["figures"]),
        "lists": compare_lists(intended["lists"], presented["lists"]),
        "tables": compare_tables(intended["tables"], presented["tables"]),
    }
    scores = {
        "text": parts["text"]["text"],
        "order": parts["text"]["order"],
        "headings": parts["headings"]["headings"],
        "figures": parts["figures"]["figures"],
        "lists": parts["lists"]["lists"],
        "tables": parts["tables"]["tables"],
    }
    applicable = [value for value in scores.values() if value is not None]
    return {
        "score": sum(applicable) / len(applicable) if applicable else None,
        "scores": scores,
        **parts,
    }


# ---------------------------------------------------------------- reporting

COUNTS = (
    ("text", "missing_words"),
    ("text", "extra_words"),
    ("text", "moved_words"),
    ("text", "order_inversions"),
    ("headings", "missing"),
    ("headings", "extra"),
    ("headings", "level_differs"),
    ("figures", "not_spoken"),
    ("figures", "without_description"),
    ("lists", "items_missing"),
    ("lists", "labels_lost"),
    ("lists", "lists_size_differs"),
    ("tables", "missing"),
    ("tables", "size_differs"),
)


def summarize(documents: dict[str, dict]) -> dict:
    scored = {name: doc for name, doc in documents.items() if doc.get("score") is not None}
    summary: dict = {
        "documents": len(documents),
        "scored": len(scored),
        "failed": sorted(name for name, doc in documents.items() if "error" in doc),
        "mean_score": (sum(doc["score"] for doc in scored.values()) / len(scored))
        if scored else None,
        "mean_part": {},
        "totals": {},
        "documents_with": {},
    }
    for part in PARTS:
        values = [doc["scores"][part] for doc in scored.values()
                  if doc["scores"][part] is not None]
        summary["mean_part"][part] = {
            "mean": sum(values) / len(values) if values else None, "documents": len(values),
        }
    for part, key in COUNTS:
        values = [doc[part].get(key, 0) for doc in scored.values()]
        summary["totals"][f"{part}.{key}"] = sum(values)
        summary["documents_with"][f"{part}.{key}"] = sum(1 for value in values if value)
    return summary


def _fmt(value: float | None) -> str:
    return "  n/a" if value is None else f"{value:5.3f}"


def print_summary(summary: dict, out=sys.stdout) -> None:
    print(f"documents {summary['documents']}, scored {summary['scored']}, "
          f"failed {len(summary['failed'])}", file=out)
    print(f"mean score {_fmt(summary['mean_score'])}", file=out)
    for part, value in summary["mean_part"].items():
        print(f"  {part:9} {_fmt(value['mean'])} over {value['documents']} documents", file=out)
    for key, total in summary["totals"].items():
        print(f"  {key:28} {total:7} in {summary['documents_with'][key]} documents", file=out)


def print_against(before: dict, after: dict, out=sys.stdout, threshold: float = 0.005) -> None:
    """Per-document score changes and total changes between two reports."""
    names = sorted(set(before["documents"]) & set(after["documents"]))
    changed = []
    for name in names:
        a, b = before["documents"][name].get("score"), after["documents"][name].get("score")
        if a is None or b is None:
            if a != b:
                changed.append((name, a, b))
        elif abs(a - b) >= threshold:
            changed.append((name, a, b))
    print(f"{len(names)} documents in both; {len(changed)} changed score by "
          f"{threshold} or more", file=out)
    for name, a, b in sorted(changed, key=lambda row: (row[2] or 0) - (row[1] or 0)):
        print(f"  {_fmt(a)} -> {_fmt(b)}  {name}", file=out)
    print("totals (before -> after):", file=out)
    for key in after["summary"]["totals"]:
        a = before["summary"]["totals"].get(key, 0)
        b = after["summary"]["totals"][key]
        if a != b:
            print(f"  {key:28} {a:7} -> {b:7}", file=out)


# ---------------------------------------------------------------- NVDA mode


def check_nvda(intended_path: Path, transcripts: Path, baseline_path: Path | None,
               tolerance: float) -> tuple[dict, list[str]]:
    """Compare NVDA transcripts with intended readings; list regressions
    against the baseline's per-document, per-part floors."""
    intended = json.loads(intended_path.read_text())
    baseline = json.loads(baseline_path.read_text()) if baseline_path else {}
    documents: dict[str, dict] = {}
    problems: list[str] = []
    for name, reading in sorted(intended.items()):
        path = transcripts / f"{name}.json"
        if not path.exists():
            documents[name] = {"error": "no NVDA transcript"}
            problems.append(f"{name}: no NVDA transcript")
            continue
        transcript = json.loads(path.read_text())
        presented = reading_from_nvda(transcript)
        documents[name] = compare(reading, presented)
        floors = baseline.get(name, {})
        for part, floor in floors.items():
            value = documents[name]["scores"].get(part)
            if value is None or value < floor - tolerance:
                problems.append(f"{name}: {part} {_fmt(value)} below baseline {floor:.3f}")
    return {"summary": summarize(documents), "documents": documents}, problems


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    nvda = sub.add_parser("nvda", help="compare NVDA transcripts with intended readings")
    nvda.add_argument("--intended", type=Path, required=True)
    nvda.add_argument("--transcripts", type=Path, required=True)
    nvda.add_argument("--baseline", type=Path, help="per-document part floors; fail below them")
    nvda.add_argument("--tolerance", type=float, default=0.02)
    nvda.add_argument("--out", type=Path)
    options = parser.parse_args()
    report, problems = check_nvda(
        options.intended, options.transcripts, options.baseline, options.tolerance
    )
    if options.out:
        options.out.write_text(json.dumps(report, indent=1, ensure_ascii=False))
    print_summary(report["summary"])
    for name, doc in report["documents"].items():
        if "error" not in doc:
            print(f"{_fmt(doc['score'])}  {name}  " + " ".join(
                f"{part}={_fmt(value).strip()}" for part, value in doc["scores"].items()))
    for problem in problems:
        print(f"REGRESSION {problem}")
    sys.exit(1 if problems else 0)


if __name__ == "__main__":
    main()
