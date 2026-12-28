"""Deterministic post-remediation fidelity checks."""

from __future__ import annotations

import logging
import re
import unicodedata
from bisect import bisect_right
from collections import Counter
from collections.abc import Collection
from contextlib import closing, contextmanager
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from io import BytesIO
from pathlib import Path
from typing import Any

import pikepdf
from pdfminer.high_level import extract_text
from PIL import Image
from rapidfuzz.distance import Indel, Levenshtein
from rapidfuzz.fuzz import partial_ratio

from app.pipeline.fonts.unembedded import describe_unembedded_font
from app.pipeline.ocr import FORCED_OCR_PAGES_KEY, REREAD_PAGES_KEY
from app.pipeline.pdf_repair import pdfminer_readable
from app.pipeline.pdfium_text import PdfiumText, pagination_artifact_indices
from app.pipeline.tagger import is_placeholder_alt_text
from app.services.candidate_state import CheckVerdict
from app.services.coverage_geometry import figure_boxes_for_coverage
from app.services.form_fields import extract_widget_fields
from app.services.page_intelligence import (
    collect_grounded_text_candidates,
)
from app.services.pdf_context import parse_verapdf_context_path
from app.services.pdf_inspection import inspection_pdf, inspection_scope
from app.services.pdf_objects import author_text, pdf_integer, pdf_text
from app.services.pdf_operator_context import extract_operator_text_context
from app.services.pdf_preview import render_page_png_bytes
from app.services.release_policy import apply_release_policy
from app.services.semantic_pretag_policy import (
    widget_targets_for_rationalization as _widget_targets_for_rationalization,
)
from app.services.structure_text import _standard_role, screen_reader_coverage_text
from app.services.visual_figure_rationalization import (
    collect_missing_visual_figure_targets as _collect_missing_visual_figure_targets,
)

logger = logging.getLogger(__name__)

FONT_RULE_FRAGMENT = "-7.21."

# Link text quality patterns (1A)
_POOR_LINK_TEXT_EXACT = frozenset(
    {
        "click here",
        "here",
        "link",
        "read more",
        "learn more",
        "more",
        "details",
        "more info",
        "more information",
        "this link",
        "go",
        "click",
        "click this",
        "this",
        "page",
        "website",
        "site",
    }
)
_POOR_LINK_TEXT_RE = re.compile(
    r"^https?://\S+$"  # bare URL
    r"|^.{0,1}$"  # single character or empty
    r"|^[\d\s]+$"  # only digits/whitespace
    r"|^link\s*to\s+https?://",  # "Link to http://..." (our inferred fallback)
    re.IGNORECASE,
)
_GENERATED_LINK_TEXT_RE = re.compile(
    r"^(?:jump|go)\s+to\s+"
    r"(?:destination|bibitem|cite(?:\b|[._:-])|section|subsection|appendix|figure|table|equation|eqn|footnote|endnote|page)\b",
    re.IGNORECASE,
)
# ──────────────────────────────────────────────────────────────────────────────
# Fidelity thresholds
#
# All numeric cutoffs for post-remediation checks live here, grouped by check
# and documented with the rationale behind each value. External code (tests,
# roundtrip_compare) and the rest of this module reference the aliases below
# the dataclass, which read from a single ``FIDELITY_THRESHOLDS`` instance.
# ──────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class FidelityThresholds:
    """Tunable cutoffs for post-remediation fidelity checks.

    When calibrating a value against the CUNY corpus, update both the default
    and the rationale comment so the next person tuning it understands why
    the previous value was chosen.
    """

    # --- Link-text quality ------------------------------------------------
    # Beyond ~160 chars a "link" is almost certainly a prose sentence
    # accidentally tagged as /Link; ~18 words is the matching word budget.
    implausible_link_text_max_chars: int = 160
    implausible_link_text_max_words: int = 18

    # --- Text sampling ----------------------------------------------------
    # 10 pages is the sweet spot: enough signal to catch OCR drift on any
    # document region, few enough that comparing them stays cheap.
    text_sample_max_pages: int = 10
    # Larger samples add noise without improving drift signal.
    text_sample_max_chars: int = 20_000
    # Below 300 chars, similarity ratios are dominated by variance; we
    # skip the drift check rather than report false signals.
    text_sample_min_chars: int = 300
    # Per-page minimum to count a page as "has a text layer" in scanned mode.
    scanned_text_min_chars: int = 40

    # --- Tagged text coverage (whole document and each page) --------------
    # Ordinary coverage gaps are noisy on picture OCR and handwriting.
    # Block only catastrophic losses; all other sub-97% pages are advisory.
    tagged_text_coverage_fail: float = 0.75
    tagged_text_coverage_warn: float = 0.97
    tagged_text_coverage_min_page_words: int = 50
    tagged_text_coverage_min_missing_words: int = 50

    # --- Visual ink sampling (scanned-PDF classifier) --------------------
    # Most scan jobs have a blank cover; sampling the first 3 pages is enough
    # to decide "is there meaningful ink" without the cost of rendering all.
    ocr_visual_sample_max_pages: int = 3
    # Pixel value ≥ 245 treated as paper (not ink). Allows ~4% JPEG noise.
    ocr_visual_nonwhite_threshold: int = 245
    # Below 0.1% ink ratio, the page is effectively blank.
    ocr_visual_min_ink_ratio: float = 0.001

    # --- OCR-document text drift (asymmetric) ----------------------------
    # OCR legitimately expands the text layer by pulling text from images, so
    # we measure containment (original text preserved in output) rather than
    # symmetric similarity. Values are rapidfuzz partial_ratio 0–100.
    # Below 85 means >15% of original text is corrupted or missing — hard fail.
    ocr_containment_fail: float = 85
    # Between 85–92 is a warn: real drift but possibly benign (ligature splits,
    # footnote renumbering); user spot-check is appropriate.
    ocr_containment_warn: float = 92
    # Character-level preservation (1 − Levenshtein/len). 90% is the minimum
    # before we assume the OCR engine corrupted source glyphs.
    ocr_preservation_fail: float = 0.90
    ocr_preservation_warn: float = 0.95
    # Losing >30% of chars overall is a fail even if containment passes
    # (e.g. OCR dropped a whole region that partial_ratio didn't penalize).
    ocr_length_ratio_fail_low: float = 0.70

    # --- OCR-rescue spot-check (retag_input vs. output) ------------------
    # When OCR rescue replaced the original text layer, we also compare
    # against the *pre-rescue* text; weaker thresholds because OCR noise is
    # expected but gross drift still warrants a spot-check task.
    ocr_rescue_similarity_fail: float = 0.82
    ocr_rescue_length_ratio_low: float = 0.70
    ocr_rescue_length_ratio_high: float = 1.45

    # --- Digital-PDF text drift (symmetric) ------------------------------
    # Digital PDFs should preserve the text layer exactly. 0.82 is chosen
    # because footnote markers / ligature splits score ~0.84 on clean Docling
    # output; tightening to 0.85 produced false positives in testing.
    digital_similarity_fail: float = 0.82
    # 0.90 is the warn boundary: visible drift but not catastrophic.
    digital_similarity_warn: float = 0.90
    # Length-ratio fail bounds are wide because Docling reflow legitimately
    # reshuffles whitespace and may drop/add page numbers & headers.
    digital_length_ratio_fail_low: float = 0.70
    digital_length_ratio_fail_high: float = 1.45
    digital_length_ratio_warn_low: float = 0.85
    digital_length_ratio_warn_high: float = 1.20

    # --- Structural fragment sampling ------------------------------------
    # Caps for fragment-based reading-order signal — larger samples add cost
    # without improving order-rate estimates.
    structure_fragment_limit: int = 24
    structure_fragment_min_len: int = 18

    # --- Reading-order metrics -------------------------------------------
    # Below ~8 fragments the order-rate estimate is noisy; we only emit
    # reading-order tasks when we have enough signal to be confident.
    reading_order_min_fragments: int = 8
    # Fraction of fragments found in output below which the structure is broken.
    reading_order_hit_rate_fail: float = 0.40
    # Fraction of those that appear in the correct order below which it's broken.
    reading_order_order_rate_fail: float = 0.55
    reading_order_hit_rate_warn: float = 0.65
    reading_order_order_rate_warn: float = 0.85

    # --- Table risk ------------------------------------------------------
    # Sum of weighted risk reasons above which a table is high-risk. 2.5
    # corresponds to e.g. "multi-level header pattern" (1.0) + "sparse cells"
    # (0.5) + at least one other structural signal.
    table_high_risk_score: float = 2.5

    # --- Grounded-text candidates ----------------------------------------
    grounded_text_target_limit: int = 6


FIDELITY_THRESHOLDS = FidelityThresholds()

# Module-level aliases — kept stable for external imports (tests, other modules).
# New code should reference ``FIDELITY_THRESHOLDS.<attr>`` directly.
IMPLAUSIBLE_LINK_TEXT_MAX_CHARS = FIDELITY_THRESHOLDS.implausible_link_text_max_chars
IMPLAUSIBLE_LINK_TEXT_MAX_WORDS = FIDELITY_THRESHOLDS.implausible_link_text_max_words
TEXT_SAMPLE_MAX_PAGES = FIDELITY_THRESHOLDS.text_sample_max_pages
TEXT_SAMPLE_MAX_CHARS = FIDELITY_THRESHOLDS.text_sample_max_chars
TEXT_SAMPLE_MIN_CHARS = FIDELITY_THRESHOLDS.text_sample_min_chars
SCANNED_TEXT_MIN_CHARS = FIDELITY_THRESHOLDS.scanned_text_min_chars
OCR_VISUAL_SAMPLE_MAX_PAGES = FIDELITY_THRESHOLDS.ocr_visual_sample_max_pages
OCR_VISUAL_NONWHITE_THRESHOLD = FIDELITY_THRESHOLDS.ocr_visual_nonwhite_threshold
OCR_VISUAL_MIN_INK_RATIO = FIDELITY_THRESHOLDS.ocr_visual_min_ink_ratio
STRUCTURE_FRAGMENT_LIMIT = FIDELITY_THRESHOLDS.structure_fragment_limit
STRUCTURE_FRAGMENT_MIN_LEN = FIDELITY_THRESHOLDS.structure_fragment_min_len
GROUNDED_TEXT_TARGET_LIMIT = FIDELITY_THRESHOLDS.grounded_text_target_limit

NORMALIZE_RE = re.compile(r"[^a-z0-9]+")
TABLE_KEYWORDS = ("table", "thead", "tbody", "tfoot", "tr", "th", "td")
FONT_SUBSET_RE = re.compile(r"^[A-Z]{6}\+")
USED_GLYPH_FONT_RE = re.compile(r"usedGlyphs\[\d+\]\(([^ )]+)")
PDFMINER_FONTBBOX_WARNING = "Could not get FontBBox from font descriptor because"


class _PdfMinerFontBBoxFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return PDFMINER_FONTBBOX_WARNING not in record.getMessage()


@contextmanager
def _suppress_pdfminer_fontbbox_warning():
    logger = logging.getLogger("pdfminer.pdffont")
    warning_filter = _PdfMinerFontBBoxFilter()
    logger.addFilter(warning_filter)
    try:
        yield
    finally:
        logger.removeFilter(warning_filter)


def _normalize_text(value: str | None) -> str:
    raw = str(value or "").lower()
    return " ".join(NORMALIZE_RE.sub(" ", raw).split())


def _normalize_dense_text(value: str | None) -> str:
    return _normalize_text(value).replace(" ", "")


def _output_struct_type_counts(pdf_path: Path) -> dict[str, int] | None:
    """Count actual StructElem types in the remediated PDF, when available."""
    try:
        with inspection_pdf(pdf_path) as pdf:
            struct_root = pdf.Root.get("/StructTreeRoot")
            if not isinstance(struct_root, pikepdf.Dictionary):
                return None

            counts: dict[str, int] = {}

            def walk(node: Any) -> None:
                if isinstance(node, pikepdf.Dictionary):
                    struct_type = node.get("/S")
                    if struct_type is not None:
                        normalized = str(struct_type)
                        if normalized.startswith("/"):
                            normalized = normalized[1:]
                        counts[normalized] = counts.get(normalized, 0) + 1
                    kids = node.get("/K")
                    if kids is not None:
                        walk(kids)
                elif isinstance(node, pikepdf.Array):
                    for child in node:
                        walk(child)

            walk(struct_root.get("/K"))
            return counts
    except Exception:
        logger.debug("Could not inspect output structure tree for %s", pdf_path, exc_info=True)
        return None


def _output_figures(pdf_path: Path) -> list[dict[str, Any]]:
    """Each Figure structure element's page and the descriptions a screen
    reader can announce for it: its /Alt and /ActualText, leaving out
    placeholders. Raises if the PDF cannot be read."""
    figures: list[dict[str, Any]] = []
    with inspection_pdf(pdf_path) as pdf:
        struct_root = pdf.Root.get("/StructTreeRoot")
        if not isinstance(struct_root, pikepdf.Dictionary):
            return figures
        page_numbers = {page.obj.objgen: number for number, page in enumerate(pdf.pages, start=1)}
        seen: set[tuple[int, int]] = set()

        def page_of(node: pikepdf.Dictionary) -> int | None:
            pages = [node.get("/Pg")]
            kids = node.get("/K")
            for kid in kids if isinstance(kids, pikepdf.Array) else [kids]:
                if isinstance(kid, pikepdf.Dictionary):
                    pages.append(kid.get("/Pg"))
            for page in pages:
                if isinstance(page, pikepdf.Dictionary) and page.is_indirect:
                    number = page_numbers.get(page.objgen)
                    if number is not None:
                        return number
            return None

        def walk(node: Any) -> None:
            if isinstance(node, pikepdf.Array):
                for child in node:
                    walk(child)
                return
            if not isinstance(node, pikepdf.Dictionary):
                return
            if node.is_indirect:
                if node.objgen in seen:
                    return
                seen.add(node.objgen)
            if node.get("/S") == pikepdf.Name("/Figure"):
                texts = [author_text(node.get(key)) for key in ("/Alt", "/ActualText")]
                figures.append({
                    "page": page_of(node),
                    "descriptions": {t for t in texts if not is_placeholder_alt_text(t)},
                })
            walk(node.get("/K"))

        walk(struct_root.get("/K"))
    return figures


def _output_tables_without_headers(pdf_path: Path) -> list[dict[str, Any]]:
    """Inspect actual table tags, independently of extraction metadata or /Summary."""
    missing: list[dict[str, Any]] = []
    with inspection_pdf(pdf_path) as pdf:
        root = pdf.Root.get("/StructTreeRoot")
        if not isinstance(root, pikepdf.Dictionary):
            return missing
        role_map = root.get("/RoleMap")
        page_numbers = {page.obj.objgen: number for number, page in enumerate(pdf.pages, start=1)}
        seen: set[tuple[int, int]] = set()
        table_index = 0

        def role(node) -> str:
            return _standard_role(node, role_map) if "/S" in node else ""

        def descendants(node, visited=None):
            if visited is None:
                visited = set()
            if isinstance(node, pikepdf.Array):
                for kid in node:
                    yield from descendants(kid, visited)
            elif isinstance(node, pikepdf.Dictionary):
                if node.is_indirect:
                    if node.objgen in visited:
                        raise ValueError("Repeated or cyclic table structure element")
                    visited.add(node.objgen)
                yield node
                yield from descendants(node.get("/K"), visited)

        def walk(node, page: int | None = None) -> None:
            nonlocal table_index
            if isinstance(node, pikepdf.Array):
                for kid in node:
                    walk(kid, page)
                return
            if not isinstance(node, pikepdf.Dictionary):
                return
            if node.is_indirect:
                if node.objgen in seen:
                    raise ValueError("Repeated or cyclic structure element")
                seen.add(node.objgen)
            pg = node.get("/Pg")
            if isinstance(pg, pikepdf.Dictionary):
                page = page_numbers.get(pg.objgen, page)
            if role(node) == "Table":
                table_index += 1
                nodes = list(descendants(node.get("/K")))
                rows = [kid for kid in nodes if role(kid) == "TR"]
                columns = 0
                for row in rows:
                    width = 0
                    for cell in descendants(row.get("/K")):
                        if role(cell) not in {"TH", "TD"}:
                            continue
                        attributes = cell.get("/A")
                        owners = attributes if isinstance(attributes, pikepdf.Array) else [attributes]
                        width += max(
                            (
                                pdf_integer(owner.get("/ColSpan"))
                                for owner in owners
                                if isinstance(owner, pikepdf.Dictionary) and owner.get("/O") == "/Table"
                            ),
                            default=1,
                        )
                    columns = max(columns, width)
                has_headers = any(role(kid) == "TH" for kid in nodes)
                min_rows = 3 if columns == 2 else 2
                if len(rows) >= min_rows and columns >= 2 and not has_headers:
                    if page is None:
                        page = next(
                            (
                                page_numbers[kid.Pg.objgen]
                                for kid in nodes
                                if "/Pg" in kid and kid.Pg.objgen in page_numbers
                            ),
                            None,
                        )
                    missing.append(
                        {
                            "page": page,
                            "table_index": table_index,
                            "rows": len(rows),
                            "columns": columns,
                        }
                    )
            walk(node.get("/K"), page)

        walk(root.get("/K"))
    return missing


def _strip_subset_prefix(value: str | None) -> str:
    raw = str(value or "").strip().lstrip("/")
    if FONT_SUBSET_RE.match(raw):
        return raw.split("+", 1)[1]
    return raw


def _compute_preservation(source: str, output: str) -> float:
    """Compute how well the source text is preserved in the output.

    Uses Levenshtein opcodes to decompose edits into insert/replace/delete.
    Only replacements and deletions count against the score — insertions
    (OCR adding new text) are expected and not penalized.

    Returns a score from 0.0 to 1.0 where 1.0 means perfect preservation.
    """
    if not source:
        return 1.0
    opcodes = Levenshtein.opcodes(source, output)
    damaged_chars = sum(
        src_end - src_start
        for tag, src_start, src_end, _, _ in opcodes
        if tag in ("replace", "delete")
    )
    return 1.0 - (damaged_chars / len(source))


def _extract_pdf_text_sample(path: Path, *left_out: int) -> str:
    """Return the normalized text of a PDF's first pages but those ``left_out``
    (1-based); raises if it cannot be read."""
    with _suppress_pdfminer_fontbbox_warning(), pdfminer_readable(path) as readable:
        text = extract_text(
            str(readable),
            page_numbers=[
                index
                for index in range(TEXT_SAMPLE_MAX_PAGES + len(left_out))
                if index + 1 not in left_out
            ][:TEXT_SAMPLE_MAX_PAGES],
        )
    return _normalize_text(text)[:TEXT_SAMPLE_MAX_CHARS]


def _pdf_text_sample(path: Path, *left_out: int) -> tuple[str, str | None]:
    """Return a PDF's text sample and, when it could not be read, the error.

    An unreadable PDF is reported as an error, never as a PDF with no text.
    """
    try:
        return _extract_pdf_text_sample(path, *left_out), None
    except Exception as exc:
        logger.warning("Could not extract text from %s", Path(path).name, exc_info=True)
        return "", _check_error_text(exc)


def _check_error_text(exc: BaseException) -> str:
    """Describe a check's internal error without the server's file paths."""
    message = re.sub(r"/\S*", "", str(exc)).strip(" :'\"")
    return f"{type(exc).__name__}: {message}" if message else type(exc).__name__


def _meaningful_structure_element_count(structure_json: dict[str, Any]) -> int:
    elements = structure_json.get("elements", [])
    if not isinstance(elements, list):
        return 0

    count = 0
    for element in elements:
        if not isinstance(element, dict):
            continue
        if str(element.get("type") or "") == "artifact":
            continue
        text = _normalize_text(element.get("text"))
        if text or str(element.get("type") or "") in {"figure", "table"}:
            count += 1
    return count


def _sample_visual_ink(path: Path) -> dict[str, Any]:
    try:
        with inspection_pdf(path) as pdf:
            page_total = len(pdf.pages)
    except Exception:
        return {
            "sampled_pages": 0,
            "pages_with_visible_ink": 0,
            "mean_ink_ratio": 0.0,
            "max_ink_ratio": 0.0,
            "visually_blank": None,
        }

    ratios: list[float] = []
    for page_number in range(1, min(page_total, OCR_VISUAL_SAMPLE_MAX_PAGES) + 1):
        try:
            page_png = render_page_png_bytes(path, page_number, dpi=72, max_width=900)
        except Exception:
            continue
        with Image.open(BytesIO(page_png)) as image:
            grayscale = image.convert("L")
            histogram = grayscale.histogram()
        total_pixels = sum(histogram)
        if total_pixels <= 0:
            ratios.append(0.0)
            continue
        nonwhite_pixels = sum(histogram[:OCR_VISUAL_NONWHITE_THRESHOLD])
        ratios.append(nonwhite_pixels / total_pixels)

    pages_with_visible_ink = sum(1 for ratio in ratios if ratio >= OCR_VISUAL_MIN_INK_RATIO)
    mean_ratio = (sum(ratios) / len(ratios)) if ratios else 0.0
    max_ratio = max(ratios, default=0.0)
    return {
        "sampled_pages": len(ratios),
        "pages_with_visible_ink": pages_with_visible_ink,
        "mean_ink_ratio": round(mean_ratio, 4),
        "max_ink_ratio": round(max_ratio, 4),
        "visually_blank": bool(ratios) and pages_with_visible_ink == 0,
    }


def _collect_structural_fragments(structure_json: dict[str, Any]) -> list[str]:
    elements = structure_json.get("elements", [])
    if not isinstance(elements, list):
        return []

    fragments: list[str] = []
    seen: set[str] = set()
    for element in elements:
        if not isinstance(element, dict):
            continue
        page = element.get("page", 0)
        if isinstance(page, int) and page >= TEXT_SAMPLE_MAX_PAGES:
            continue
        elem_type = str(element.get("type") or "")
        if elem_type == "artifact" or elem_type.startswith("toc_"):
            continue
        text = _normalize_text(element.get("text"))
        if len(text) < STRUCTURE_FRAGMENT_MIN_LEN:
            continue
        fragment = text[:120]
        if fragment in seen:
            continue
        seen.add(fragment)
        fragments.append(fragment)
        if len(fragments) >= STRUCTURE_FRAGMENT_LIMIT:
            break
    return fragments


def _table_review_targets(
    structure_json: dict[str, Any], *, limit: int = 3
) -> list[dict[str, Any]]:
    elements = structure_json.get("elements", [])
    if not isinstance(elements, list):
        return []

    targets: list[dict[str, Any]] = []
    for index, element in enumerate(elements):
        if not isinstance(element, dict) or element.get("type") != "table":
            continue
        cells = element.get("cells")
        if not isinstance(cells, list) or not cells:
            continue
        page_raw = element.get("page")
        page = int(page_raw) + 1 if isinstance(page_raw, int) and page_raw >= 0 else None
        if page is None:
            continue
        targets.append(
            {
                "table_review_id": str(element.get("review_id") or f"review-{index}"),
                "page": page,
                "bbox": element.get("bbox") if isinstance(element.get("bbox"), dict) else None,
                "num_rows": int(element.get("num_rows", 0) or 0),
                "num_cols": int(element.get("num_cols", 0) or 0),
            }
        )
        if len(targets) >= limit:
            break
    return targets


def _table_semantics_risk(
    structure_json: dict[str, Any],
    *,
    continued: frozenset[str] = frozenset(),
    checked_pages: Collection[int] = (),
) -> dict[str, Any]:
    """Tables whose review ids are in ``continued`` were tagged as rows of
    the table they continue on the page before, and are judged with it. Those
    on ``checked_pages`` (1-based) were judged from their pictures already."""
    elements = structure_json.get("elements", [])
    if not isinstance(elements, list):
        return {
            "table_count": 0,
            "complex_tables": 0,
            "high_risk_tables": 0,
            "risk_score": 0.0,
            "targets": [],
        }

    targets: list[dict[str, Any]] = []
    complex_tables = 0
    high_risk_tables = 0
    total_risk_score = 0.0

    for index, element in enumerate(elements):
        if not isinstance(element, dict) or element.get("type") != "table":
            continue
        if str(element.get("review_id") or f"review-{index}") in continued:
            continue
        cells = element.get("cells")
        if not isinstance(cells, list) or not cells:
            continue

        page_raw = element.get("page")
        page = int(page_raw) + 1 if isinstance(page_raw, int) and page_raw >= 0 else None
        if page is None or page in checked_pages:
            continue

        num_rows = int(element.get("num_rows", 0) or 0)
        num_cols = int(element.get("num_cols", 0) or 0)
        spans_present = False
        header_rows: set[int] = set()
        row_header_columns: set[int] = set()
        header_cell_count = 0
        nonempty_cells = 0

        for cell in cells:
            if not isinstance(cell, dict):
                continue
            row = cell.get("row")
            col = cell.get("col")
            if bool(cell.get("column_header", False)) and isinstance(row, int):
                header_rows.add(row)
                header_cell_count += 1
            if bool(cell.get("row_header", False)) and isinstance(col, int):
                row_header_columns.add(col)
                header_cell_count += 1
            row_span = (
                int(cell.get("row_span", 1) or 1) if isinstance(cell.get("row_span"), int) else 1
            )
            col_span = (
                int(cell.get("col_span", 1) or 1) if isinstance(cell.get("col_span"), int) else 1
            )
            if row_span > 1 or col_span > 1:
                spans_present = True
            if _normalize_text(cell.get("text")):
                nonempty_cells += 1

        dense_matrix = num_rows >= 8 and num_cols >= 6
        very_dense_matrix = num_rows >= 12 and num_cols >= 8
        weak_header_signal = header_cell_count == 0 or (num_cols >= 4 and len(header_rows) == 0)
        multi_level_headers = len(header_rows) > 1 or len(row_header_columns) > 1
        sparse_text = nonempty_cells < max(4, len(cells) * 0.35)
        llm_confirmed = (
            bool(element.get("table_llm_confirmed", False))
            and (str(element.get("table_llm_confidence") or "").strip() == "high")
            and (
                str(element.get("table_llm_action") or "").strip()
                in {"confirm_current_headers", "set_table_headers"}
            )
        )

        risk_score = 0.0
        reasons: list[str] = []
        if spans_present and not llm_confirmed:
            risk_score += 1.0
            reasons.append("merged cells or spans present")
        if dense_matrix and not llm_confirmed:
            risk_score += 1.0
            reasons.append("large table matrix")
        if very_dense_matrix and not llm_confirmed:
            risk_score += 1.0
            reasons.append("very dense table")
        if weak_header_signal and not llm_confirmed:
            risk_score += 1.5
            reasons.append("weak header signal")
        if multi_level_headers and not llm_confirmed:
            risk_score += 1.0
            reasons.append("multi-level header pattern")
        if sparse_text:
            risk_score += 0.5
            reasons.append("sparse cell text")

        if risk_score <= 0:
            continue

        complex_tables += 1
        if risk_score >= FIDELITY_THRESHOLDS.table_high_risk_score:
            high_risk_tables += 1

        total_risk_score += risk_score
        targets.append(
            {
                "table_review_id": str(element.get("review_id") or f"review-{index}"),
                "page": page,
                "bbox": element.get("bbox") if isinstance(element.get("bbox"), dict) else None,
                "num_rows": num_rows,
                "num_cols": num_cols,
                "risk_score": round(risk_score, 2),
                "risk_reasons": reasons,
                "header_rows": sorted(header_rows),
                "row_header_columns": sorted(row_header_columns),
                "llm_confirmed": llm_confirmed,
                "text_excerpt": _normalize_text(element.get("text"))[:240],
            }
        )

    targets.sort(
        key=lambda item: (
            -float(item.get("risk_score", 0.0)),
            int(item.get("page", 0)),
            str(item.get("table_review_id", "")),
        )
    )
    return {
        "table_count": sum(
            1
            for index, element in enumerate(elements)
            if isinstance(element, dict)
            and element.get("type") == "table"
            and str(element.get("review_id") or f"review-{index}") not in continued
        ),
        "complex_tables": complex_tables,
        "high_risk_tables": high_risk_tables,
        "risk_score": round(total_risk_score, 2),
        "targets": targets,
    }


def _form_semantics_risk(output_pdf: Path) -> dict[str, Any]:
    """Label quality of the output's form fields; raises if they cannot be read."""
    fields = extract_widget_fields(output_pdf)

    targets: list[dict[str, Any]] = []
    missing_labels = 0
    weak_labels = 0
    for field in fields:
        quality = str(field.get("label_quality") or "missing")
        if quality == "missing":
            missing_labels += 1
        elif quality == "weak":
            weak_labels += 1
        else:
            continue
        targets.append(
            {
                "field_review_id": str(field.get("field_review_id") or "").strip(),
                "page": int(field.get("page")) if isinstance(field.get("page"), int) else 1,
                "bbox": field.get("bbox") if isinstance(field.get("bbox"), dict) else None,
                "field_type": str(field.get("field_type") or "").strip(),
                "field_name": _normalize_text(field.get("field_name"))[:240],
                "accessible_name": _normalize_text(field.get("accessible_name"))[:240],
                "label_quality": quality,
            }
        )

    targets.sort(
        key=lambda item: (
            0 if str(item.get("label_quality")) == "missing" else 1,
            int(item.get("page", 0)),
            str(item.get("field_review_id", "")),
        )
    )
    return {
        "field_count": len(fields),
        "missing_labels": missing_labels,
        "weak_labels": weak_labels,
        "targets": targets,
    }


def _longest_nondecreasing_subsequence_len(values: list[int]) -> int:
    tails: list[int] = []
    for value in values:
        idx = bisect_right(tails, value)
        if idx == len(tails):
            tails.append(value)
        else:
            tails[idx] = value
    return len(tails)


def _reading_order_positions(
    fragments: list[str],
    output_text: str,
    *,
    dense: bool,
) -> list[int]:
    if dense:
        search_text = _normalize_dense_text(output_text)
        normalized_fragments = [_normalize_dense_text(fragment) for fragment in fragments]
    else:
        search_text = output_text
        normalized_fragments = fragments

    positions: list[int] = []
    for fragment in normalized_fragments:
        if not fragment:
            continue
        pos = search_text.find(fragment)
        if pos >= 0:
            positions.append(pos)
    return positions


def _reading_order_metrics(fragments: list[str], output_text: str) -> dict[str, float | int | str]:
    exact_positions = _reading_order_positions(fragments, output_text, dense=False)
    dense_positions = _reading_order_positions(fragments, output_text, dense=True)

    positions = exact_positions
    match_mode = "exact"
    if len(dense_positions) > len(exact_positions):
        positions = dense_positions
        match_mode = "dense"
    elif len(dense_positions) == len(exact_positions) and dense_positions:
        exact_ordered = _longest_nondecreasing_subsequence_len(exact_positions)
        dense_ordered = _longest_nondecreasing_subsequence_len(dense_positions)
        if dense_ordered > exact_ordered:
            positions = dense_positions
            match_mode = "dense"

    hits = len(positions)
    hit_rate = hits / max(len(fragments), 1)
    ordered_hits = _longest_nondecreasing_subsequence_len(positions) if positions else 0
    order_rate = ordered_hits / max(hits, 1) if hits else 0.0

    return {
        "fragments_considered": len(fragments),
        "matched_fragments": hits,
        "ordered_fragments": ordered_hits,
        "hit_rate": round(hit_rate, 4),
        "order_rate": round(order_rate, 4),
        "match_mode": match_mode,
    }


def _grounded_text_risk(
    output_pdf: Path,
    structure_json: dict[str, Any],
    ocr_language: str | None = None,
    checked_pages: Collection[int] = (),
) -> dict[str, Any]:
    return collect_grounded_text_candidates(
        output_pdf,
        structure_json,
        target_limit=GROUNDED_TEXT_TARGET_LIMIT,
        ocr_language=ocr_language,
        checked_pages=checked_pages,
    )


def _is_poor_link_text(text: str) -> bool:
    """Return True if *text* is a known non-descriptive link label."""
    normalised = text.strip().lower()
    if normalised in _POOR_LINK_TEXT_EXACT:
        return True
    return bool(_POOR_LINK_TEXT_RE.match(normalised))


def _is_implausible_link_text(text: str) -> bool:
    """Return True when /Contents looks like paragraph spill rather than anchor text."""
    normalized = " ".join(str(text or "").split()).strip()
    if not normalized:
        return False
    words = [word for word in normalized.split(" ") if word]
    if len(normalized) > IMPLAUSIBLE_LINK_TEXT_MAX_CHARS:
        return True
    if len(words) > IMPLAUSIBLE_LINK_TEXT_MAX_WORDS:
        return True
    if re.search(r"[.!?]\s+[A-Z]", normalized):
        return True
    return False


def _canonical_named_destination(value) -> str | None:
    if value is None:
        return None
    try:
        resolved = value.get_object()
    except Exception:
        resolved = value
    if isinstance(resolved, (pikepdf.Array, pikepdf.Dictionary)):
        return None
    try:
        text = str(resolved).strip()
    except Exception:
        return None
    if not text or text == "None":
        return None
    return text[1:] if text.startswith("/") else text


def _iter_name_tree_entries(node) -> list[tuple[str, Any]]:
    entries: list[tuple[str, Any]] = []
    if not isinstance(node, pikepdf.Dictionary):
        return entries

    names = node.get("/Names")
    if isinstance(names, pikepdf.Array):
        for index in range(0, len(names) - 1, 2):
            key = _canonical_named_destination(names[index])
            if key:
                entries.append((key, names[index + 1]))

    kids = node.get("/Kids")
    if isinstance(kids, pikepdf.Array):
        for kid in kids:
            try:
                entries.extend(_iter_name_tree_entries(kid))
            except Exception:
                continue

    return entries


def _is_generated_link_contents(text: str, *, uri: str = "", has_dest: bool = False) -> bool:
    normalized = " ".join(text.strip().split())
    lowered = normalized.lower()
    if not normalized:
        return False
    if lowered == "link":
        return True
    if _GENERATED_LINK_TEXT_RE.match(lowered):
        return True
    if lowered.startswith("jump to destination ") or lowered.startswith("go to destination "):
        return True
    if has_dest and (
        lowered == "link to destination" or lowered.startswith("link to destination ")
    ):
        return True
    if uri and lowered == f"link to {uri.lower()}":
        return True
    if uri and lowered == "link to external destination":
        return True
    return False


def _check_link_text_quality(output_pdf: Path) -> list[dict[str, Any]]:
    """Scan output PDF for links whose /Contents text is non-descriptive.

    Raises if the PDF or a link annotation cannot be read.
    """
    poor_links: list[dict[str, Any]] = []
    with inspection_pdf(output_pdf) as pdf:
        for page_idx, page in enumerate(pdf.pages, start=1):
            annots = page.get("/Annots")
            if not isinstance(annots, pikepdf.Array):
                continue
            for annotation in annots:
                if not isinstance(annotation, pikepdf.Dictionary):
                    continue
                subtype = annotation.get("/Subtype")
                if subtype != pikepdf.Name("/Link"):
                    continue
                contents = pdf_text(annotation.get("/Contents")).strip()
                uri = ""
                action = annotation.get("/A")
                if action is not None and hasattr(action, "get"):
                    uri = pdf_text(action.get("/URI")).strip()
                has_dest = annotation.get("/Dest") is not None or (
                    action is not None
                    and hasattr(action, "get")
                    and pdf_text(action.get("/S")) == "/GoTo"
                )
                if _is_generated_link_contents(contents, uri=uri, has_dest=has_dest):
                    continue
                if (
                    not contents
                    or _is_poor_link_text(contents)
                    or _is_implausible_link_text(contents)
                ):
                    poor_links.append(
                        {
                            "page": page_idx,
                            "text": contents or "(empty)",
                            "uri": uri,
                            "reason": (
                                "implausibly_long_or_sentence_like"
                                if contents and _is_implausible_link_text(contents)
                                else "non_descriptive"
                            ),
                        }
                    )
    return poor_links


def _check_internal_link_destinations(output_pdf: Path) -> list[dict[str, Any]]:
    """Find internal links whose destinations do not resolve.

    Raises if the PDF or a link annotation cannot be read.
    """
    broken: list[dict[str, Any]] = []
    with inspection_pdf(output_pdf) as pdf:
        named_dests: set[str] = set()
        dests = pdf.Root.get("/Dests")
        if isinstance(dests, pikepdf.Dictionary):
            for key in dests.keys():
                canonical = _canonical_named_destination(key)
                if canonical:
                    named_dests.add(canonical)
        names = pdf.Root.get("/Names")
        if isinstance(names, pikepdf.Dictionary):
            dest_tree = names.get("/Dests")
            if isinstance(dest_tree, pikepdf.Dictionary):
                for key, _ in _iter_name_tree_entries(dest_tree):
                    named_dests.add(key)

        for page_idx, page in enumerate(pdf.pages, start=1):
            annots = page.get("/Annots")
            if not isinstance(annots, pikepdf.Array):
                continue
            for annotation in annots:
                if not isinstance(annotation, pikepdf.Dictionary):
                    continue
                subtype = annotation.get("/Subtype")
                if subtype != pikepdf.Name("/Link"):
                    continue
                # Check /Dest
                dest = annotation.get("/Dest")
                if dest is not None:
                    dest_name = _canonical_named_destination(dest)
                    if dest_name is not None:
                        if dest_name not in named_dests:
                            broken.append(
                                {
                                    "page": page_idx,
                                    "dest": dest_name,
                                    "reason": "Named destination not found",
                                }
                            )
                        continue
                    if isinstance(dest, pikepdf.Array) and len(dest) >= 1:
                        # Direct page reference — verify page object exists
                        continue  # Direct references are generally valid
                # Check /A GoTo action
                action = annotation.get("/A")
                if action is not None and hasattr(action, "get"):
                    action_type = pdf_text(action.get("/S"))
                    if action_type == "/GoTo":
                        goto_dest = action.get("/D")
                        dest_name = _canonical_named_destination(goto_dest)
                        if dest_name is not None:
                            if dest_name not in named_dests:
                                broken.append(
                                    {
                                        "page": page_idx,
                                        "dest": dest_name,
                                        "reason": "GoTo destination not found",
                                    }
                                )
                        elif isinstance(goto_dest, pikepdf.Array) and len(goto_dest) >= 1:
                            # Direct page ref in array — try to resolve
                            try:
                                page_ref = goto_dest[0]
                                if isinstance(page_ref, pikepdf.Object) and hasattr(
                                    page_ref, "objgen"
                                ):
                                    # Verify the referenced object exists
                                    _ = page_ref.get("/Type")
                            except Exception:
                                broken.append(
                                    {
                                        "page": page_idx,
                                        "dest": str(goto_dest),
                                        "reason": "GoTo page reference unresolvable",
                                    }
                                )
    return broken


def _severity_rank(severity: str) -> int:
    return {"high": 3, "medium": 2, "low": 1}.get(severity, 0)


def _task_for_violation(violation: dict[str, Any]) -> tuple[str, str, str]:
    category = str(violation.get("category") or "").strip().lower()
    rule_id = str(violation.get("rule_id") or "")
    description = str(violation.get("description") or "").lower()

    if (
        rule_id == "ISO 14289-1:2014-7.18.1-3"
        or "form field" in description
        or "widget annotation" in description
        or "widget annotations" in description
    ):
        return (
            "form_semantics",
            "Verify form field labels",
            "Some form fields still need human follow-up for accessible labeling.",
        )
    if category == "fonts" or FONT_RULE_FRAGMENT in rule_id:
        return (
            "font_text_fidelity",
            "Verify font-to-text mapping",
            "Remaining font and Unicode errors can change what assistive technology reads.",
        )
    if (
        category == "figures"
        or rule_id.startswith("ISO 14289-1:2014-7.3-")
        or "figure tag" in description
        or "replacement text" in description
        or "alternate text" in description
    ):
        return (
            "alt_text",
            "Verify figure descriptions",
            "Some figure descriptions still need a human spot-check for accuracy.",
        )
    if category in {"annotations", "links"}:
        return (
            "annotation_description",
            "Verify annotations and link descriptions",
            "Annotations or links still need human review for accessible naming and structure.",
        )
    if category == "tables" or any(keyword in description for keyword in TABLE_KEYWORDS):
        return (
            "table_semantics",
            "Verify table semantics",
            "Table structure still needs structural follow-up for headers and reading order.",
        )
    return (
        "reading_order",
        "Verify reading order and structure",
        "Remaining structural issues may affect the document reading experience.",
    )


def _rule_id_from_summary(summary: dict[str, Any]) -> str:
    specification = str(summary.get("specification") or "").strip()
    clause = str(summary.get("clause") or "").strip()
    test_number = str(summary.get("testNumber") or "").strip()
    if not specification or not clause or not test_number:
        return ""
    return f"{specification}-{clause}-{test_number}"


def _iter_verapdf_rule_summaries(raw_validation_report: dict[str, Any] | None):
    report_root = (
        raw_validation_report.get("report", {}) if isinstance(raw_validation_report, dict) else {}
    )
    jobs = report_root.get("jobs", []) if isinstance(report_root, dict) else []
    for job in jobs:
        if not isinstance(job, dict):
            continue
        validation_raw = job.get("validationResult", {})
        validation_entries = (
            validation_raw if isinstance(validation_raw, list) else [validation_raw]
        )
        for validation in validation_entries:
            if not isinstance(validation, dict):
                continue
            details = validation.get("details", {})
            if not isinstance(details, dict):
                continue
            rule_summaries = details.get("ruleSummaries", [])
            if not isinstance(rule_summaries, list):
                continue
            for summary in rule_summaries:
                if isinstance(summary, dict):
                    yield summary


def _extract_font_review_targets(
    raw_validation_report: dict[str, Any] | None,
    font_rule_ids: set[str],
    *,
    output_pdf: Path | None = None,
) -> tuple[list[dict[str, Any]], list[int], list[str]]:
    grouped: dict[tuple[str, int | None, str, int | None], dict[str, Any]] = {}
    pages_seen: set[int] = set()
    fonts_seen: set[str] = set()

    for summary in _iter_verapdf_rule_summaries(raw_validation_report):
        rule_id = _rule_id_from_summary(summary)
        if not rule_id or rule_id not in font_rule_ids:
            continue

        checks = summary.get("checks", [])
        if not isinstance(checks, list):
            continue

        for check in checks:
            if not isinstance(check, dict):
                continue
            if str(check.get("status") or "").lower() != "failed":
                continue

            context = str(check.get("context") or "").strip()
            parsed_context = parse_verapdf_context_path(context)
            page_number = parsed_context.get("page_number")
            if not isinstance(page_number, int):
                page_number = None
            font_match = USED_GLYPH_FONT_RE.search(context)
            font_name = _strip_subset_prefix(font_match.group(1)) if font_match else ""
            content_stream_index = parsed_context.get("page_content_stream_index")
            if not isinstance(content_stream_index, int):
                content_stream_index = None
            operator_index = parsed_context.get("operator_index")
            if not isinstance(operator_index, int):
                operator_index = None
            key = (rule_id, page_number, font_name, operator_index)
            entry = grouped.setdefault(
                key,
                {
                    "rule_id": rule_id,
                    "page": page_number,
                    "font": font_name,
                    "content_stream_index": content_stream_index,
                    "operator_index": operator_index,
                    "context_path": context,
                    "count": 0,
                    "sample_context": context[:240],
                },
            )
            entry["count"] += 1
            if page_number is not None:
                pages_seen.add(page_number)
            if font_name:
                fonts_seen.add(font_name)

    if output_pdf is not None and output_pdf.exists():
        for entry in grouped.values():
            context_path = str(entry.get("context_path") or "").strip()
            if not context_path:
                continue
            try:
                context_info = extract_operator_text_context(
                    pdf_path=output_pdf,
                    context_path=context_path,
                )
            except Exception:
                continue
            if isinstance(context_info, dict):
                entry.update(context_info)

    targets = sorted(
        grouped.values(),
        key=lambda item: (
            item["page"] if isinstance(item.get("page"), int) else 10**9,
            item["operator_index"] if isinstance(item.get("operator_index"), int) else 10**9,
            -int(item.get("count", 0) or 0),
            str(item.get("font") or "").lower(),
            str(item.get("rule_id") or ""),
        ),
    )
    return targets[:12], sorted(pages_seen), sorted(fonts_seen)


@dataclass(frozen=True)
class _FidelityInputs:
    """Inputs and shared samples used by the ordered fidelity checks."""

    input_pdf: Path
    output_pdf: Path
    structure_json: dict[str, Any]
    alt_entries: list[dict[str, Any]]
    validation_report: dict[str, Any]
    raw_validation_report: dict[str, Any] | None
    classification: str | None
    output_struct_counts: dict[str, int] | None
    unresolved_errors: list[dict[str, Any]]
    remaining_form_validation_errors: int
    using_alternate_source: bool
    source_text: str
    source_text_error: str | None
    output_text: str
    output_text_error: str | None
    # Its text before any corrected words took the place of others in it, to
    # tell what tagging kept of the source's.
    kept_text: str
    original_source_text: str
    has_text_layer: bool
    meaningful_structure_elements: int
    figure_captions: dict[int, str]
    figure_pages: dict[int, int]
    figure_targets: list[dict[str, Any]]
    figure_count: int
    tagged_figure_count: int
    decorative_figure_count: int
    covered_figure_count: int
    # Figures tagged as the text they show (see tagger_figure_text).
    figures_read_as_text: frozenset[int]
    table_count: int
    tagged_table_count: int
    # Review ids of tables tagged as rows of the table before (see tagger_table_structure).
    continued_tables: frozenset[str]
    # The job's Tesseract language spec, for OCR of block crops.
    ocr_language: str | None = None


@dataclass
class _FidelityCollector:
    """Accumulate checks and merge tasks without changing their stable ordering."""

    tagged_text_sample: str = ""
    checks: list[dict[str, Any]] = dataclass_field(default_factory=list)
    tasks_by_key: dict[str, dict[str, Any]] = dataclass_field(default_factory=dict)

    def add_task(
        self,
        key: str,
        *,
        task_type: str,
        title: str,
        detail: str,
        severity: str = "medium",
        blocking: bool = True,
        source: str = "fidelity",
        metadata: dict[str, Any] | None = None,
    ) -> None:
        existing = self.tasks_by_key.get(key)
        if existing is None:
            self.tasks_by_key[key] = {
                "task_type": task_type,
                "title": title,
                "detail": detail,
                "severity": severity,
                "blocking": blocking,
                "status": "pending_review",
                "source": source,
                "metadata": metadata or {},
            }
            return

        if blocking and not existing["blocking"]:
            existing["blocking"] = True
        if _severity_rank(severity) > _severity_rank(str(existing.get("severity"))):
            existing["severity"] = severity
        if metadata:
            existing.setdefault("metadata", {}).update(metadata)

    def add_check_error(self, check: str, title: str, error: str) -> None:
        # A gate check that could not run is not a pass: record the error and
        # hold the document for a person.
        self.checks.append(
            {
                "check": check,
                "status": "error",
                "message": f"The check could not run: {error}",
                "metrics": {"error": error},
            }
        )
        self.add_task(
            f"review:check_error:{check}",
            task_type="content_fidelity",
            title=title,
            detail=(
                "An automatic check could not read the remediated PDF, so its result is unknown. "
                "Check this part of the document by hand before distribution."
            ),
            severity="high",
            blocking=True,
            metadata={"check": check, "error": error},
        )

    def result(self) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        tasks = sorted(
            self.tasks_by_key.values(),
            key=lambda task: (
                0 if task["blocking"] else 1,
                -_severity_rank(str(task.get("severity"))),
                str(task.get("task_type")),
            ),
        )
        blocking_tasks = [task for task in tasks if task["blocking"]]
        advisory_tasks = [task for task in tasks if not task["blocking"]]

        for check in self.checks:
            CheckVerdict(check["status"])
        report = {
            "passed": len(blocking_tasks) == 0,
            "summary": {
                "blocking_tasks": len(blocking_tasks),
                "advisory_tasks": len(advisory_tasks),
                "total_tasks": len(tasks),
            },
            "checks": self.checks,
        }
        return report, tasks


def _build_fidelity_inputs(
    *,
    input_pdf: Path,
    output_pdf: Path,
    comparison_source_pdf: Path | None = None,
    text_as_tagged: str | None = None,
    structure_json: dict[str, Any],
    alt_entries: list[dict[str, Any]],
    validation_report: dict[str, Any],
    raw_validation_report: dict[str, Any] | None = None,
    tagging_metrics: dict[str, Any],
    classification: str | None,
    ocr_language: str | None = None,
) -> _FidelityInputs:
    output_struct_counts = _output_struct_type_counts(output_pdf)

    violations = validation_report.get("violations", [])
    unresolved_errors = [
        violation
        for violation in violations
        if isinstance(violation, dict) and str(violation.get("severity")) == "error"
    ]

    remaining_form_validation_errors = sum(
        int(violation.get("count", 1) or 1)
        for violation in unresolved_errors
        if _task_for_violation(violation)[0] == "form_semantics"
    )

    comparison_pdf = comparison_source_pdf or input_pdf
    using_alternate_source = comparison_pdf != input_pdf
    # Pages with their misread OCR text replaced have none to compare.
    reread = structure_json.get(REREAD_PAGES_KEY) or []
    source_text, source_text_error = _pdf_text_sample(comparison_pdf, *reread)
    output_text, output_text_error = _pdf_text_sample(output_pdf)
    if text_as_tagged is None:
        text_as_tagged = _pdf_text_sample(output_pdf, *reread)[0] if reread else output_text
    original_source_text = (
        _pdf_text_sample(input_pdf, *reread)[0] if using_alternate_source else source_text
    )
    # Every class but a scan without a text layer keeps its source text.
    has_text_layer = classification != "scanned"
    meaningful_structure_elements = _meaningful_structure_element_count(structure_json)

    elements = structure_json.get("elements", [])
    figure_captions: dict[int, str] = {}
    figure_pages: dict[int, int] = {}
    figure_targets: list[dict[str, Any]] = []
    table_count = 0
    continued_tables = frozenset(
        str(item["table_review_id"])
        for item in tagging_metrics.get("tables_joined") or []
        if isinstance(item, dict) and item.get("table_review_id")
    )
    if isinstance(elements, list):
        for index, element in enumerate(elements):
            if not isinstance(element, dict):
                continue
            if element.get("type") == "figure" and isinstance(element.get("figure_index"), int):
                figure_index = element["figure_index"]
                figure_captions[figure_index] = _normalize_text(element.get("caption"))
                page_raw = element.get("page")
                if isinstance(page_raw, int) and page_raw >= 0:
                    figure_pages[figure_index] = page_raw + 1
                target = {
                    "figure_index": figure_index,
                    "page": page_raw + 1 if isinstance(page_raw, int) and page_raw >= 0 else None,
                }
                bbox = element.get("bbox")
                if isinstance(bbox, dict):
                    target["bbox"] = bbox
                review_id = element.get("review_id")
                if isinstance(review_id, str) and review_id.strip():
                    target["figure_review_id"] = review_id.strip()
                caption = str(element.get("caption") or element.get("text") or "").strip()
                if caption:
                    target["caption"] = caption[:240]
                figure_targets.append(target)
            elif element.get("type") == "table" and (
                str(element.get("review_id") or f"review-{index}") not in continued_tables
            ):
                table_count += 1

    figure_count = len(figure_captions)
    tagged_figures_raw = tagging_metrics.get("figures_tagged", 0)
    decorative_figures_raw = tagging_metrics.get("decorative_figures_artifacted", 0)
    tagged_figure_count = (
        tagged_figures_raw if isinstance(tagged_figures_raw, int) and tagged_figures_raw >= 0 else 0
    )
    if output_struct_counts is not None:
        tagged_figure_count = max(0, output_struct_counts.get("Figure", 0))
    decorative_figure_count = (
        decorative_figures_raw
        if isinstance(decorative_figures_raw, int) and decorative_figures_raw >= 0
        else 0
    )
    covered_figure_count = min(figure_count, tagged_figure_count + decorative_figure_count)
    tagged_tables = tagging_metrics.get("tables_tagged", 0)
    tagged_table_count = (
        tagged_tables if isinstance(tagged_tables, int) and tagged_tables >= 0 else 0
    )
    if output_struct_counts is not None:
        tagged_table_count = max(0, output_struct_counts.get("Table", 0))
    return _FidelityInputs(
        input_pdf=input_pdf,
        output_pdf=output_pdf,
        structure_json=structure_json,
        alt_entries=alt_entries,
        validation_report=validation_report,
        raw_validation_report=raw_validation_report,
        classification=classification,
        output_struct_counts=output_struct_counts,
        unresolved_errors=unresolved_errors,
        remaining_form_validation_errors=remaining_form_validation_errors,
        using_alternate_source=using_alternate_source,
        source_text=source_text,
        source_text_error=source_text_error,
        output_text=output_text,
        output_text_error=output_text_error,
        kept_text=text_as_tagged,
        original_source_text=original_source_text,
        has_text_layer=has_text_layer,
        meaningful_structure_elements=meaningful_structure_elements,
        figure_captions=figure_captions,
        figure_pages=figure_pages,
        figure_targets=figure_targets,
        figure_count=figure_count,
        tagged_figure_count=tagged_figure_count,
        decorative_figure_count=decorative_figure_count,
        covered_figure_count=covered_figure_count,
        figures_read_as_text=frozenset(tagging_metrics.get("figures_read_as_text") or []),
        table_count=table_count,
        tagged_table_count=tagged_table_count,
        continued_tables=continued_tables,
        ocr_language=ocr_language,
    )


def _unembedded_fonts(inputs: _FidelityInputs) -> list[dict[str, Any]]:
    """Fonts the output shows text in without a program (see fonts.unembedded)."""
    fonts = inputs.validation_report.get("unembedded_fonts")
    return [font for font in fonts if isinstance(font, dict)] if isinstance(fonts, list) else []


def _font_pages(fonts: list[dict[str, Any]]) -> list[int]:
    return sorted({
        page for font in fonts for page in font.get("pages") or [] if isinstance(page, int)
    })


def _check_compliance(inputs: _FidelityInputs, out: _FidelityCollector) -> None:
    if inputs.unresolved_errors:
        out.checks.append(
            {
                "check": "compliance",
                "status": "fail",
                "message": f"{len(inputs.unresolved_errors)} validation rule(s) still require remediation.",
                "metrics": {
                    "remaining_rules": len(inputs.unresolved_errors),
                    "remaining_errors": inputs.validation_report.get("summary", {}).get(
                        "errors", 0
                    ),
                },
            }
        )
        grouped: dict[str, dict[str, Any]] = {}
        for violation in inputs.unresolved_errors:
            task_type, title, detail = _task_for_violation(violation)
            key = f"review:{task_type}"
            entry = grouped.setdefault(
                key,
                {
                    "task_type": task_type,
                    "title": title,
                    "detail": detail,
                    "count": 0,
                    "rules": [],
                },
            )
            count = violation.get("count", 1)
            entry["count"] += count if isinstance(count, int) and count > 0 else 1
            rule_id = str(violation.get("rule_id") or "").strip()
            if rule_id and rule_id not in entry["rules"]:
                entry["rules"].append(rule_id)

        unembedded = _unembedded_fonts(inputs)
        for key, entry in grouped.items():
            title = entry["title"]
            detail = f"{entry['detail']} Remaining occurrences: {entry['count']}."
            metadata: dict[str, Any] = {"rules": entry["rules"], "count": entry["count"]}
            if entry["task_type"] == "font_text_fidelity" and unembedded:
                # No font lane embedded a program for these fonts, so the
                # source document has to supply one.
                title = "Embed fonts in the source PDF"
                fonts = "; ".join(describe_unembedded_font(font) for font in unembedded)
                detail = (
                    f"This font is not embedded in the PDF: {fonts}. Embed it in the source "
                    "PDF, then upload the PDF again. "
                    if len(unembedded) == 1
                    else f"These fonts are not embedded in the PDF: {fonts}. Embed them in the "
                    "source PDF, then upload the PDF again. "
                ) + f"Remaining font errors: {entry['count']}."
                metadata["unembedded_fonts"] = unembedded
                metadata["pages_to_check"] = _font_pages(unembedded)
            out.add_task(
                key,
                task_type=entry["task_type"],
                title=title,
                detail=detail,
                severity="high",
                blocking=True,
                source="validation",
                metadata=metadata,
            )
    else:
        out.checks.append(
            {
                "check": "compliance",
                "status": "pass",
                "message": "No remaining validation errors.",
                "metrics": {"remaining_rules": 0, "remaining_errors": 0},
            }
        )


def _check_ocr_coverage(inputs: _FidelityInputs, out: _FidelityCollector) -> None:
    if inputs.classification == "scanned":
        ocr_metrics = _sample_visual_ink(inputs.input_pdf)
        has_meaningful_ocr_text = len(inputs.output_text) >= SCANNED_TEXT_MIN_CHARS
        has_meaningful_structure = inputs.meaningful_structure_elements > 0
        sampled_pages = int(ocr_metrics.get("sampled_pages") or 0)
        visually_blank = ocr_metrics.get("visually_blank")
        status = "pass"
        message = "Scanned-document OCR produced usable text or structure."

        if sampled_pages == 0:
            status = "skip"
            message = "Skipped scanned OCR coverage check because page previews were unavailable."
        elif visually_blank is True:
            status = "skip"
            message = "Sampled scanned pages appear visually blank; OCR coverage check skipped."
        elif not has_meaningful_ocr_text and not has_meaningful_structure:
            status = "warning"
            message = (
                "Scanned document appears to contain visible content, but OCR and structure extraction "
                "did not produce usable text."
            )
            out.add_task(
                "review:content_fidelity",
                task_type="content_fidelity",
                title="Verify OCR text coverage",
                detail=(
                    "The scanned PDF appears to contain visible page content, but OCR and structure extraction "
                    "produced little or no usable text. Review the OCR result or rescan the source document."
                ),
                severity="high",
                blocking=False,
                metadata={
                    "output_chars": len(inputs.output_text),
                    "meaningful_structure_elements": inputs.meaningful_structure_elements,
                    **ocr_metrics,
                },
            )
        elif not has_meaningful_ocr_text:
            status = "warning"
            message = (
                "Scanned document OCR produced limited extractable text; spot-check the result."
            )
            out.add_task(
                "review:content_fidelity",
                task_type="content_fidelity",
                title="Spot-check OCR text coverage",
                detail=(
                    "The scanned PDF produced very little extractable text. Check whether the output text "
                    "matches the visible content before distribution."
                ),
                severity="medium",
                blocking=False,
                metadata={
                    "output_chars": len(inputs.output_text),
                    "meaningful_structure_elements": inputs.meaningful_structure_elements,
                    **ocr_metrics,
                },
            )

        out.checks.append(
            {
                "check": "ocr_coverage",
                "status": status,
                "message": message,
                "metrics": {
                    "output_chars": len(inputs.output_text),
                    "meaningful_structure_elements": inputs.meaningful_structure_elements,
                    **ocr_metrics,
                },
            }
        )


def _check_text_drift(inputs: _FidelityInputs, out: _FidelityCollector) -> None:
    if inputs.output_text_error or (inputs.source_text_error and inputs.has_text_layer):
        out.add_check_error(
            "text_drift",
            "Check the remediated text by hand",
            inputs.output_text_error or inputs.source_text_error or "",
        )
    elif (
        len(inputs.source_text) >= TEXT_SAMPLE_MIN_CHARS
        and len(inputs.kept_text) >= TEXT_SAMPLE_MIN_CHARS
    ):
        similarity = Indel.normalized_similarity(inputs.source_text, inputs.kept_text)
        length_ratio = len(inputs.kept_text) / max(len(inputs.source_text), 1)
        status = "pass"
        original_similarity = None
        original_length_ratio = None
        if (
            inputs.using_alternate_source
            and len(inputs.original_source_text) >= TEXT_SAMPLE_MIN_CHARS
        ):
            original_similarity = Indel.normalized_similarity(
                inputs.original_source_text, inputs.kept_text
            )
            original_length_ratio = len(inputs.kept_text) / max(
                len(inputs.original_source_text), 1
            )
            if (
                original_similarity < FIDELITY_THRESHOLDS.ocr_rescue_similarity_fail
                or original_length_ratio < FIDELITY_THRESHOLDS.ocr_rescue_length_ratio_low
                or original_length_ratio > FIDELITY_THRESHOLDS.ocr_rescue_length_ratio_high
            ):
                out.add_task(
                    "review:content_fidelity:ocr_rescue",
                    task_type="content_fidelity",
                    title="Spot-check OCR rescue text fidelity",
                    detail=(
                        "OCR rescue replaced the original extractable text layer. "
                        "Spot-check a few pages against the visible document before distribution."
                    ),
                    severity="medium",
                    blocking=False,
                    metadata={
                        "comparison_source": "retag_input",
                        "original_similarity": round(original_similarity, 4),
                        "original_length_ratio": round(original_length_ratio, 4),
                    },
                )

        is_ocr_document = inputs.classification in ("scanned", "mixed", "ocr_scan")

        if is_ocr_document:
            # For scanned/mixed PDFs, use asymmetric metrics: OCR legitimately
            # adds text from images, so we measure whether the *original* text
            # is preserved (containment + preservation) rather than whether the
            # texts match symmetrically.
            containment = partial_ratio(inputs.source_text, inputs.kept_text)
            preservation = _compute_preservation(inputs.source_text, inputs.kept_text)

            if (
                containment < FIDELITY_THRESHOLDS.ocr_containment_fail
                or preservation < FIDELITY_THRESHOLDS.ocr_preservation_fail
                or length_ratio < FIDELITY_THRESHOLDS.ocr_length_ratio_fail_low
            ):
                status = "warning"
                out.add_task(
                    "review:content_fidelity",
                    task_type="content_fidelity",
                    title="Verify extracted text fidelity",
                    detail=(
                        "The original text may not be fully preserved in the remediated PDF. "
                        "Check for corrupted or missing text in pages that had an existing text layer."
                    ),
                    severity="high",
                    blocking=False,
                    metadata={
                        "similarity": round(similarity, 4),
                        "length_ratio": round(length_ratio, 4),
                        "containment": round(containment, 1),
                        "preservation": round(preservation, 4),
                    },
                )
            elif (
                containment < FIDELITY_THRESHOLDS.ocr_containment_warn
                or preservation < FIDELITY_THRESHOLDS.ocr_preservation_warn
            ):
                status = "warning"
                out.add_task(
                    "review:content_fidelity",
                    task_type="content_fidelity",
                    title="Spot-check extracted text fidelity",
                    detail=(
                        "Minor differences detected between source and remediated text. "
                        "A manual spot-check of pages with existing text is recommended."
                    ),
                    severity="medium",
                    blocking=False,
                    metadata={
                        "similarity": round(similarity, 4),
                        "length_ratio": round(length_ratio, 4),
                        "containment": round(containment, 1),
                        "preservation": round(preservation, 4),
                    },
                )

            out.checks.append(
                {
                    "check": "text_drift",
                    "status": status,
                    "message": (
                        f"OCR document ({inputs.classification}): measured text containment and preservation "
                        f"instead of symmetric similarity."
                    ),
                    "metrics": {
                        "similarity": round(similarity, 4),
                        "length_ratio": round(length_ratio, 4),
                        "containment": round(containment, 1),
                        "preservation": round(preservation, 4),
                        "source_chars": len(inputs.source_text),
                        "output_chars": len(inputs.kept_text),
                        "comparison_source": "retag_input"
                        if inputs.using_alternate_source
                        else "original_input",
                        **(
                            {"original_similarity": round(original_similarity, 4)}
                            if original_similarity is not None
                            else {}
                        ),
                        **(
                            {"original_length_ratio": round(original_length_ratio, 4)}
                            if original_length_ratio is not None
                            else {}
                        ),
                    },
                }
            )
        else:
            # Digital PDFs: use strict symmetric similarity thresholds.
            # The text layer should be preserved with minimal drift.
            if (
                similarity < FIDELITY_THRESHOLDS.digital_similarity_fail
                or length_ratio < FIDELITY_THRESHOLDS.digital_length_ratio_fail_low
                or length_ratio > FIDELITY_THRESHOLDS.digital_length_ratio_fail_high
            ):
                status = "warning"
                out.add_task(
                    "review:content_fidelity",
                    task_type="content_fidelity",
                    title="Verify extracted text fidelity",
                    detail=(
                        "The remediated PDF text differs substantially from the source text sample. "
                        "Check for OCR drift, Unicode remaps, or missing content."
                    ),
                    severity="high",
                    blocking=False,
                    metadata={
                        "similarity": round(similarity, 4),
                        "length_ratio": round(length_ratio, 4),
                    },
                )
            elif (
                similarity < FIDELITY_THRESHOLDS.digital_similarity_warn
                or length_ratio < FIDELITY_THRESHOLDS.digital_length_ratio_warn_low
                or length_ratio > FIDELITY_THRESHOLDS.digital_length_ratio_warn_high
            ):
                status = "warning"
                out.add_task(
                    "review:content_fidelity",
                    task_type="content_fidelity",
                    title="Spot-check extracted text fidelity",
                    detail=(
                        "The remediated PDF text sample differs moderately from the source. "
                        "A manual spot-check is recommended."
                    ),
                    severity="medium",
                    blocking=False,
                    metadata={
                        "similarity": round(similarity, 4),
                        "length_ratio": round(length_ratio, 4),
                    },
                )

            out.checks.append(
                {
                    "check": "text_drift",
                    "status": status,
                    "message": (
                        "Compared the final PDF against the source used for the final tagging pass."
                        if inputs.using_alternate_source
                        else "Compared source and remediated text samples."
                    ),
                    "metrics": {
                        "similarity": round(similarity, 4),
                        "length_ratio": round(length_ratio, 4),
                        "source_chars": len(inputs.source_text),
                        "output_chars": len(inputs.kept_text),
                        "comparison_source": "retag_input"
                        if inputs.using_alternate_source
                        else "original_input",
                        **(
                            {"original_similarity": round(original_similarity, 4)}
                            if original_similarity is not None
                            else {}
                        ),
                        **(
                            {"original_length_ratio": round(original_length_ratio, 4)}
                            if original_length_ratio is not None
                            else {}
                        ),
                    },
                }
            )
    elif inputs.has_text_layer and len(inputs.source_text) >= TEXT_SAMPLE_MIN_CHARS:
        # The source has a text layer and the remediated PDF has lost most of it.
        out.add_task(
            "review:content_fidelity:text_missing",
            task_type="content_fidelity",
            title="Verify the remediated PDF still has its text",
            detail=(
                "The source PDF has a text layer, but little or no text could be extracted from "
                "the remediated PDF. Check that its text is still present and readable."
            ),
            severity="high",
            blocking=False,
            metadata={
                "source_chars": len(inputs.source_text),
                "output_chars": len(inputs.kept_text),
            },
        )
        out.checks.append(
            {
                "check": "text_drift",
                "status": "warning",
                "message": "The remediated PDF has little or no extractable text.",
                "metrics": {
                    "source_chars": len(inputs.source_text),
                    "output_chars": len(inputs.kept_text),
                    "classification": inputs.classification or "unknown",
                },
            }
        )
    else:
        out.checks.append(
            {
                "check": "text_drift",
                "status": "skip",
                "message": "Skipped text-drift comparison due to limited extractable text.",
                "metrics": {
                    "source_chars": len(inputs.source_text),
                    "output_chars": len(inputs.kept_text),
                    "classification": inputs.classification or "unknown",
                    **(
                        {"source_error": inputs.source_text_error}
                        if inputs.source_text_error
                        else {}
                    ),
                },
            }
        )


def _coverage_words(text: str) -> list[str]:
    """Fold Unicode case/forms, remove discretionary hyphens, split punctuation."""
    return re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", text).casefold().replace("\u00ad", ""))


def _coverage_margin_position(word: str, box, width: float, height: float):
    left, bottom, right, top = box
    x, y = (left + right) / (2 * width), (bottom + top) / (2 * height)
    if y <= 0.10 or y >= 0.90 or x <= 0.10 or x >= 0.90:
        return re.sub(r"\d+", "#", word), round(x, 2), round(y, 2)
    return None


def _passed_review(inputs: _FidelityInputs, page: int) -> bool:
    """Whether the models that compared this page (1-based) with its picture,
    and saw which of its lines are not spoken, left nothing wrong on it."""
    if not _reviewed(inputs):
        return False
    audit = inputs.structure_json["model_led_harness_audit"]
    return page not in (audit.get("unreviewed_pages") or []) and not any(
        problem.get("page") == page for problem in audit.get("unresolved") or []
    )


def _passed_pages(inputs: _FidelityInputs) -> frozenset[int]:
    """The pages (1-based) that passed the models' review."""
    elements = inputs.structure_json.get("elements")
    pages = {
        element["page"] + 1
        for element in (elements if isinstance(elements, list) else [])
        if isinstance(element, dict) and isinstance(element.get("page"), int)
    }
    return frozenset(page for page in pages if _passed_review(inputs, page))


def _check_tagged_text_coverage(inputs: _FidelityInputs, out: _FidelityCollector) -> None:
    try:
        heard_text, heard_pages, replaced, marked = screen_reader_coverage_text(
            inputs.output_pdf,
        )
        out.tagged_text_sample = _normalize_text(" ".join(heard_pages[:TEXT_SAMPLE_MAX_PAGES]))[:TEXT_SAMPLE_MAX_CHARS]
        pagination = pagination_artifact_indices(inputs.output_pdf)
        raw_pages: list[list[tuple[str, tuple[str, float, float] | None]]] = []
        figure_totals: list[int] = []
        pagination_totals: list[int] = []
        off_page_totals: list[int] = []
        artifact_figure_totals: list[int] = []
        raw_totals: list[int] = []
        deduplicated_totals: list[int] = []
        duplicate_totals: list[int] = []
        repeated: Counter = Counter()
        with PdfiumText(inputs.output_pdf) as raw:
            figure_boxes = figure_boxes_for_coverage(inputs.output_pdf, raw)
            if len(heard_pages) != len(raw.document):
                raise ValueError("Screen-reader and text-layer page counts differ")
            for page_index in range(len(raw.document)):
                with closing(raw.document[page_index]) as page:
                    width, height = page.get_size()
                words = []
                raw_totals.append(sum(len(_coverage_words(text)) for text, _ in raw.words(page_index)))
                duplicates = raw.duplicate_indices(page_index, preferred_indices=marked[page_index])
                deduplicated_total = sum(
                    len(_coverage_words(text))
                    for text, _ in raw.words(page_index, excluded_indices=duplicates)
                )
                deduplicated_totals.append(deduplicated_total)
                duplicate_totals.append(len(duplicates))
                off_page, artifact_figure = raw.spatial_exclusions(page_index, figure_boxes[page_index])
                visible_indices = duplicates | off_page
                visible_total = sum(
                    len(_coverage_words(text)) for text, _ in raw.words(page_index, excluded_indices=visible_indices)
                )
                off_page_totals.append(deduplicated_total - visible_total)
                mapped_indices = visible_indices | replaced[page_index]
                mapped_total = sum(
                    len(_coverage_words(text)) for text, _ in raw.words(page_index, excluded_indices=mapped_indices)
                )
                figure_excluded = mapped_indices | artifact_figure
                without_figures = raw.words(page_index, excluded_indices=figure_excluded)
                figure_total = sum(len(_coverage_words(text)) for text, _ in without_figures)
                artifact_figure_totals.append(mapped_total - figure_total)
                figure_totals.append(visible_total - figure_total)
                # Typed furniture still supplies repetition evidence for other
                # pages whose same running head/footer is untyped.
                repeated.update({
                    position for text, box in without_figures for word in _coverage_words(text)
                    if (position := _coverage_margin_position(word, box, width, height)) is not None
                })
                eligible_words = raw.words(
                    page_index, excluded_indices=figure_excluded | pagination[page_index]
                )
                pagination_totals.append(figure_total - sum(
                    len(_coverage_words(text)) for text, _ in eligible_words
                ))
                for text, box in eligible_words:
                    for word in _coverage_words(text):
                        words.append((word, _coverage_margin_position(word, box, width, height)))
                raw_pages.append(words)
                # Do not retain every PDFium page's character cache for long PDFs.
                raw.pages.pop(page_index, None)

        pages = []
        overall_raw: Counter = Counter()
        # Words of pages no reviewer has passed. Only these can hold the file.
        unpassed_raw: Counter = Counter()
        overall_heard = Counter(_coverage_words(heard_text))
        for number, (words, heard) in enumerate(zip(raw_pages, heard_pages, strict=True), start=1):
            eligible = Counter(word for word, pos in words if pos is None or repeated[pos] < 3)
            spoken = Counter(_coverage_words(heard))
            total = eligible.total()
            matched = (eligible & spoken).total()
            pages.append(
                {
                    "page": number,
                    "raw_words": raw_totals[number - 1],
                    "deduplicated_words": deduplicated_totals[number - 1],
                    "excluded_duplicate_characters": duplicate_totals[number - 1],
                    "excluded_off_page_words": off_page_totals[number - 1],
                    "excluded_artifact_figure_words": artifact_figure_totals[number - 1],
                    "excluded_figure_words": figure_totals[number - 1],
                    # Retain the original metric key for report consumers.
                    "excluded_described_words": figure_totals[number - 1],
                    "excluded_pagination_words": pagination_totals[number - 1],
                    "excluded_furniture_words": pagination_totals[number - 1] + len(words) - total,
                    "eligible_words": total,
                    "matched_words": matched,
                    "missing_words": total - matched,
                    "coverage": matched / total if total else 1.0,
                }
            )
            overall_raw.update(eligible)
            if not _passed_review(inputs, number):
                unpassed_raw.update(eligible)
        total = overall_raw.total()
        matched = (overall_raw & overall_heard).total()
        coverage = matched / total if total else 1.0
        fail = FIDELITY_THRESHOLDS.tagged_text_coverage_fail
        warn = FIDELITY_THRESHOLDS.tagged_text_coverage_warn
        min_page = FIDELITY_THRESHOLDS.tagged_text_coverage_min_page_words
        min_missing = FIDELITY_THRESHOLDS.tagged_text_coverage_min_missing_words
        substantial_pages = [
            page for page in pages
            if page["eligible_words"] >= min_page and page["missing_words"] >= min_missing
        ]
        low_pages = [page["page"] for page in substantial_pages if page["coverage"] < fail]
        # A scan's text layer can be mostly noise. Whoever saw the picture knows
        # better than a count of its words whether something is missing.
        reviewed_pages = [page for page in low_pages if _passed_review(inputs, page)]
        failing_pages = [page for page in low_pages if page not in reviewed_pages]
        warning_pages = [page["page"] for page in pages if page["coverage"] < warn]
        unpassed_total = unpassed_raw.total()
        unpassed_matched = (unpassed_raw & overall_heard).total()
        blocking = (
            unpassed_total - unpassed_matched >= min_missing and unpassed_matched < fail * unpassed_total
        ) or bool(failing_pages)
        advisory = coverage < warn or bool(warning_pages)
        metrics = {
            "coverage": coverage,
            "raw_words": sum(page["raw_words"] for page in pages),
            "excluded_furniture_words": sum(page["excluded_furniture_words"] for page in pages),
            "excluded_off_page_words": sum(page["excluded_off_page_words"] for page in pages),
            "excluded_artifact_figure_words": sum(page["excluded_artifact_figure_words"] for page in pages),
            "excluded_figure_words": sum(page["excluded_figure_words"] for page in pages),
            "excluded_described_words": sum(page["excluded_described_words"] for page in pages),
            "excluded_pagination_words": sum(page["excluded_pagination_words"] for page in pages),
            "deduplicated_words": sum(page["deduplicated_words"] for page in pages),
            "excluded_duplicate_characters": sum(page["excluded_duplicate_characters"] for page in pages),
            "eligible_words": total,
            "matched_words": matched,
            "missing_words": total - matched,
            "blocking_threshold": fail,
            "advisory_threshold": warn,
            "min_page_words": min_page,
            "min_missing_words": min_missing,
            "blocking_pages": failing_pages,
            "advisory_pages": warning_pages,
            "low_pages_passed_in_review": reviewed_pages,
            "pages": pages,
        }
    except Exception as exc:
        logger.warning("Tagged text coverage check failed", exc_info=True)
        out.add_check_error(
            "tagged_text_coverage", "Check tagged text coverage by hand", _check_error_text(exc)
        )
        return
    if blocking or advisory:
        out.add_task(
            "review:tagged_text_coverage",
            task_type="content_fidelity",
            title="Restore text missing from the tags" if blocking else "Spot-check tagged text coverage",
            detail=(
                "Some text-layer words are missing from the screen-reader reading. "
                f"Review artifacts and untagged content on pages {', '.join(map(str, warning_pages))}."
            ),
            severity="high" if blocking else "medium",
            blocking=blocking,
            metadata={"check": "tagged_text_coverage", "pages_to_check": warning_pages, **metrics},
        )
    out.checks.append(
        {
            "check": "tagged_text_coverage",
            "status": "fail" if blocking else "warning" if advisory else "pass",
            "message": "Compared all text-layer words with the tag-order reading, overall and per page.",
            "metrics": metrics,
        }
    )


def _check_grounded_text_fidelity(inputs: _FidelityInputs, out: _FidelityCollector) -> None:
    grounded_text = _grounded_text_risk(
        inputs.output_pdf, inputs.structure_json, inputs.ocr_language, _passed_pages(inputs)
    )
    if grounded_text["target_count"] > 0:
        out.add_task(
            "review:content_fidelity:grounded_text",
            task_type="content_fidelity",
            title="Review suspicious extracted text",
            detail=(
                "Suspicious text blocks were found, and OCR on the same crop disagrees with the "
                "extracted accessible text. A grounded semantic review is needed before treating this "
                "as a release blocker."
            ),
            severity="medium",
            blocking=False,
            metadata={
                "grounded_text_candidate": True,
                "pages_to_check": sorted(
                    {
                        int(target["page"])
                        for target in grounded_text["targets"]
                        if isinstance(target.get("page"), int)
                    }
                ),
                "flagged_blocks": grounded_text["targets"],
                "encoding_problem_count": grounded_text["encoding_problem_count"],
                "grounded_target_count": grounded_text["target_count"],
            },
        )
        out.checks.append(
            {
                "check": "grounded_text_fidelity",
                "status": "warning",
                "message": "Found suspicious extracted blocks with contradictory OCR evidence; awaiting semantic adjudication.",
                "metrics": {
                    "candidate_blocks": grounded_text["target_count"],
                    "encoding_problem_candidates": grounded_text["encoding_problem_count"],
                },
            }
        )
    else:
        out.checks.append(
            {
                "check": "grounded_text_fidelity",
                "status": "pass",
                "message": "No suspicious text blocks with contradictory OCR evidence were detected.",
                "metrics": {
                    "candidate_blocks": 0,
                    "encoding_problem_candidates": 0,
                },
            }
        )


def _check_forced_ocr_text(inputs: _FidelityInputs, out: _FidelityCollector) -> None:
    """Pages force-OCR'd because they draw their letters as outlines, or in
    Type3 fonts that do not say which letters they are, got all their text
    from OCR.

    OCR there swaps look-alike characters (O and 0, l and 1, I and 1) and
    raises none of the suspicious-text signals, so the pages get an advisory
    spot-check. It never holds a release.
    """
    recorded = inputs.structure_json.get(FORCED_OCR_PAGES_KEY)
    pages = sorted(
        {page for page in recorded if isinstance(page, int) and page > 0}
        if isinstance(recorded, list)
        else set()
    )
    if not pages:
        return
    out.add_task(
        "review:content_fidelity:forced_ocr_text",
        task_type="content_fidelity",
        title="Check text read by OCR from drawn letters",
        detail=(
            "These pages draw their letters as shapes, or in fonts that do not say which "
            "letters they are, so their text was recovered by OCR. OCR can confuse "
            "look-alike characters, such as O and 0 or l and 1. Check codes, numbers and "
            "names against the page."
        ),
        severity="medium",
        blocking=False,
        metadata={"check": "forced_ocr_text", "pages_to_check": pages},
    )
    out.checks.append(
        {
            "check": "forced_ocr_text",
            "status": "warning",
            "message": "Pages drawn as shapes or in undecodable fonts have text recovered by OCR only.",
            "metrics": {"forced_ocr_pages": len(pages)},
        }
    )


def _check_reading_order(inputs: _FidelityInputs, out: _FidelityCollector) -> None:
    fragments = _collect_structural_fragments(inputs.structure_json)
    sample = out.tagged_text_sample or inputs.output_text
    source = "tag-tree" if out.tagged_text_sample else "pdfminer"
    if inputs.output_text_error and not out.tagged_text_sample:
        out.checks.append(
            {
                "check": "reading_order",
                "status": "error",
                "message": "The remediated PDF's text could not be read.",
                "metrics": {
                    "fragments_considered": len(fragments),
                    "error": inputs.output_text_error,
                },
            }
        )
    elif fragments and sample:
        order_metrics = _reading_order_metrics(fragments, sample)
        order_metrics["source"] = source
        hit_rate = float(order_metrics["hit_rate"])
        order_rate = float(order_metrics["order_rate"])
        status = "pass"
        if len(fragments) >= FIDELITY_THRESHOLDS.reading_order_min_fragments and (
            hit_rate < FIDELITY_THRESHOLDS.reading_order_hit_rate_fail
            or order_rate < FIDELITY_THRESHOLDS.reading_order_order_rate_fail
        ):
            status = "warning"
            out.add_task(
                "review:reading_order",
                task_type="reading_order",
                title="Verify reading order",
                detail=(
                    f"Docling text order differs from {source} text order."
                ),
                severity="high",
                blocking=False,
                metadata=order_metrics,
            )
        elif len(fragments) >= FIDELITY_THRESHOLDS.reading_order_min_fragments and (
            hit_rate < FIDELITY_THRESHOLDS.reading_order_hit_rate_warn
            or order_rate < FIDELITY_THRESHOLDS.reading_order_order_rate_warn
        ):
            status = "warning"
            out.add_task(
                "review:reading_order",
                task_type="reading_order",
                title="Spot-check reading order",
                detail=(
                    "The structural text order signal is weaker than expected. "
                    "A manual reading-order spot-check is recommended."
                ),
                severity="medium",
                blocking=False,
                metadata=order_metrics,
            )

        out.checks.append(
            {
                "check": "reading_order",
                "status": status,
                "message": f"Compared Docling text order with {source} text order.",
                "metrics": order_metrics,
            }
        )
    else:
        out.checks.append(
            {
                "check": "reading_order",
                "status": "skip",
                "message": "Skipped reading-order heuristic due to limited structural text.",
                "metrics": {"fragments_considered": len(fragments)},
            }
        )


def _check_figure_coverage(inputs: _FidelityInputs, out: _FidelityCollector) -> None:
    if inputs.figure_count > 0:
        coverage = inputs.covered_figure_count / inputs.figure_count
        status = "pass" if inputs.covered_figure_count >= inputs.figure_count else "warning"
        if inputs.covered_figure_count < inputs.figure_count:
            out.add_task(
                "review:figure_semantics",
                task_type="figure_semantics",
                title="Verify figure semantics",
                detail=(
                    "Not all detected figures were exposed as figure structure in the final PDF. "
                    "Spot-check figure tags and descriptions."
                ),
                severity="high" if coverage < 0.75 else "medium",
                blocking=False,
                metadata={
                    "detected_figures": inputs.figure_count,
                    "tagged_figures": inputs.tagged_figure_count,
                    "decorative_figures": inputs.decorative_figure_count,
                    "coverage": round(coverage, 4),
                    "pages_to_check": sorted(
                        {
                            int(target["page"])
                            for target in inputs.figure_targets
                            if isinstance(target.get("page"), int)
                        }
                    ),
                    "figure_review_targets": inputs.figure_targets[:20],
                },
            )
        out.checks.append(
            {
                "check": "figure_coverage",
                "status": status,
                "message": "Compared detected figures against tagged or artifacted figures.",
                "metrics": {
                    "detected_figures": inputs.figure_count,
                    "tagged_figures": inputs.tagged_figure_count,
                    "decorative_figures": inputs.decorative_figure_count,
                    "coverage": round(coverage, 4),
                },
            }
        )
    else:
        out.checks.append(
            {
                "check": "figure_coverage",
                "status": "skip",
                "message": "No figures detected in structure extraction.",
                "metrics": {
                    "detected_figures": 0,
                    "tagged_figures": inputs.tagged_figure_count,
                    "decorative_figures": inputs.decorative_figure_count,
                },
            }
        )


def _check_table_coverage(inputs: _FidelityInputs, out: _FidelityCollector) -> None:
    if inputs.table_count > 0:
        coverage = inputs.tagged_table_count / inputs.table_count
        status = "pass" if inputs.tagged_table_count >= inputs.table_count else "warning"
        if inputs.tagged_table_count < inputs.table_count:
            table_targets = _table_review_targets(inputs.structure_json)
            out.add_task(
                "review:table_semantics",
                task_type="table_semantics",
                title="Verify table semantics",
                detail=(
                    "Not all detected tables were tagged in the final PDF. "
                    "Manual review is required for table headers and structure."
                ),
                severity="high" if coverage < 0.75 else "medium",
                blocking=False,
                metadata={
                    "detected_tables": inputs.table_count,
                    "tagged_tables": inputs.tagged_table_count,
                    "coverage": round(coverage, 4),
                    "pages_to_check": sorted(
                        {
                            int(target["page"])
                            for target in table_targets
                            if isinstance(target.get("page"), int)
                        }
                    ),
                    "table_review_targets": table_targets,
                },
            )
        out.checks.append(
            {
                "check": "table_coverage",
                "status": status,
                "message": "Compared detected tables against tagged tables.",
                "metrics": {
                    "detected_tables": inputs.table_count,
                    "tagged_tables": inputs.tagged_table_count,
                    "coverage": round(coverage, 4),
                },
            }
        )

    else:
        out.checks.append(
            {
                "check": "table_coverage",
                "status": "skip",
                "message": "No tables detected in structure extraction.",
                "metrics": {"detected_tables": 0, "tagged_tables": inputs.tagged_table_count},
            }
        )


def _check_table_readability(tagging_metrics: dict[str, Any], out: _FidelityCollector) -> None:
    from app.pipeline.tagger_table_readability import TABLE_READABILITY_REASON

    unreadable = tagging_metrics.get("table_readability") or []
    for index, table in enumerate(unreadable):
        out.add_task(
            f"review:table_readability:{index}",
            task_type="table_semantics",
            title=TABLE_READABILITY_REASON,
            detail=f"Page {table['page']}: {TABLE_READABILITY_REASON}. Adding headers cannot repair its cell text.",
            severity="high",
            blocking=True,
            metadata={"check": "table_readability", **table, "pages_to_check": [table["page"]]},
        )
    out.checks.append(
        {
            "check": "table_readability",
            "status": "fail" if unreadable else "pass",
            "message": "Checked table glyph rotation and cell text order before semantic repairs.",
            "metrics": {"unreadable_tables": unreadable},
        }
    )


def _reviewed(inputs: _FidelityInputs) -> bool:
    """Whether models compared every page with what is spoken for it."""
    audit = inputs.structure_json.get("model_led_harness_audit")
    return isinstance(audit, dict) and audit.get("review") not in {None, "off"}


def _check_table_headers(inputs: _FidelityInputs, out: _FidelityCollector) -> None:
    if _reviewed(inputs):
        # Whether a table is printed with headers was judged from its picture.
        return
    try:
        missing = _output_tables_without_headers(inputs.output_pdf)
    except Exception as exc:
        logger.warning("Table header check failed", exc_info=True)
        out.add_check_error("table_headers", "Check table headers by hand", _check_error_text(exc))
        return
    for table in missing:
        page, index = table["page"], table["table_index"]
        out.add_task(
            f"review:table_headers:{index}",
            task_type="table_semantics",
            title=f"Add headers to table {index} on page {page or 'unknown'}",
            detail=(
                f"Table {index} on page {page or 'unknown'} has {table['rows']} rows and "
                f"{table['columns']} columns "
                "but no TH header cells. A table summary does not identify its headers."
            ),
            severity="high",
            blocking=True,
            metadata={"check": "table_headers", **table, "pages_to_check": [page] if page is not None else []},
        )
    out.checks.append(
        {
            "check": "table_headers",
            "status": "fail" if missing else "pass",
            "message": "Checked multirow, multicolumn table tags for header cells.",
            "metrics": {"tables_without_headers": missing},
        }
    )


def _check_table_risk(inputs: _FidelityInputs, out: _FidelityCollector) -> None:
    if inputs.table_count > 0:
        table_risk = _table_semantics_risk(
            inputs.structure_json, continued=inputs.continued_tables, checked_pages=_passed_pages(inputs)
        )
        if table_risk["complex_tables"] > 0:
            risk_targets = table_risk["targets"]
            severity = "medium"
            detail = (
                "Some detected tables look semantically risky for assistive technology. "
                "Review header rows, row headers, and merged cells."
            )

            if table_risk["high_risk_tables"] > 0:
                severity = "high"
                detail = (
                    "Complex tables with dense layouts, weak header signals, or merged cells need further structural "
                    "processing to confirm accessible table semantics."
                )

            out.add_task(
                "review:table_semantics_risk",
                task_type="table_semantics",
                title="Review complex table semantics",
                detail=detail,
                severity=severity,
                blocking=False,
                metadata={
                    "detected_tables": inputs.table_count,
                    "tagged_tables": inputs.tagged_table_count,
                    "complex_tables": table_risk["complex_tables"],
                    "high_risk_tables": table_risk["high_risk_tables"],
                    "risk_score": table_risk["risk_score"],
                    "pages_to_check": sorted(
                        {
                            int(target["page"])
                            for target in risk_targets
                            if isinstance(target.get("page"), int)
                        }
                    ),
                    "table_review_targets": risk_targets,
                },
            )

            out.checks.append(
                {
                    "check": "table_risk",
                    "status": "warning",
                    "message": "Flagged tables with complex structure, weak header signals, or merged cells.",
                    "metrics": {
                        "complex_tables": table_risk["complex_tables"],
                        "high_risk_tables": table_risk["high_risk_tables"],
                        "risk_score": table_risk["risk_score"],
                    },
                }
            )
        else:
            out.checks.append(
                {
                    "check": "table_risk",
                    "status": "pass",
                    "message": "No semantically risky tables detected from structure metadata.",
                    "metrics": {
                        "complex_tables": 0,
                        "high_risk_tables": 0,
                        "risk_score": 0.0,
                    },
                }
            )
    else:
        out.checks.append(
            {
                "check": "table_risk",
                "status": "skip",
                "message": "No tables detected in structure extraction.",
                "metrics": {
                    "complex_tables": 0,
                    "high_risk_tables": 0,
                    "risk_score": 0.0,
                },
            }
        )


def _check_form_semantics(inputs: _FidelityInputs, out: _FidelityCollector) -> None:
    try:
        form_risk = _form_semantics_risk(inputs.output_pdf)
    except Exception as exc:
        logger.warning("Form field check failed", exc_info=True)
        form_risk = None
        out.add_check_error(
            "form_semantics", "Check form field labels by hand", _check_error_text(exc)
        )
    if form_risk is not None and form_risk["field_count"] > 0:
        if (
            form_risk["missing_labels"] > 0
            or form_risk["weak_labels"] > 0
            or inputs.remaining_form_validation_errors > 0
        ):
            out.add_task(
                "review:form_semantics",
                task_type="form_semantics",
                title="Verify form field labels",
                detail=(
                    "Some form fields are still missing accessible labels, have weak technical names, "
                    "or are still failing validator checks. Review the affected fields before release."
                ),
                severity="high" if form_risk["missing_labels"] > 0 else "medium",
                blocking=False,
                metadata={
                    "field_count": form_risk["field_count"],
                    "missing_labels": form_risk["missing_labels"],
                    "weak_labels": form_risk["weak_labels"],
                    "remaining_validation_errors": inputs.remaining_form_validation_errors,
                    "pages_to_check": sorted(
                        {
                            int(target["page"])
                            for target in form_risk["targets"]
                            if isinstance(target.get("page"), int)
                        }
                    ),
                    "field_review_targets": form_risk["targets"][:12],
                },
            )
            form_status = "warning"
        else:
            form_status = "pass"
        out.checks.append(
            {
                "check": "form_semantics",
                "status": form_status,
                "message": "Checked whether widget annotations have accessible field labels.",
                "metrics": {
                    "field_count": form_risk["field_count"],
                    "missing_labels": form_risk["missing_labels"],
                    "weak_labels": form_risk["weak_labels"],
                    "remaining_validation_errors": inputs.remaining_form_validation_errors,
                },
            }
        )
    elif form_risk is not None:
        out.checks.append(
            {
                "check": "form_semantics",
                "status": "skip",
                "message": "No form fields detected in the output PDF.",
                "metrics": {
                    "field_count": 0,
                    "missing_labels": 0,
                    "weak_labels": 0,
                },
            }
        )


def _check_static_widget_artifacts(inputs: _FidelityInputs, out: _FidelityCollector) -> None:
    suspicious_widgets = _widget_targets_for_rationalization(
        working_pdf=inputs.output_pdf,
        structure_json=inputs.structure_json,
    )
    if suspicious_widgets:
        out.add_task(
            "review:form_semantics:static_widgets",
            task_type="form_semantics",
            title="Remove static widget artifacts",
            detail=(
                "The output still contains text widgets that look like duplicated static content, "
                "page chrome, or screenshot overlay text rather than real interactive controls."
            ),
            severity="high",
            blocking=False,
            metadata={
                "candidate_count": len(suspicious_widgets),
                "pages_to_check": sorted(
                    {
                        int(target["page"])
                        for target in suspicious_widgets
                        if isinstance(target.get("page"), int)
                    }
                ),
                "field_review_targets": suspicious_widgets[:12],
            },
        )
        out.checks.append(
            {
                "check": "static_widget_artifacts",
                "status": "warning",
                "message": "Detected text widgets that still appear to be static duplicate content.",
                "metrics": {
                    "candidate_count": len(suspicious_widgets),
                },
            }
        )
    else:
        out.checks.append(
            {
                "check": "static_widget_artifacts",
                "status": "pass",
                "message": "No suspicious static text widgets were detected in the output PDF.",
                "metrics": {
                    "candidate_count": 0,
                },
            }
        )


def _check_visual_meaning_gap(inputs: _FidelityInputs, out: _FidelityCollector) -> None:
    try:
        missing_visual_figures = _collect_missing_visual_figure_targets(
            working_pdf=inputs.output_pdf,
            structure_json=inputs.structure_json,
        )
    except Exception as exc:
        logger.warning("Visual meaning gap check failed", exc_info=True)
        out.add_check_error(
            "visual_meaning_gap", "Check page visuals by hand", _check_error_text(exc)
        )
        return
    if missing_visual_figures:
        out.add_task(
            "review:content_fidelity:visual_meaning_gap",
            task_type="content_fidelity",
            title="Add semantics for meaning-bearing page visuals",
            detail=(
                "Some pages still look dominated by charts, screenshots, or diagrams in the rendered PDF, "
                "but the accessible structure does not expose them as figures with descriptions."
            ),
            severity="high",
            blocking=False,
            metadata={
                "visual_meaning_gap": True,
                "candidate_count": len(missing_visual_figures),
                "pages_to_check": sorted(
                    {
                        int(target["page"])
                        for target in missing_visual_figures
                        if isinstance(target.get("page"), int)
                    }
                ),
                "visual_targets": missing_visual_figures[:12],
            },
        )
        out.checks.append(
            {
                "check": "visual_meaning_gap",
                "status": "warning",
                "message": "Detected dominant page visuals that are still missing figure semantics.",
                "metrics": {
                    "candidate_pages": len(missing_visual_figures),
                },
            }
        )
    else:
        out.checks.append(
            {
                "check": "visual_meaning_gap",
                "status": "pass",
                "message": "No dominant page visuals were missing figure semantics.",
                "metrics": {
                    "candidate_pages": 0,
                },
            }
        )


def _check_alt_text_provenance(inputs: _FidelityInputs, out: _FidelityCollector) -> None:
    machine_only_alt = 0
    caption_backed_alt = 0
    machine_only_alt_pages: set[int] = set()
    for entry in inputs.alt_entries:
        if not isinstance(entry, dict) or entry.get("status") != "approved":
            continue
        generated_text = _normalize_text(entry.get("generated_text"))
        edited_text = _normalize_text(entry.get("edited_text"))
        if not generated_text or edited_text:
            continue
        figure_index = entry.get("figure_index")
        caption_text = (
            inputs.figure_captions.get(figure_index) if isinstance(figure_index, int) else ""
        )
        if caption_text and generated_text == caption_text:
            caption_backed_alt += 1
        else:
            machine_only_alt += 1
            if isinstance(figure_index, int):
                page = inputs.figure_pages.get(figure_index)
                if isinstance(page, int) and page > 0:
                    machine_only_alt_pages.add(page)

    if machine_only_alt > 0:
        out.add_task(
            "review:alt_text",
            task_type="alt_text",
            title="Spot-check generated alt text",
            detail=(
                "Some figure descriptions were auto-approved without human edits. "
                "Spot-check them for accuracy before distribution."
            ),
            severity="medium",
            blocking=False,
            metadata={
                "machine_only_alt": machine_only_alt,
                "caption_backed_alt": caption_backed_alt,
                "pages_to_check": sorted(machine_only_alt_pages),
            },
        )
        status = "warning"
    else:
        status = "pass"
    out.checks.append(
        {
            "check": "alt_text_provenance",
            "status": status,
            "message": "Tracked whether approved alt text was human-edited, caption-backed, or machine-only.",
            "metrics": {
                "machine_only_alt": machine_only_alt,
                "caption_backed_alt": caption_backed_alt,
                "reviewed_alt_entries": len(inputs.alt_entries),
            },
        }
    )


def _descriptions_without_figure(
    inputs: _FidelityInputs, output_figures: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Approved descriptions that no Figure in the output carries.

    Read from the output itself, each Figure answering for one description on
    its page. A figure the tagger read as the text it shows needs none,
    unless a person wrote one for it."""
    unclaimed = list(output_figures)
    missing: list[dict[str, Any]] = []
    for entry in inputs.alt_entries:
        if not isinstance(entry, dict) or entry.get("status") != "approved":
            continue
        figure_index = entry.get("figure_index")
        description = author_text(entry.get("edited_text") or entry.get("generated_text"))
        if not isinstance(figure_index, int) or is_placeholder_alt_text(description):
            continue
        if figure_index in inputs.figures_read_as_text and not entry.get("edited_text"):
            continue
        page = inputs.figure_pages.get(figure_index)
        carrier = next(
            (
                figure
                for figure in unclaimed
                if description in figure["descriptions"]
                and (page is None or figure["page"] in {None, page})
            ),
            None,
        )
        if carrier is None:
            missing.append({"figure_index": figure_index, "page": page})
        else:
            unclaimed.remove(carrier)
    return missing


def _check_figure_descriptions(inputs: _FidelityInputs, out: _FidelityCollector) -> None:
    # A figure the app could not describe ships with no alt text, never a
    # placeholder, and is a named release failure. So is an approved
    # description that did not reach the output.
    try:
        output_figures = _output_figures(inputs.output_pdf)
    except Exception as exc:
        logger.warning("Figure description check failed", exc_info=True)
        output_figures = None
        out.add_check_error(
            "figure_descriptions", "Check figure descriptions by hand", _check_error_text(exc)
        )
    if output_figures is not None:
        undescribed_figures = [f for f in output_figures if not f["descriptions"]]
        waiting_figures = [
            {
                "figure_index": entry["figure_index"],
                "page": inputs.figure_pages.get(entry["figure_index"]),
                **(
                    {"model_service_failure": entry["service_failure"]}
                    if isinstance(entry.get("service_failure"), dict)
                    else {}
                ),
            }
            for entry in inputs.alt_entries
            if isinstance(entry, dict)
            and isinstance(entry.get("figure_index"), int)
            and entry.get("status") != "rejected"
            and (
                entry.get("status") != "approved"
                or is_placeholder_alt_text(entry.get("edited_text") or entry.get("generated_text"))
            )
        ]
        # Figures left undescribed because the model service did not answer;
        # a later run can describe them, so the person is told to upload again.
        model_unavailable = sum("model_service_failure" in item for item in waiting_figures)
        if undescribed_figures:
            detail = (
                f"{len(undescribed_figures)} figure(s) have no description a screen reader "
                "can announce. Add a description for each before distribution."
            )
            if model_unavailable:
                detail = (
                    f"{len(undescribed_figures)} figure(s) have no description a screen reader "
                    f"can announce. The model service was unavailable for {model_unavailable} "
                    "of them, so uploading the PDF again should describe those. Add a "
                    "description for any figure still without one before distribution."
                )
            out.add_task(
                "review:alt_text:undescribed",
                task_type="alt_text",
                title="Describe figures that have no description",
                detail=detail,
                severity="high",
                blocking=True,
                metadata={
                    "check": "figure_descriptions",
                    "undescribed_figures": len(undescribed_figures),
                    "figures_model_unavailable": model_unavailable,
                    "pages_to_check": sorted(
                        {
                            int(item["page"])
                            for item in undescribed_figures
                            if isinstance(item.get("page"), int)
                        }
                    ),
                    "figures_awaiting_description": waiting_figures[:20],
                },
            )
        without_figure = _descriptions_without_figure(inputs, output_figures)
        if without_figure:
            out.add_task(
                "review:alt_text:without_figure",
                task_type="alt_text",
                title="Approved image descriptions are missing from the PDF",
                detail=(
                    f"{len(without_figure)} approved image description(s) could not be added to "
                    "the PDF, so a screen reader will not announce them. Add them to these pages "
                    "in a PDF editor before distribution."
                ),
                severity="high",
                blocking=True,
                metadata={
                    "check": "figure_descriptions",
                    "descriptions_without_figure": without_figure[:20],
                    "pages_to_check": sorted(
                        {item["page"] for item in without_figure if item["page"] is not None}
                    ),
                },
            )
        out.checks.append(
            {
                "check": "figure_descriptions",
                "status": "fail" if undescribed_figures or without_figure else "pass",
                "message": (
                    "Checked that every Figure in the output has a description, and that "
                    "every approved description is on a Figure."
                ),
                "metrics": {
                    "undescribed_figures": len(undescribed_figures),
                    "descriptions_without_figure": len(without_figure),
                    "figures_awaiting_description": len(waiting_figures),
                    "figures_model_unavailable": model_unavailable,
                },
            }
        )


def _check_link_text(inputs: _FidelityInputs, out: _FidelityCollector) -> None:
    # ── 1A: Link text quality ─────────────────────────────────────────────
    try:
        poor_links = _check_link_text_quality(inputs.output_pdf)
    except Exception as exc:
        logger.warning("Link text check failed", exc_info=True)
        poor_links = None
        out.add_check_error("link_text_quality", "Check link text by hand", _check_error_text(exc))
    if poor_links is not None:
        if poor_links:
            pages_to_check = sorted(
                {
                    int(item["page"])
                    for item in poor_links[:20]
                    if isinstance(item, dict) and isinstance(item.get("page"), int)
                }
            )
            out.add_task(
                "review:link_text_quality",
                task_type="annotation_description",
                title="Review non-descriptive link text",
                detail=(
                    f"{len(poor_links)} link(s) use non-descriptive text such as "
                    f'"{poor_links[0]["text"]}". Screen reader users rely on '
                    "meaningful link labels to understand where links lead."
                ),
                severity="medium",
                blocking=False,
                metadata={
                    "pages_to_check": pages_to_check,
                    "poor_links": poor_links[:20],
                },
            )
        out.checks.append(
            {
                "check": "link_text_quality",
                "status": "warning" if poor_links else "pass",
                "message": (
                    f"{len(poor_links)} link(s) with non-descriptive text detected."
                    if poor_links
                    else "All link text appears descriptive."
                ),
                "metrics": {"poor_link_count": len(poor_links)},
            }
        )


def _check_internal_links(inputs: _FidelityInputs, out: _FidelityCollector) -> None:
    # ── 1C: Internal link destination validation ──────────────────────────
    try:
        broken_links = _check_internal_link_destinations(inputs.output_pdf)
    except Exception as exc:
        logger.warning("Internal link check failed", exc_info=True)
        broken_links = None
        out.add_check_error(
            "internal_link_destinations", "Check internal links by hand", _check_error_text(exc)
        )
    if broken_links is not None:
        if broken_links:
            pages_to_check = sorted(
                {
                    int(item["page"])
                    for item in broken_links[:20]
                    if isinstance(item, dict) and isinstance(item.get("page"), int)
                }
            )
            out.add_task(
                "review:broken_internal_links",
                task_type="annotation_description",
                title="Fix broken internal links",
                detail=(
                    f"{len(broken_links)} internal link(s) point to destinations "
                    "that could not be resolved. These links may not function "
                    "for any user, including those using assistive technology."
                ),
                severity="medium",
                blocking=False,
                metadata={
                    "pages_to_check": pages_to_check,
                    "broken_links": broken_links[:20],
                },
            )
        out.checks.append(
            {
                "check": "internal_link_destinations",
                "status": "warning" if broken_links else "pass",
                "message": (
                    f"{len(broken_links)} broken internal link destination(s) detected."
                    if broken_links
                    else "All internal link destinations resolve."
                ),
                "metrics": {"broken_link_count": len(broken_links)},
            }
        )


def _check_font_text_fidelity(inputs: _FidelityInputs, out: _FidelityCollector) -> None:
    # ── Font text fidelity ────────────────────────────────────────────────
    font_remediation = inputs.validation_report.get("remediation", {}).get("font_remediation", {})
    unicode_gate = font_remediation.get("unicode_gate", {})
    font_diagnostics = (
        font_remediation.get("postflight_diagnostics")
        or font_remediation.get("preflight_diagnostics")
        or {}
    )
    font_diagnostics_summary = (
        font_diagnostics.get("summary") if isinstance(font_diagnostics, dict) else {}
    )
    top_font_profiles = []
    if isinstance(font_diagnostics, dict):
        raw_profiles = font_diagnostics.get("profiles")
        if isinstance(raw_profiles, list):
            for profile in raw_profiles[:3]:
                if not isinstance(profile, dict):
                    continue
                top_font_profiles.append(
                    {
                        "base_font": str(profile.get("base_font") or ""),
                        "subtype": str(profile.get("subtype") or ""),
                        "issue_tags": profile.get("issue_tags")
                        if isinstance(profile.get("issue_tags"), list)
                        else [],
                        "missing_used_code_count": int(
                            profile.get("missing_used_code_count", 0) or 0
                        ),
                        "invalid_tounicode_entries": int(
                            profile.get("invalid_tounicode_entries", 0) or 0
                        ),
                        "embedded": bool(profile.get("embedded", False)),
                    }
                )
    remaining_font_errors = sum(
        (
            violation.get("count", 1)
            if isinstance(violation.get("count"), int) and violation.get("count", 1) > 0
            else 1
        )
        for violation in inputs.unresolved_errors
        if isinstance(violation, dict)
        and (
            str(violation.get("category") or "").lower() == "fonts"
            or FONT_RULE_FRAGMENT in str(violation.get("rule_id") or "")
        )
    )
    font_rule_ids = sorted(
        {
            str(violation.get("rule_id") or "").strip()
            for violation in inputs.unresolved_errors
            if isinstance(violation, dict)
            and (
                str(violation.get("category") or "").lower() == "fonts"
                or FONT_RULE_FRAGMENT in str(violation.get("rule_id") or "")
            )
            and str(violation.get("rule_id") or "").strip()
        }
    )
    font_review_targets, pages_to_check, fonts_to_check = _extract_font_review_targets(
        inputs.raw_validation_report,
        set(font_rule_ids),
        output_pdf=inputs.output_pdf,
    )
    # This task shares the compliance task's key; its pages replace those.
    pages_to_check = sorted({*pages_to_check, *_font_pages(_unembedded_fonts(inputs))})
    has_concrete_font_review = bool(font_review_targets or pages_to_check or fonts_to_check)
    if remaining_font_errors > 0 or has_concrete_font_review:
        out.add_task(
            "review:font_text_fidelity",
            task_type="font_text_fidelity",
            title="Verify accessible text against visible text",
            detail=(
                "Font or Unicode mapping risk remains. Check that screen readers announce the same text "
                "that sighted readers see."
            ),
            severity="high",
            blocking=False,
            metadata={
                "remaining_font_errors": remaining_font_errors,
                "font_rule_ids": font_rule_ids,
                "pages_to_check": pages_to_check,
                "fonts_to_check": fonts_to_check,
                "font_review_targets": font_review_targets,
                "unicode_gate": unicode_gate,
                "font_diagnostics_summary": font_diagnostics_summary,
                "top_font_profiles": top_font_profiles,
            },
        )
        out.checks.append(
            {
                "check": "font_text_fidelity",
                "status": "warning",
                "message": "Font-related compliance or visible-text risk requires additional remediation.",
                "metrics": {
                    "remaining_font_errors": remaining_font_errors,
                    "review_pages": len(pages_to_check),
                    "review_fonts": len(fonts_to_check),
                    "automatic_unicode_allowed": bool(unicode_gate.get("allow_automatic", True))
                    if isinstance(unicode_gate, dict)
                    else True,
                },
            }
        )
    else:
        out.checks.append(
            {
                "check": "font_text_fidelity",
                "status": "pass",
                "message": "No residual font-text fidelity risk was detected.",
                "metrics": {
                    "remaining_font_errors": 0,
                    "automatic_unicode_allowed": bool(unicode_gate.get("allow_automatic", True))
                    if isinstance(unicode_gate, dict)
                    else True,
                },
            }
        )


def _check_independent_review(inputs: _FidelityInputs, out: _FidelityCollector) -> None:
    """Hold a document whose model-led review (model_led_remediation) did not
    end with every page passing."""
    if not _reviewed(inputs):
        return
    audit = inputs.structure_json["model_led_harness_audit"]
    unresolved = audit.get("unresolved") or []
    unreviewed = audit.get("unreviewed_pages") or []
    for number, problem in enumerate(unresolved):
        page = problem.get("page")
        out.add_task(
            f"review:independent_review:{number}",
            task_type="content_fidelity",
            title=f"Check page {page}" if page else "Check the document's title and headings",
            detail=" ".join(
                part
                for part in (
                    problem.get("problem"),
                    f"The words: \u201c{problem['quote']}\u201d." if problem.get("quote") else "",
                    problem.get("fix"),
                    f"Not fixed automatically: {problem['cannot_fix']}" if problem.get("cannot_fix") else "",
                )
                if part
            ),
            severity="high",
            metadata={
                "check": "independent_review",
                "kind": problem.get("kind"),
                "pages_to_check": [page] if page else [],
            },
        )
    if audit["review"] == "incomplete":
        out.add_task(
            "review:independent_review:incomplete",
            task_type="content_fidelity",
            title="Some pages were not reviewed" if unreviewed else "The document as a whole was not reviewed",
            detail=(
                f"{audit['stopped']} The other pages were finished and checked, and are kept in this file. "
                "You can also check these pages by hand."
                if unreviewed and audit.get("stopped")
                else
                "The models that check each page did not give an answer for all of it. Uploading "
                "the PDF again should finish the review, or check these pages by hand."
                if unreviewed
                else "Every page was reviewed. The last check, of the title, language, headings and "
                "bookmarks together, got no answer. Check those by hand; the pages need no second review."
            )
            + (
                " The document's title, language, headings and bookmarks still need checking too."
                if unreviewed and audit.get("whole_unreviewed")
                else ""
            ),
            severity="high",
            metadata={"check": "independent_review", "pages_to_check": unreviewed},
        )
    passed = audit["review"] == "passed"
    out.checks.append(
        {
            "check": "independent_review",
            "status": "pass" if passed else "fail",
            "message": "Models that had not worked on the document compared every page with what a "
            "screen reader says for it.",
            "metrics": {
                "unresolved_problems": len(unresolved),
                "unreviewed_pages": len(unreviewed),
                "rounds": audit.get("rounds", 0),
            },
        }
    )


@inspection_scope()
def assess_fidelity(
    *,
    input_pdf: Path,
    output_pdf: Path,
    comparison_source_pdf: Path | None = None,
    text_as_tagged: str | None = None,
    structure_json: dict[str, Any],
    alt_entries: list[dict[str, Any]],
    validation_report: dict[str, Any],
    raw_validation_report: dict[str, Any] | None = None,
    tagging_metrics: dict[str, Any],
    classification: str | None,
    ocr_language: str | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    inputs = _build_fidelity_inputs(
        input_pdf=input_pdf,
        output_pdf=output_pdf,
        comparison_source_pdf=comparison_source_pdf,
        text_as_tagged=text_as_tagged,
        structure_json=structure_json,
        alt_entries=alt_entries,
        validation_report=validation_report,
        raw_validation_report=raw_validation_report,
        tagging_metrics=tagging_metrics,
        classification=classification,
        ocr_language=ocr_language,
    )
    out = _FidelityCollector()
    _check_compliance(inputs, out)
    _check_ocr_coverage(inputs, out)
    _check_text_drift(inputs, out)
    _check_tagged_text_coverage(inputs, out)
    _check_grounded_text_fidelity(inputs, out)
    _check_forced_ocr_text(inputs, out)
    _check_reading_order(inputs, out)
    _check_figure_coverage(inputs, out)
    _check_table_coverage(inputs, out)
    _check_table_readability(tagging_metrics, out)
    _check_table_headers(inputs, out)
    _check_table_risk(inputs, out)
    _check_form_semantics(inputs, out)
    _check_static_widget_artifacts(inputs, out)
    _check_visual_meaning_gap(inputs, out)
    _check_alt_text_provenance(inputs, out)
    _check_figure_descriptions(inputs, out)
    _check_link_text(inputs, out)
    _check_internal_links(inputs, out)
    _check_font_text_fidelity(inputs, out)
    _check_independent_review(inputs, out)
    report, tasks = out.result()
    apply_release_policy(report, tasks, compliant=bool(validation_report.get("compliant")))
    return report, tasks
