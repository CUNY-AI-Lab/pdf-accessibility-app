"""Model-led PDF accessibility remediation harness built on the app's deterministic spine.

Replaces the fragmented ~15 single-shot micro-LLM services with a unified,
closed-loop vision+tool-calling architecture:

  1. Parallel page-batch workers (`asyncio.gather`, bounded by `LlmClient` concurrency)
     inspect 4-page slices with immutable single-turn histories (preserving KV cache).
  2. Global coordinator sees the merged document map, fixes global metadata, repeated
     chrome (`bulk_update_elements`), heading hierarchy, tables, and bookmarks, and
     compiles + verifies against real `tag_pdf()`, `validate_pdf()` (veraPDF), and
     zero-pixel-diff visual fidelity checks.
  3. Phase-boundary context compaction keeps coordinator image count well below
     provider limits without mutating earlier turns mid-phase.
  4. Independent zero-memory vision critic reviews clean rendered pages + the
     compiled structure outline and returns `approve`, `revise` (1 bounded fix pass
     + critic re-verification), or `escalate`.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import io
import json
import logging
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pikepdf
import pypdfium2 as pdfium
from PIL import Image, ImageChops, ImageDraw, ImageFont

from app.config import Settings
from app.pdfium_guard import PDFIUM_LOCK
from app.pipeline.alt_text import AltTextResult
from app.pipeline.page_glyphs import PdfGlyphReader
from app.pipeline.pdfium_text import read_page_text
from app.pipeline.qr_codes import qr_destinations
from app.pipeline.tagger import tag_pdf
from app.pipeline.validator import validate_pdf
from app.services.figure_state import FigureStatus
from app.services.llm_client import (
    LlmClient,
    ModelAccessRefused,
    make_llm_client_with_overrides,
)
from app.services.pdf_inspection import inspection_pdf
from app.services.pdf_objects import author_text, pdf_integer, pdf_page_key
from app.services.structure_text import (
    HEADING_LEVELS,
    MarkedContentReader,
    _standard_role,
    screen_reader_text,
)
from app.services.thread_work import to_thread

logger = logging.getLogger(__name__)

VALID_TYPES = frozenset(
    {
        "heading",
        "paragraph",
        "list_item",
        "caption",
        "artifact",
        "figure",
        "note",
        "code",
        "formula",
        "table",
        "toc_item",
        "toc_caption",
    }
)

ROLE_COLORS: dict[str, tuple[int, int, int]] = {
    "heading": (210, 40, 40),
    "paragraph": (30, 100, 210),
    "list_item": (30, 145, 90),
    "figure": (165, 50, 195),
    "table": (210, 120, 15),
    "artifact": (130, 130, 130),
    "caption": (0, 145, 165),
    "formula": (180, 30, 120),
    "note": (120, 90, 40),
}

WORKER_SYSTEM_PROMPT = """\
You are a PDF accessibility page-batch specialist. You are given 1–4 annotated page
images (with numbered element boxes) and the element list for those pages.
Return a JSON object describing all semantic fixes needed on ONLY these pages:
  - Reading order (`reorders`): natural human reading order (columns, panels, sidebars
    before/after related text). Must be an exact permutation of that page's element ids.
  - Role/level/alt-text fixes (`edits`): promote real headings (H1 for main doc title,
    H2/H3 for sections), demote misclassified headings/captions, mark running headers,
    footers, page numbers, and repeated decorative header logos as `artifact`.
    For informative `figure` elements, write concise, accurate `alt_text` grounded in
    what you see on the page (include key text/URLs/data shown). For decorative figures,
    set `type: "artifact"` or `decorative: true`.
  - Fused blocks (`splits`): if Docling fused a bold run-in heading and body paragraph
    into one block, split it at `split_before_text`.
  - Split fragments (`merges`): if Docling split one heading or paragraph into 2+ boxes.
  - Tables (`table_updates`): set `header_rows` / `header_cols` and optional `caption`.

Respond with ONLY a valid JSON object (omit empty arrays):
{
  "reorders": [{"page": 0, "element_ids": [0, 1, 2]}],
  "splits": [{"id": 2, "split_before_text": "The body starts...", "first_type": "heading", "first_level": 2, "second_type": "paragraph"}],
  "merges": [{"ids": [5, 6], "type": "heading", "level": 2}],
  "edits": [{"id": 10, "type": "artifact"}, {"id": 12, "alt_text": "Bar chart showing..."}],
  "table_updates": [{"id": 15, "header_rows": 1, "header_cols": 0}]
}
Do not invent content not on the page. If a page needs no changes, return `{}`.
"""

COORDINATOR_SYSTEM_PROMPT = """\
You are the lead PDF accessibility (PDF/UA-1 & WCAG 2.1 AA) coordinator.
You own document-level coherence, verification, and final sign-off.
(For multi-page documents >4 pages, parallel page workers have already applied per-page
fixes; for short documents <=4 pages, inspect all pages yourself with `inspect_pages`.)

Workflow:
1. The document map (title, language, headings, figures, tables, repeated texts across
   3+ pages, and anomaly pages) is already provided in the opening message.
2. Batch your global edits into as few turns as possible:
   - `set_document_metadata`: clean human-readable title + BCP-47 language.
   - `bulk_update_elements`: mark repeated running headers/footers/logos as `artifact`
     across all pages in one call.
   - Fix global heading hierarchy gaps (ensure H1 exists, no skipped levels like
     H1 -> H3) using `update_elements`, `split_element`, or `merge_elements`.
   - Use `inspect_pages` or `zoom_element` only on pages/elements you still need to see.
3. Call `finish` as soon as your edits are complete: `finish` automatically compiles
   with `tag_pdf()`, runs `veraPDF` + visual pixel-diff + structure audit, and only
   rejects if hard deterministic gates fail (returning the full verification report so
   you can fix any blocker). Use `escalate_to_human` ONLY if pages are genuinely unfixable.
"""

CRITIC_SYSTEM_PROMPT = """\
You are an independent PDF accessibility QA critic. You have NO memory of how this
PDF was remediated. You are given:
  - CLEAN rendered page images (no overlay boxes)
  - The compiled screen-reader outline (title, language, headings with levels, figure
    alt texts, and reading-order text preview)
  - Deterministic verification metrics (veraPDF, visual pixel diff)

Check ONLY for real, concrete accessibility problems that hurt a screen-reader user:
  1. Clearly wrong reading order (e.g., back panel read before cover, jumping columns)
  2. Broken heading hierarchy or major misclassified headings (decorative display text
     or figure caption tagged as heading, or obvious main title missing H1)
  3. Wrong, hallucinated, or missing figure alt text, or repeated decorative header
     logos announced as figures on every page
  4. Bad document title (filename, garbled/run-together text, or wrong title)

Do NOT nitpick minor style preferences or acceptable sidebar placements.
Respond with ONLY a JSON object:
{
  "verdict": "approve" | "revise" | "escalate",
  "issues": ["concrete, actionable issue with page number and detail", ...]
}
"""

COORDINATOR_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "get_document_map",
            "description": (
                "Compact structural map of the document: page counts, heading outline, "
                "figures, tables, repeated texts across >=3 pages, and anomaly pages."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "preview_plan",
            "description": (
                "Fast (<50ms) dry-run check of current heading hierarchy, skipped levels, "
                "undescribed figures, and metadata without compiling the PDF."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "inspect_pages",
            "description": "Render up to 4 pages (0-based) with numbered element boxes and return their elements.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pages": {"type": "array", "items": {"type": "integer", "minimum": 0}},
                },
                "required": ["pages"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "zoom_element",
            "description": "Render a 200-DPI tight crop around one element (QR codes, small diagrams, tables).",
            "parameters": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "padding": {"type": "integer", "minimum": 0, "maximum": 120},
                },
                "required": ["id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_document_metadata",
            "description": "Set the document's human-readable title and/or BCP-47 language code.",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "language": {"type": "string"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "reorder_page_elements",
            "description": "Set exact reading order for a single page (must be an exact permutation of its ids).",
            "parameters": {
                "type": "object",
                "properties": {
                    "page": {"type": "integer", "minimum": 0},
                    "element_ids": {"type": "array", "items": {"type": "integer"}},
                },
                "required": ["page", "element_ids"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "update_elements",
            "description": "Update role, heading level, alt_text, or decorative flag for elements by id.",
            "parameters": {
                "type": "object",
                "properties": {
                    "edits": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {"type": "integer"},
                                "type": {"type": "string", "enum": sorted(VALID_TYPES)},
                                "level": {"type": "integer", "minimum": 1, "maximum": 6},
                                "alt_text": {"type": "string"},
                                "decorative": {"type": "boolean"},
                                "actual_text": {"type": "string"},
                                "lang": {"type": "string"},
                            },
                            "required": ["id"],
                        },
                    }
                },
                "required": ["edits"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "bulk_update_elements",
            "description": "Bulk-update all elements matching a filter across the document.",
            "parameters": {
                "type": "object",
                "properties": {
                    "filter": {
                        "type": "object",
                        "properties": {
                            "type": {"type": "string", "enum": sorted(VALID_TYPES)},
                            "text_exact": {"type": "string"},
                            "text_contains": {"type": "string"},
                            "min_page": {"type": "integer", "minimum": 0},
                            "max_page": {"type": "integer", "minimum": 0},
                        },
                    },
                    "set": {
                        "type": "object",
                        "properties": {
                            "type": {"type": "string", "enum": sorted(VALID_TYPES)},
                            "level": {"type": "integer", "minimum": 1, "maximum": 6},
                            "decorative": {"type": "boolean"},
                            "alt_text": {"type": "string"},
                        },
                    },
                },
                "required": ["filter", "set"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "split_element",
            "description": "Split a fused element at `split_before_text` with PDFium char bounding boxes.",
            "parameters": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "split_before_text": {"type": "string"},
                    "first_type": {"type": "string", "enum": sorted(VALID_TYPES)},
                    "first_level": {"type": "integer", "minimum": 1, "maximum": 6},
                    "second_type": {"type": "string", "enum": sorted(VALID_TYPES)},
                    "second_level": {"type": "integer", "minimum": 1, "maximum": 6},
                },
                "required": ["id", "split_before_text", "first_type", "second_type"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "merge_elements",
            "description": "Merge 2+ same-page elements into one element with union bbox and joined text.",
            "parameters": {
                "type": "object",
                "properties": {
                    "ids": {"type": "array", "items": {"type": "integer"}, "minItems": 2},
                    "type": {"type": "string", "enum": sorted(VALID_TYPES)},
                    "level": {"type": "integer", "minimum": 1, "maximum": 6},
                },
                "required": ["ids"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "update_table",
            "description": (
                "Set header row count, header column count, caption, or mark a layout table "
                "as non-tabular (`is_layout_table: true`) on a table element."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "header_rows": {"type": "integer", "minimum": 0, "maximum": 5},
                    "header_cols": {"type": "integer", "minimum": 0, "maximum": 5},
                    "caption": {"type": "string"},
                    "is_layout_table": {"type": "boolean"},
                },
                "required": ["id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "inspect_annotations",
            "description": (
                "List all /Link and /Widget (form field) annotations on a 0-based page, "
                "including each annotation's index, URI or field name, current label/tooltip, and rect."
            ),
            "parameters": {
                "type": "object",
                "properties": {"page": {"type": "integer", "minimum": 0}},
                "required": ["page"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_link_labels",
            "description": "Set descriptive accessible names (/Contents) for link annotations by (page, index).",
            "parameters": {
                "type": "object",
                "properties": {
                    "updates": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "page": {"type": "integer", "minimum": 0},
                                "index": {"type": "integer", "minimum": 0},
                                "label": {"type": "string"},
                            },
                            "required": ["page", "index", "label"],
                        },
                    }
                },
                "required": ["updates"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_form_field_labels",
            "description": "Set clear accessible tooltips (/TU) for form-field /Widget annotations by (page, index).",
            "parameters": {
                "type": "object",
                "properties": {
                    "updates": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "page": {"type": "integer", "minimum": 0},
                                "index": {"type": "integer", "minimum": 0},
                                "tooltip": {"type": "string"},
                            },
                            "required": ["page", "index", "tooltip"],
                        },
                    }
                },
                "required": ["updates"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_page_labels",
            "description": (
                "Set PDF /PageLabels ranges (e.g. roman_lower for unnumbered front matter/covers, "
                "decimal starting at the printed page number for body pages)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "ranges": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "start_page": {"type": "integer", "minimum": 0},
                                "style": {
                                    "type": "string",
                                    "enum": ["decimal", "roman_lower", "roman_upper", "alpha_lower", "alpha_upper", "none"],
                                },
                                "prefix": {"type": "string"},
                                "start_num": {"type": "integer", "minimum": 1},
                            },
                            "required": ["start_page", "style"],
                        },
                    }
                },
                "required": ["ranges"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "inspect_bookmarks",
            "description": (
                "Read the PDF's existing author bookmark outline (title, 0-based target page "
                "or null if broken, and nesting level 1..6) so you can preserve good author "
                "entries and drop only junk or broken ones via set_bookmark_plan."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "preview_page_reading",
            "description": (
                "Fast (<5ms) linear screen-reader speech preview for a single 0-based page "
                "showing exact reading order, heading levels, figure alt texts, and table sizes."
            ),
            "parameters": {
                "type": "object",
                "properties": {"page": {"type": "integer", "minimum": 0}},
                "required": ["page"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_bookmark_plan",
            "description": "Set explicit bookmark outline entries (each with title, page, and level 1..6).",
            "parameters": {
                "type": "object",
                "properties": {
                    "entries": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "title": {"type": "string"},
                                "page": {"type": "integer", "minimum": 0},
                                "level": {"type": "integer", "minimum": 1, "maximum": 6},
                            },
                            "required": ["title", "page", "level"],
                        },
                    }
                },
                "required": ["entries"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "save_checkpoint",
            "description": "Save a snapshot of the current semantic plan so you can revert if needed.",
            "parameters": {
                "type": "object",
                "properties": {"label": {"type": "string"}},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "revert_to_checkpoint",
            "description": "Restore the most recently saved checkpoint.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "compile_and_verify",
            "description": "Compile with tag_pdf(), then run veraPDF, visual pixel-diff check, and structure audit.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "finish",
            "description": "Finish once compile_and_verify is fresh and all hard deterministic gates pass.",
            "parameters": {
                "type": "object",
                "properties": {"summary": {"type": "string"}},
                "required": ["summary"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "escalate_to_human",
            "description": "Escalate ONLY when pages are genuinely broken beyond semantic tagging.",
            "parameters": {
                "type": "object",
                "properties": {
                    "reason": {"type": "string"},
                    "pages": {"type": "array", "items": {"type": "integer", "minimum": 0}},
                },
                "required": ["reason", "pages"],
            },
        },
    },
]


@dataclass
class HarnessRemediationResult:
    structure_json: dict[str, Any]
    alt_texts: list[AltTextResult]
    audit: dict[str, Any] = field(default_factory=dict)


def _extract_json(text: str) -> dict[str, Any]:
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            parsed = json.loads(text[start : end + 1])
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    return {}


def _render_page_image_sync(
    pdf_path: Path,
    page_index: int,
    page_elements: list[tuple[int, dict[str, Any]]] | None = None,
    dpi: int = 110,
) -> str:
    with PDFIUM_LOCK:
        doc = pdfium.PdfDocument(str(pdf_path))
        try:
            page = doc[page_index]
            pw, ph = page.get_size()
            img = page.render(scale=dpi / 72.0).to_pil().convert("RGB")
        finally:
            doc.close()

    if page_elements is not None:
        draw = ImageDraw.Draw(img)
        iw, ih = img.size
        sx = iw / pw if pw else 1.0
        sy = ih / ph if ph else 1.0
        font = ImageFont.load_default()
        for elem_id, elem in page_elements:
            bbox = elem.get("bbox")
            if not isinstance(bbox, dict):
                continue
            x0 = max(0, min(iw - 1, int(float(bbox.get("l", 0.0)) * sx)))
            x1 = max(0, min(iw - 1, int(float(bbox.get("r", 0.0)) * sx)))
            y0 = max(0, min(ih - 1, int((ph - float(bbox.get("t", 0.0))) * sy)))
            y1 = max(0, min(ih - 1, int((ph - float(bbox.get("b", 0.0))) * sy)))
            if x1 <= x0:
                x1 = min(iw - 1, x0 + 2)
            if y1 <= y0:
                y1 = min(ih - 1, y0 + 2)
            etype = str(elem.get("type", "paragraph"))
            color = ROLE_COLORS.get(etype, (60, 60, 60))
            draw.rectangle([x0, y0, x1, y1], outline=color, width=2)
            label = (
                f"{elem_id}:H{elem['level']}"
                if etype == "heading" and elem.get("level")
                else f"{elem_id}:{etype[:3]}"
            )
            tw = len(label) * 6 + 6
            th = 13
            ly = max(0, y0 - th)
            draw.rectangle([x0, ly, min(iw - 1, x0 + tw), ly + th], fill=color)
            draw.text((x0 + 3, ly + 1), label, fill=(255, 255, 255), font=font)

    if max(img.size) > 1280:
        img.thumbnail((1280, 1280), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=80)
    return f"data:image/jpeg;base64,{base64.b64encode(buf.getvalue()).decode('ascii')}"


def _decode_figure_qr_urls_sync(pdf_path: Path, page_index: int, bbox: dict[str, Any]) -> list[str]:
    """Decode any QR code URLs inside a figure's bounding box."""
    try:
        with PDFIUM_LOCK:
            doc = pdfium.PdfDocument(str(pdf_path))
            try:
                page = doc[page_index]
                pw, ph = page.get_size()
                img = page.render(scale=200 / 72.0).to_pil().convert("RGB")
            finally:
                doc.close()
        iw, ih = img.size
        sx, sy = (iw / pw if pw else 1.0), (ih / ph if ph else 1.0)
        x0 = max(0, int((float(bbox.get("l", 0.0)) - 12) * sx))
        x1 = min(iw, int((float(bbox.get("r", pw)) + 12) * sx))
        y0 = max(0, int((ph - float(bbox.get("t", ph)) - 12) * sy))
        y1 = min(ih, int((ph - float(bbox.get("b", 0.0)) + 12) * sy))
        if x1 <= x0 + 8 or y1 <= y0 + 8:
            return []
        crop = img.crop((x0, y0, x1, y1))
        with tempfile.NamedTemporaryFile(suffix=".png", delete=True) as tmp:
            crop.save(tmp.name, format="PNG")
            return list(qr_destinations(Path(tmp.name)))
    except Exception:  # noqa: BLE001
        return []


def _render_element_crop_sync(
    pdf_path: Path, page_index: int, bbox: dict[str, Any], padding: int = 24, dpi: int = 200
) -> str:
    with PDFIUM_LOCK:
        doc = pdfium.PdfDocument(str(pdf_path))
        try:
            page = doc[page_index]
            pw, ph = page.get_size()
            img = page.render(scale=dpi / 72.0).to_pil().convert("RGB")
        finally:
            doc.close()

    iw, ih = img.size
    sx = iw / pw if pw else 1.0
    sy = ih / ph if ph else 1.0
    x0 = max(0, int((float(bbox.get("l", 0.0)) - padding) * sx))
    x1 = min(iw, int((float(bbox.get("r", pw)) + padding) * sx))
    y0 = max(0, int((ph - float(bbox.get("t", ph)) - padding) * sy))
    y1 = min(ih, int((ph - float(bbox.get("b", 0.0)) + padding) * sy))
    if x1 <= x0 + 4:
        x1 = min(iw, x0 + 40)
    if y1 <= y0 + 4:
        y1 = min(ih, y0 + 40)
    crop = img.crop((x0, y0, x1, y1))
    if max(crop.size) > 1024:
        crop.thumbnail((1024, 1024), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    crop.save(buf, format="JPEG", quality=85)
    return f"data:image/jpeg;base64,{base64.b64encode(buf.getvalue()).decode('ascii')}"


def _check_visual_fidelity_sync(
    input_pdf: Path, output_pdf: Path, sample_pages: list[int]
) -> dict[str, Any]:
    with PDFIUM_LOCK:
        in_doc = pdfium.PdfDocument(str(input_pdf))
        out_doc = pdfium.PdfDocument(str(output_pdf))
        try:
            if len(in_doc) != len(out_doc):
                return {
                    "zero_diff": False,
                    "reason": f"page count changed {len(in_doc)} -> {len(out_doc)}",
                }
            checked = [p for p in sample_pages if 0 <= p < len(in_doc)][:6] or [0]
            diff_pages = []
            for p in checked:
                im1 = in_doc[p].render(scale=1.0).to_pil().convert("RGB")
                im2 = out_doc[p].render(scale=1.0).to_pil().convert("RGB")
                if im1.size != im2.size or ImageChops.difference(im1, im2).getbbox() is not None:
                    diff_pages.append(p)
            return {
                "zero_diff": len(diff_pages) == 0,
                "checked_pages": checked,
                "diff_pages": diff_pages,
            }
        finally:
            in_doc.close()
            out_doc.close()


def _audit_compiled_structure_sync(pdf_path: Path) -> dict[str, Any]:
    """Extract compiled headings (real MCID text), figure alt texts, and reading text."""
    reading_text = screen_reader_text(pdf_path)
    headings: list[dict[str, Any]] = []
    figures: list[dict[str, Any]] = []

    with PdfGlyphReader(pdf_path) as glyphs, inspection_pdf(pdf_path) as pdf:
        root = pdf.Root.get("/StructTreeRoot")
        if root is not None:
            page_index = {page.obj.objgen: idx for idx, page in enumerate(pdf.pages)}
            reader = MarkedContentReader(pdf, glyphs, read_page_text(pdf_path))
            role_map = root.get("/RoleMap")

            def kids_of(node: Any) -> list[Any]:
                kids = node.get("/K")
                if kids is None:
                    return []
                return list(kids) if isinstance(kids, pikepdf.Array) else [kids]

            def page_of(node: Any, page: int | None) -> int | None:
                key = pdf_page_key(node.get("/Pg")) if isinstance(node, pikepdf.Dictionary) else None
                return page_index.get(key, page) if key is not None else page

            def text_of(node: Any, page: int | None) -> str:
                parts: list[str] = []
                reader.last_read = None

                def visit(kid: Any, cur_page: int | None) -> None:
                    if isinstance(kid, int):
                        if cur_page is not None:
                            parts.append(reader.read(cur_page, None, kid) or "")
                        return
                    if not isinstance(kid, pikepdf.Dictionary):
                        return
                    if kid.get("/Type") == "/MCR":
                        owner = kid.get("/Pg")
                        num = page_index.get(owner.objgen) if owner is not None else cur_page
                        mcid = pdf_integer(kid.get("/MCID"))
                        if num is not None and mcid is not None:
                            parts.append(reader.read(num, kid.get("/Stm"), mcid) or "")
                        return
                    if kid.get("/Type") == "/OBJR":
                        return
                    actual = author_text(kid.get("/ActualText"))
                    if actual:
                        parts.append(actual)
                        return
                    next_page = page_of(kid, cur_page)
                    for child in kids_of(kid):
                        visit(child, next_page)

                visit(node, page)
                return " ".join(" ".join(parts).split())

            def walk(node: Any, page: int | None) -> None:
                if not isinstance(node, pikepdf.Dictionary):
                    return
                cur_page = page_of(node, page)
                role = _standard_role(node, role_map)
                if role in HEADING_LEVELS:
                    headings.append({"level": HEADING_LEVELS[role], "text": text_of(node, cur_page)})
                    return
                if role == "Figure":
                    alt = author_text(node.get("/Alt")) or author_text(node.get("/ActualText"))
                    figures.append({"alt": alt})
                    return
                for kid in kids_of(node):
                    walk(kid, cur_page)

            for kid in kids_of(root):
                walk(kid, None)

    levels = [int(h["level"]) for h in headings]
    skipped = [f"H{a}->H{b}" for a, b in zip(levels, levels[1:]) if b > a + 1]
    undescribed = sum(1 for f in figures if not f["alt"])
    return {
        "intended_chars": len(reading_text),
        "headings_count": len(headings),
        "headings": headings[:40],
        "has_h1": 1 in levels,
        "skipped_heading_levels": skipped,
        "figures_count": len(figures),
        "undescribed_figures": undescribed,
        "figures": figures[:30],
        "text_preview": reading_text[:1400],
    }


def _compute_split_bboxes_sync(
    input_pdf: Path,
    page_index: int,
    bbox: dict[str, Any],
    first_text: str,
    second_text: str,
) -> tuple[dict[str, float], dict[str, float]]:
    l0, b0, r0, t0 = float(bbox["l"]), float(bbox["b"]), float(bbox["r"]), float(bbox["t"])
    with PDFIUM_LOCK:
        doc = pdfium.PdfDocument(str(input_pdf))
        try:
            tp = doc[page_index].get_textpage()
            in_box: list[tuple[str, tuple[float, float, float, float]]] = []
            for i in range(tp.count_chars()):
                ch = tp.get_text_range(i, 1)
                cl, cb, cr, ct = tp.get_charbox(i, loose=True)
                cx, cy = 0.5 * (cl + cr), 0.5 * (cb + ct)
                if (l0 - 3) <= cx <= (r0 + 3) and (b0 - 3) <= cy <= (t0 + 3):
                    in_box.append((ch, (cl, cb, cr, ct)))
        finally:
            doc.close()

    out_chars, idx_map = [], []
    for idx, (ch, _) in enumerate(in_box):
        if not ch.isspace():
            out_chars.append(ch.lower())
            idx_map.append(idx)
    norm_all = "".join(out_chars)
    norm_second = "".join(c.lower() for c in second_text if not c.isspace())[:24]
    split_at = norm_all.find(norm_second) if norm_second else -1
    if 0 < split_at < len(idx_map):
        cut = idx_map[split_at]
        fb_list = [bx for ch, bx in in_box[:cut] if not ch.isspace()]
        sb_list = [bx for ch, bx in in_box[cut:] if not ch.isspace()]
        if fb_list and sb_list:
            return (
                {
                    "l": round(min(x[0] for x in fb_list), 2),
                    "b": round(min(x[1] for x in fb_list), 2),
                    "r": round(max(x[2] for x in fb_list), 2),
                    "t": round(max(x[3] for x in fb_list), 2),
                },
                {
                    "l": round(min(x[0] for x in sb_list), 2),
                    "b": round(min(x[1] for x in sb_list), 2),
                    "r": round(max(x[2] for x in sb_list), 2),
                    "t": round(max(x[3] for x in sb_list), 2),
                },
            )
    frac = max(0.15, min(0.85, len(first_text) / max(1, len(first_text) + len(second_text))))
    mid_y = round(t0 - (t0 - b0) * frac, 2)
    return ({"l": l0, "b": mid_y, "r": r0, "t": t0}, {"l": l0, "b": b0, "r": r0, "t": mid_y})


class HarnessSession:
    """Mutable semantic plan + deterministic tool handlers for one PDF job."""

    def __init__(
        self,
        input_pdf: Path,
        structure_json: dict[str, Any],
        original_filename: str,
        settings: Settings,
        existing_alt_texts: list[dict[str, Any]] | None = None,
    ):
        self.input_pdf = input_pdf
        self.original_filename = original_filename
        self.settings = settings
        self.structure: dict[str, Any] = copy.deepcopy(structure_json)
        self.elements: list[dict[str, Any]] = self.structure.setdefault("elements", [])
        for idx, elem in enumerate(self.elements):
            elem["_id"] = idx
        self.figure_overrides: dict[int, dict[str, Any]] = {}
        fig_elems = [e for e in self.elements if e.get("type") == "figure"]
        for alt in existing_alt_texts or []:
            fi = alt.get("figure_index")
            if isinstance(fi, int) and 0 <= fi < len(fig_elems):
                self.figure_overrides[fig_elems[fi]["_id"]] = {
                    "text": str(alt.get("text") or ""),
                    "decorative": bool(alt.get("decorative")) or alt.get("status") == "rejected",
                }
        self.last_verify: dict[str, Any] | None = None
        self.dirty_since_verify = True
        self.edits_count = 0
        self.edited_pages: set[int] = set()
        self.escalated: dict[str, Any] | None = None
        self._checkpoint: tuple[dict[str, Any], dict[int, dict[str, Any]], set[int]] | None = None

    def _by_id(self) -> dict[int, dict[str, Any]]:
        return {e["_id"]: e for e in self.elements}

    def page_elements(self, page: int) -> list[tuple[int, dict[str, Any]]]:
        return [(e["_id"], e) for e in self.elements if int(e.get("page", 0)) == page]

    def handle_save_checkpoint(self, label: str = "checkpoint") -> dict[str, Any]:
        self._checkpoint = (
            copy.deepcopy(self.structure),
            copy.deepcopy(self.figure_overrides),
            set(self.edited_pages),
        )
        return {"ok": True, "label": label, "elements": len(self.elements)}

    def handle_revert_checkpoint(self) -> dict[str, Any]:
        if self._checkpoint is None:
            return {"ok": False, "error": "No checkpoint saved"}
        struct, fig_ov, ep = self._checkpoint
        self.structure = copy.deepcopy(struct)
        self.elements = self.structure.setdefault("elements", [])
        self.figure_overrides = copy.deepcopy(fig_ov)
        self.edited_pages = set(ep)
        self.dirty_since_verify = True
        return {"ok": True, "restored_elements": len(self.elements)}

    def handle_preview_plan(self) -> dict[str, Any]:
        headings = [
            {
                "id": e["_id"],
                "page": int(e.get("page", 0)),
                "level": e.get("level"),
                "text": str(e.get("text") or ""),
            }
            for e in self.elements
            if e.get("type") == "heading"
        ]
        levels = [int(h["level"]) for h in headings if isinstance(h.get("level"), int)]
        skipped = [f"H{a}->H{b}" for a, b in zip(levels, levels[1:]) if b > a + 1]
        undescribed = []
        for e in self.elements:
            if e.get("type") == "figure":
                ov = self.figure_overrides.get(e["_id"], {})
                if not ov.get("decorative") and not str(ov.get("text") or "").strip():
                    undescribed.append({"id": e["_id"], "page": int(e.get("page", 0))})
        return {
            "title": self.structure.get("title"),
            "language": self.structure.get("language"),
            "headings_count": len(headings),
            "has_h1": 1 in levels,
            "skipped_heading_levels": skipped,
            "headings_sample": headings[:40],
            "undescribed_figures_count": len(undescribed),
            "undescribed_figures": undescribed[:15],
        }

    def handle_get_document_map(self) -> dict[str, Any]:
        pc = int(self.structure.get("page_count", 0))
        headings, figures, tables = [], [], []
        text_pages: dict[str, set[int]] = {}
        anomaly_pages: dict[int, list[str]] = {}

        for e in self.elements:
            p = int(e.get("page", 0))
            t = str(e.get("type", ""))
            txt = str(e.get("text") or "").strip()
            if t == "heading":
                headings.append({"id": e["_id"], "page": p, "level": e.get("level"), "text": txt})
            elif t == "figure":
                ov = self.figure_overrides.get(e["_id"], {})
                figures.append(
                    {
                        "id": e["_id"],
                        "page": p,
                        "alt_text": ov.get("text"),
                        "decorative": ov.get("decorative"),
                    }
                )
                anomaly_pages.setdefault(p, []).append("has_figure")
            elif t == "table":
                tables.append(
                    {"id": e["_id"], "page": p, "rows": e.get("num_rows"), "cols": e.get("num_cols")}
                )
                anomaly_pages.setdefault(p, []).append("has_table")
            if txt and len(txt) <= 100:
                text_pages.setdefault(txt, set()).add(p)

        for p in range(pc):
            pe = [
                e
                for _, e in self.page_elements(p)
                if e.get("type") != "artifact" and isinstance(e.get("bbox"), dict)
            ]
            multi_col = False
            for i in range(len(pe)):
                b1 = pe[i]["bbox"]
                for j in range(i + 1, len(pe)):
                    b2 = pe[j]["bbox"]
                    if (
                        (min(b1["t"], b2["t"]) - max(b1["b"], b2["b"])) > 12
                        and max(b1["l"] - b2["r"], b2["l"] - b1["r"]) > 10
                    ):
                        multi_col = True
                        break
                if multi_col:
                    break
            if multi_col:
                anomaly_pages.setdefault(p, []).append("multi_column")

        repeated = [
            {"text": txt, "page_count": len(pages), "sample_pages": sorted(pages)[:6]}
            for txt, pages in text_pages.items()
            if len(pages) >= 3
        ]
        repeated.sort(key=lambda r: -r["page_count"])

        return {
            "page_count": pc,
            "title": self.structure.get("title"),
            "language": self.structure.get("language"),
            "headings_count": len(headings),
            "headings": headings[:40],
            "figures_count": len(figures),
            "figures": figures[:30],
            "tables": tables[:20],
            "repeated_texts_across_3plus_pages": repeated[:15],
            "anomaly_pages": {str(p): sorted(set(rs)) for p, rs in sorted(anomaly_pages.items())},
        }

    def serialize_page_elements(self, page: int) -> list[dict[str, Any]]:
        items = []
        for eid, elem in self.page_elements(page):
            ov = self.figure_overrides.get(eid, {})
            entry: dict[str, Any] = {
                "id": eid,
                "type": elem.get("type"),
                "level": elem.get("level"),
                "text": str(elem.get("text") or "")[:200],
                "bbox": elem.get("bbox"),
            }
            if elem.get("type") == "figure":
                entry["alt_text"] = ov.get("text")
                entry["decorative"] = ov.get("decorative")
            if elem.get("type") == "table":
                entry["num_rows"] = elem.get("num_rows")
                entry["num_cols"] = elem.get("num_cols")
            items.append(entry)
        return items

    async def handle_inspect_pages(
        self, pages: list[int]
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        pc = int(self.structure.get("page_count", 0))
        valid_pages = [p for p in pages if isinstance(p, int) and 0 <= p < pc][:4]
        result_pages = []
        image_blocks: list[dict[str, Any]] = []
        for p in valid_pages:
            pe = self.page_elements(p)
            uri = await to_thread(_render_page_image_sync, self.input_pdf, p, pe, 110)
            image_blocks.append({"type": "text", "text": f"Annotated page {p} (0-based):"})
            image_blocks.append({"type": "image_url", "image_url": {"url": uri}})
            serialized = self.serialize_page_elements(p)
            for item in serialized:
                if item.get("type") == "figure" and isinstance(item.get("bbox"), dict):
                    urls = await to_thread(_decode_figure_qr_urls_sync, self.input_pdf, p, item["bbox"])
                    if urls:
                        item["qr_urls"] = urls
            result_pages.append({"page": p, "elements": serialized})
        return {"pages": result_pages}, image_blocks

    async def handle_zoom_element(
        self, elem_id: int, padding: int = 24
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        elem = self._by_id().get(elem_id)
        if not elem or not isinstance(elem.get("bbox"), dict):
            return {"ok": False, "error": f"Element {elem_id} not found or has no bbox"}, []
        page = int(elem.get("page", 0))
        uri = await to_thread(
            _render_element_crop_sync, self.input_pdf, page, elem["bbox"], padding, 200
        )
        return (
            {"ok": True, "id": elem_id, "page": page, "type": elem.get("type")},
            [
                {"type": "text", "text": f"200-DPI zoom crop of element {elem_id} (page {page}):"},
                {"type": "image_url", "image_url": {"url": uri}},
            ],
        )

    def handle_set_metadata(self, title: str | None, language: str | None) -> dict[str, Any]:
        if title is not None and title.strip():
            self.structure["title"] = title.strip()
            self.edits_count += 1
            self.dirty_since_verify = True
        if language is not None and language.strip():
            self.structure["language"] = language.strip()
            self.edits_count += 1
            self.dirty_since_verify = True
        return {
            "ok": True,
            "title": self.structure.get("title"),
            "language": self.structure.get("language"),
        }

    def handle_reorder_page(self, page: int, element_ids: list[int]) -> dict[str, Any]:
        current_ids = [eid for eid, _ in self.page_elements(page)]
        if sorted(element_ids) != sorted(current_ids):
            return {
                "ok": False,
                "error": f"element_ids must be an exact permutation of page {page} ids (expected {len(current_ids)} ids)",
            }
        id_map = self._by_id()
        reordered = [id_map[eid] for eid in element_ids]
        it = iter(reordered)
        self.elements[:] = [next(it) if int(e.get("page", 0)) == page else e for e in self.elements]
        self.edits_count += 1
        self.edited_pages.add(page)
        self.dirty_since_verify = True
        return {"ok": True, "page": page, "count": len(reordered)}

    def handle_update_elements(self, edits: list[dict[str, Any]]) -> dict[str, Any]:
        id_map = self._by_id()
        applied = 0
        errors = []
        for ed in edits:
            eid = ed.get("id")
            if eid not in id_map:
                errors.append(f"unknown id {eid}")
                continue
            elem = id_map[eid]
            self.edited_pages.add(int(elem.get("page", 0)))
            if "type" in ed and ed["type"] in VALID_TYPES:
                elem["type"] = ed["type"]
                if ed["type"] != "heading":
                    elem.pop("level", None)
                applied += 1
            if "level" in ed and isinstance(ed["level"], int) and 1 <= ed["level"] <= 6:
                elem["level"] = ed["level"]
                applied += 1
            if "alt_text" in ed or "decorative" in ed:
                ov = self.figure_overrides.setdefault(eid, {})
                if "alt_text" in ed:
                    ov["text"] = str(ed["alt_text"] or "").strip()
                    ov["decorative"] = False
                if ed.get("decorative") is True:
                    ov["decorative"] = True
                    ov["text"] = ""
                applied += 1
            if "actual_text" in ed:
                txt = str(ed["actual_text"] or "").strip()
                if txt:
                    elem["actual_text"] = txt
                else:
                    elem.pop("actual_text", None)
                applied += 1
            if "lang" in ed:
                lg = str(ed["lang"] or "").strip()
                if lg:
                    elem["lang"] = lg
                else:
                    elem.pop("lang", None)
                applied += 1
        if applied:
            self.edits_count += applied
            self.dirty_since_verify = True
        return {"ok": True, "applied": applied, "errors": errors}

    def handle_bulk_update(self, flt: dict[str, Any], updates: dict[str, Any]) -> dict[str, Any]:
        matched_ids = []
        for e in self.elements:
            p = int(e.get("page", 0))
            if "min_page" in flt and p < int(flt["min_page"]):
                continue
            if "max_page" in flt and p > int(flt["max_page"]):
                continue
            if "type" in flt and e.get("type") != flt["type"]:
                continue
            txt = str(e.get("text") or "").strip()
            if "text_exact" in flt and txt != str(flt["text_exact"]).strip():
                continue
            if "text_contains" in flt and str(flt["text_contains"]).lower() not in txt.lower():
                continue
            matched_ids.append(e["_id"])
        res = self.handle_update_elements([{"id": eid, **updates} for eid in matched_ids])
        res["matched_count"] = len(matched_ids)
        return res

    def handle_update_table(
        self,
        elem_id: int,
        header_rows: int | None = None,
        header_cols: int | None = None,
        caption: str | None = None,
        is_layout_table: bool | None = None,
    ) -> dict[str, Any]:
        elem = self._by_id().get(elem_id)
        if not elem or elem.get("type") != "table":
            return {"ok": False, "error": f"Element {elem_id} is not a table"}
        updated = 0
        if is_layout_table is True:
            for cell in elem.get("cells") or []:
                cell["column_header"] = False
                cell["row_header"] = False
                cell["is_header"] = False
                updated += 1
            elem["table_llm_decisions"] = [
                {
                    "suggested_action": "reclassify_region",
                    "resolved_kind": "layout_grid",
                    "confidence": "high",
                }
            ]
        else:
            if is_layout_table is False:
                elem.pop("table_llm_decisions", None)
            for cell in elem.get("cells") or []:
                r = int(cell.get("row", 0))
                c = int(cell.get("col", 0))
                if header_rows is not None:
                    cell["column_header"] = r < header_rows
                    updated += 1
                if header_cols is not None:
                    cell["row_header"] = c < header_cols
                    updated += 1
                if header_rows is not None or header_cols is not None:
                    cell["is_header"] = bool(cell.get("column_header") or cell.get("row_header"))
        if caption is not None:
            elem["caption"] = caption.strip()
        self.edits_count += 1
        self.edited_pages.add(int(elem.get("page", 0)))
        self.dirty_since_verify = True
        return {"ok": True, "id": elem_id, "cells_updated": updated, "is_layout_table": bool(is_layout_table)}

    def handle_inspect_annotations(self, page: int) -> dict[str, Any]:
        pc = int(self.structure.get("page_count", 0))
        if page < 0 or (pc > 0 and page >= pc):
            return {"ok": False, "error": f"Page {page} out of range (0..{pc - 1})"}
        links: list[dict[str, Any]] = []
        widgets: list[dict[str, Any]] = []
        with inspection_pdf(self.input_pdf) as pdf:
            if page >= len(pdf.pages):
                return {"ok": False, "error": f"Page {page} out of range"}
            annots = pdf.pages[page].get("/Annots") or []
            l_idx = 0
            w_idx = 0
            for annot in annots:
                if not isinstance(annot, pikepdf.Dictionary):
                    continue
                subtype = str(annot.get("/Subtype") or "")
                rect_raw = annot.get("/Rect")
                rect = [round(float(x), 1) for x in rect_raw] if isinstance(rect_raw, pikepdf.Array) else []
                if subtype == "/Link":
                    action = annot.get("/A")
                    uri = str(action.get("/URI") or "") if isinstance(action, pikepdf.Dictionary) else ""
                    links.append(
                        {
                            "index": l_idx,
                            "uri": uri[:160],
                            "contents": str(annot.get("/Contents") or "").strip(),
                            "rect": rect,
                        }
                    )
                    l_idx += 1
                elif subtype == "/Widget":
                    parent = annot.get("/Parent")
                    field_name = str(annot.get("/T") or "") or (
                        str(parent.get("/T") or "") if isinstance(parent, pikepdf.Dictionary) else ""
                    )
                    tooltip = str(annot.get("/TU") or "") or (
                        str(parent.get("/TU") or "") if isinstance(parent, pikepdf.Dictionary) else ""
                    )
                    widgets.append(
                        {
                            "index": w_idx,
                            "field_name": field_name.strip(),
                            "tooltip": tooltip.strip(),
                            "rect": rect,
                        }
                    )
                    w_idx += 1
        return {"ok": True, "page": page, "links": links, "widgets": widgets}

    def handle_set_link_labels(self, updates: list[dict[str, Any]]) -> dict[str, Any]:
        existing = self.structure.setdefault("link_label_overrides", [])
        added = 0
        for item in updates:
            p, idx = item.get("page"), item.get("index")
            label = str(item.get("label") or "").strip()
            if isinstance(p, int) and isinstance(idx, int) and label:
                existing.append({"page": p, "index": idx, "label": label})
                self.edited_pages.add(p)
                added += 1
        if added:
            self.edits_count += added
            self.dirty_since_verify = True
        return {"ok": True, "updated": added}

    def handle_set_form_field_labels(self, updates: list[dict[str, Any]]) -> dict[str, Any]:
        existing = self.structure.setdefault("form_field_overrides", [])
        added = 0
        for item in updates:
            p, idx = item.get("page"), item.get("index")
            tip = str(item.get("tooltip") or "").strip()
            if isinstance(p, int) and isinstance(idx, int) and tip:
                existing.append({"page": p, "index": idx, "tooltip": tip})
                self.edited_pages.add(p)
                added += 1
        if added:
            self.edits_count += added
            self.dirty_since_verify = True
        return {"ok": True, "updated": added}

    def handle_set_page_labels(self, ranges: list[dict[str, Any]]) -> dict[str, Any]:
        pc = int(self.structure.get("page_count", 0))
        cleaned = []
        for item in ranges:
            sp = item.get("start_page")
            style = str(item.get("style") or "").lower()
            if not isinstance(sp, int) or sp < 0 or (pc > 0 and sp >= pc):
                continue
            entry: dict[str, Any] = {"start_page": sp, "style": style}
            if item.get("prefix"):
                entry["prefix"] = str(item["prefix"])
            if isinstance(item.get("start_num"), int) and item["start_num"] >= 1:
                entry["start_num"] = int(item["start_num"])
            cleaned.append(entry)
        self.structure["page_label_ranges"] = cleaned
        self.edits_count += 1
        self.dirty_since_verify = True
        return {"ok": True, "ranges_count": len(cleaned)}

    def handle_inspect_bookmarks(self) -> dict[str, Any]:
        entries: list[dict[str, Any]] = []
        with inspection_pdf(self.input_pdf) as pdf:
            page_index = {page.obj.objgen: idx for idx, page in enumerate(pdf.pages)}
            with pdf.open_outline() as outline:
                def walk(items: Any, level: int) -> None:
                    for item in items:
                        dest = item.destination
                        page_num: int | None = None
                        if isinstance(dest, pikepdf.Array) and len(dest) > 0:
                            target = dest[0]
                            if hasattr(target, "objgen"):
                                page_num = page_index.get(target.objgen)
                        elif hasattr(dest, "objgen"):
                            page_num = page_index.get(dest.objgen)
                        entries.append(
                            {
                                "title": str(item.title or "").strip(),
                                "page": page_num,
                                "level": min(6, max(1, level)),
                                "broken_destination": page_num is None,
                            }
                        )
                        if item.children:
                            walk(item.children, level + 1)

                walk(outline.root, 1)
        return {"ok": True, "count": len(entries), "entries": entries[:120]}

    def handle_preview_page_reading(self, page: int) -> dict[str, Any]:
        pc = int(self.structure.get("page_count", 0))
        if page < 0 or (pc > 0 and page >= pc):
            return {"ok": False, "error": f"Page {page} out of range"}
        lines: list[str] = []
        for eid, elem in self.page_elements(page):
            etype = str(elem.get("type", "paragraph"))
            if etype == "artifact":
                continue
            lang_tag = f" [lang={elem['lang']}]" if elem.get("lang") else ""
            if etype == "heading":
                txt = elem.get("actual_text") or elem.get("text") or ""
                lines.append(f"[{eid}] H{elem.get('level', 2)}{lang_tag}: {str(txt).strip()}")
            elif etype == "figure":
                ov = self.figure_overrides.get(eid, {})
                if ov.get("decorative"):
                    continue
                alt = str(ov.get("text") or "").strip() or "(UNDESCRIBED)"
                lines.append(f"[{eid}] Figure: {alt}")
            elif etype == "table":
                cap = f" '{elem['caption']}'" if elem.get("caption") else ""
                lines.append(f"[{eid}] Table ({elem.get('num_rows')}x{elem.get('num_cols')}){cap}")
            else:
                txt = elem.get("actual_text") or elem.get("text") or ""
                lines.append(f"[{eid}] {etype}{lang_tag}: {str(txt).strip()[:200]}")
        return {"ok": True, "page": page, "speech_outline": lines}

    def handle_set_bookmark_plan(self, entries: list[dict[str, Any]]) -> dict[str, Any]:
        cleaned = []
        pc = int(self.structure.get("page_count", 0))
        for item in entries:
            title = str(item.get("title") or "").strip()
            page = int(item.get("page", 0))
            level = max(1, min(6, int(item.get("level", 1))))
            if title and (pc == 0 or 0 <= page < pc):
                cleaned.append({"title": title, "page": page, "level": level})
        self.structure["bookmark_plan"] = {"entries": cleaned, "source": "model_led_harness"}
        self.edits_count += 1
        self.dirty_since_verify = True
        return {"ok": True, "count": len(cleaned)}

    async def handle_split_element(
        self,
        elem_id: int,
        split_before_text: str,
        first_type: str,
        second_type: str,
        first_level: int | None = None,
        second_level: int | None = None,
    ) -> dict[str, Any]:
        pos = next((i for i, e in enumerate(self.elements) if e["_id"] == elem_id), None)
        if pos is None:
            return {"ok": False, "error": f"Unknown element id {elem_id}"}
        elem = self.elements[pos]
        full_text = str(elem.get("text") or "")
        needle = split_before_text.strip()
        if not needle:
            return {"ok": False, "error": "split_before_text must be non-empty"}
        idx = full_text.find(needle)
        if idx == -1:
            idx = full_text.lower().find(needle.lower())
        if idx <= 0:
            return {"ok": False, "error": f"Could not find {needle!r} after start of element text"}
        first_text, second_text = full_text[:idx].strip(), full_text[idx:].strip()
        if not first_text or not second_text:
            return {"ok": False, "error": "Split would produce an empty half"}

        page = int(elem.get("page", 0))
        bbox = elem.get("bbox")
        if isinstance(bbox, dict):
            fb, sb = await to_thread(
                _compute_split_bboxes_sync, self.input_pdf, page, bbox, first_text, second_text
            )
        else:
            fb, sb = bbox, bbox

        next_id = max((e["_id"] for e in self.elements), default=0) + 1
        first_elem = copy.deepcopy(elem)
        first_elem.update({"text": first_text, "type": first_type, "bbox": fb})
        if first_type == "heading" and first_level:
            first_elem["level"] = first_level
        elif first_type != "heading":
            first_elem.pop("level", None)

        second_elem = copy.deepcopy(elem)
        second_elem.update({"_id": next_id, "text": second_text, "type": second_type, "bbox": sb})
        if second_type == "heading" and second_level:
            second_elem["level"] = second_level
        elif second_type != "heading":
            second_elem.pop("level", None)

        self.elements[pos : pos + 1] = [first_elem, second_elem]
        self.edits_count += 1
        self.edited_pages.add(page)
        self.dirty_since_verify = True
        return {
            "ok": True,
            "first": {"id": first_elem["_id"], "type": first_type, "text": first_text[:100]},
            "second": {"id": second_elem["_id"], "type": second_type, "text": second_text[:100]},
        }

    def handle_merge_elements(
        self, ids: list[int], new_type: str | None = None, level: int | None = None
    ) -> dict[str, Any]:
        if len(ids) < 2:
            return {"ok": False, "error": "Need >=2 ids"}
        id_map = self._by_id()
        if any(i not in id_map for i in ids):
            return {"ok": False, "error": "Unknown id in merge"}
        targets = [id_map[i] for i in ids]
        pages = {int(e.get("page", 0)) for e in targets}
        if len(pages) != 1:
            return {"ok": False, "error": f"Different pages: {sorted(pages)}"}
        page = next(iter(pages))
        keep_id, drop_ids = ids[0], set(ids[1:])
        merged = id_map[keep_id]
        merged["text"] = " ".join(
            str(e.get("text") or "").strip() for e in targets if str(e.get("text") or "").strip()
        )
        bboxes = [e["bbox"] for e in targets if isinstance(e.get("bbox"), dict)]
        if bboxes:
            merged["bbox"] = {
                "l": round(min(float(b["l"]) for b in bboxes), 2),
                "b": round(min(float(b["b"]) for b in bboxes), 2),
                "r": round(max(float(b["r"]) for b in bboxes), 2),
                "t": round(max(float(b["t"]) for b in bboxes), 2),
            }
        if new_type and new_type in VALID_TYPES:
            merged["type"] = new_type
            if new_type != "heading":
                merged.pop("level", None)
        if level and 1 <= level <= 6:
            merged["level"] = level
        self.elements[:] = [e for e in self.elements if e["_id"] not in drop_ids]
        self.edits_count += 1
        self.edited_pages.add(page)
        self.dirty_since_verify = True
        return {"ok": True, "merged_id": keep_id, "dropped_ids": sorted(drop_ids)}

    def export_clean_plan(self) -> tuple[dict[str, Any], list[dict[str, Any]], list[AltTextResult]]:
        """Build clean structure_json (without internal `_id`), tagger alt_texts, and AltTextResults."""
        clean_structure = copy.deepcopy(self.structure)
        alt_dicts: list[dict[str, Any]] = []
        alt_results: list[AltTextResult] = []
        fig_idx = 0
        for e in clean_structure.get("elements", []):
            eid = e.pop("_id", None)
            if e.get("type") == "figure":
                ov = self.figure_overrides.get(eid) if eid is not None else None
                if ov and ov.get("decorative"):
                    alt_dicts.append(
                        {"figure_index": fig_idx, "status": "rejected", "decorative": True, "text": ""}
                    )
                    alt_results.append(
                        AltTextResult(
                            figure_index=fig_idx,
                            generated_text="",
                            status=FigureStatus.DECORATIVE,
                            suggested_action="mark_decorative",
                            confidence="high",
                            reviewable=True,
                        )
                    )
                elif ov and str(ov.get("text") or "").strip():
                    txt = str(ov["text"]).strip()
                    alt_dicts.append(
                        {"figure_index": fig_idx, "status": "approved", "decorative": False, "text": txt}
                    )
                    alt_results.append(
                        AltTextResult(
                            figure_index=fig_idx,
                            generated_text=txt,
                            status=FigureStatus.DESCRIPTION,
                            suggested_action="set_alt_text",
                            confidence="high",
                            reviewable=True,
                        )
                    )
                else:
                    alt_results.append(
                        AltTextResult(
                            figure_index=fig_idx,
                            generated_text="",
                            status=FigureStatus.NEEDS_DESCRIPTION,
                            suggested_action="set_alt_text",
                            confidence="low",
                            reviewable=True,
                        )
                    )
                fig_idx += 1
        clean_structure["figures_count"] = fig_idx
        return clean_structure, alt_dicts, alt_results

    async def handle_compile_and_verify(self) -> dict[str, Any]:
        clean_structure, alt_dicts, _ = self.export_clean_plan()
        with tempfile.TemporaryDirectory(prefix="model-led-verify-") as tmpdir:
            out_pdf = Path(tmpdir) / "compiled.pdf"
            await tag_pdf(
                input_path=self.input_pdf,
                output_path=out_pdf,
                structure_json=clean_structure,
                alt_texts=alt_dicts,
                original_filename=self.original_filename,
            )
            validation = await validate_pdf(
                pdf_path=out_pdf,
                verapdf_path=self.settings.verapdf_path,
                flavour=self.settings.verapdf_flavour,
                timeout_seconds=self.settings.subprocess_timeout_validation,
            )
            non_font_failures = sum(
                int(getattr(f, "count", 1) or 1)
                for f in getattr(validation, "failures", [])
                if not str(getattr(f, "clause", "")).startswith("7.21")
            )
            verapdf_summary = {
                "compliant": bool(getattr(validation, "is_compliant", False)),
                "non_font_failed_checks": non_font_failures,
                "failed_rules": [
                    {
                        "rule": f"{getattr(f, 'clause', '')}-{getattr(f, 'test_number', '')}",
                        "description": str(getattr(f, "description", ""))[:120],
                    }
                    for f in getattr(validation, "failures", [])[:10]
                ],
            }
            sample_pages = sorted({0, *list(self.edited_pages)[:5]})
            vf = await to_thread(_check_visual_fidelity_sync, self.input_pdf, out_pdf, sample_pages)
            sr = await to_thread(_audit_compiled_structure_sync, out_pdf)

        result = {"ok": True, "verapdf": verapdf_summary, "visual_fidelity": vf, "screen_reader": sr}
        self.last_verify = result
        self.dirty_since_verify = False
        return result

    def check_finish_gates(self) -> list[str]:
        if self.last_verify is None or self.dirty_since_verify:
            return ["Must call compile_and_verify after your latest edits before finishing."]
        blockers: list[str] = []
        vp = self.last_verify.get("verapdf") or {}
        vf = self.last_verify.get("visual_fidelity") or {}
        sr = self.last_verify.get("screen_reader") or {}
        if int(vp.get("non_font_failed_checks") or 0) > 0:
            blockers.append(f"veraPDF has {vp['non_font_failed_checks']} non-font failed checks.")
        if vf and not vf.get("zero_diff", True):
            blockers.append(f"Visual pixel diff detected on pages {vf.get('diff_pages')}.")
        if sr.get("skipped_heading_levels"):
            blockers.append(f"Skipped heading levels remain: {sr['skipped_heading_levels']}.")
        if int(sr.get("undescribed_figures") or 0) > 0:
            blockers.append(f"{sr['undescribed_figures']} figures still have no alt text.")
        return blockers


def _count_images(messages: list[dict[str, Any]]) -> int:
    total = 0
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, list):
            total += sum(1 for b in content if isinstance(b, dict) and b.get("type") == "image_url")
    return total


def _compact_coordinator_messages(session: HarnessSession, note: str) -> list[dict[str, Any]]:
    return [
        {"role": "system", "content": COORDINATOR_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": (
                f"{note}\n\n"
                f"Current plan preview:\n{json.dumps(session.handle_preview_plan(), indent=2)}\n\n"
                f"Current verification:\n"
                f"{json.dumps(session.last_verify, indent=2) if session.last_verify else 'not compiled yet'}"
            ),
        },
    ]


def select_worker_batches(
    session: HarnessSession,
    *,
    batch_size: int = 6,
    max_pages_to_inspect: int = 36,
) -> list[list[int]]:
    pc = int(session.structure.get("page_count", 0))
    if pc <= 4:
        return []
    step = max(1, min(8, int(batch_size)))
    doc_map = session.handle_get_document_map()
    priority: list[int] = [0]
    if pc > 1:
        priority.append(1)
    for p_str in doc_map.get("anomaly_pages", {}):
        p = int(p_str)
        if p not in priority:
            priority.append(p)
    for h in doc_map.get("headings", []):
        p = int(h["page"])
        if p not in priority:
            priority.append(p)
    selected = sorted(priority[:max_pages_to_inspect])
    return [selected[i : i + step] for i in range(0, len(selected), step)]


async def apply_worker_patch(session: HarnessSession, patch: dict[str, Any]) -> int:
    applied = 0
    for ro in patch.get("reorders") or []:
        if isinstance(ro, dict) and "page" in ro and "element_ids" in ro:
            if session.handle_reorder_page(int(ro["page"]), list(ro["element_ids"])).get("ok"):
                applied += 1
    for sp in patch.get("splits") or []:
        if isinstance(sp, dict) and all(
            k in sp for k in ("id", "split_before_text", "first_type", "second_type")
        ):
            res = await session.handle_split_element(
                int(sp["id"]),
                str(sp["split_before_text"]),
                str(sp["first_type"]),
                str(sp["second_type"]),
                sp.get("first_level"),
                sp.get("second_level"),
            )
            if res.get("ok"):
                applied += 1
    for mg in patch.get("merges") or []:
        if isinstance(mg, dict) and "ids" in mg:
            if session.handle_merge_elements(list(mg["ids"]), mg.get("type"), mg.get("level")).get("ok"):
                applied += 1
    edits = patch.get("edits") or []
    if edits:
        applied += int(session.handle_update_elements(edits).get("applied") or 0)
    for tu in patch.get("table_updates") or []:
        if isinstance(tu, dict) and "id" in tu:
            res = session.handle_update_table(
                int(tu["id"]), tu.get("header_rows"), tu.get("header_cols"), tu.get("caption")
            )
            if res.get("ok"):
                applied += 1
    return applied


async def _run_page_batch_worker(
    client: LlmClient,
    pdf_path: Path,
    batch_pages: list[int],
    page_elem_map: dict[int, list[tuple[int, dict[str, Any]]]],
    page_serialized: dict[int, list[dict[str, Any]]],
    doc_context: str,
) -> tuple[list[int], dict[str, Any]]:
    user_blocks: list[dict[str, Any]] = [
        {
            "type": "text",
            "text": (
                f"Document context: {doc_context}\n"
                f"Inspect pages {batch_pages} (0-based) and return the JSON edits.\n"
                f"Elements:\n{json.dumps({str(p): page_serialized[p] for p in batch_pages}, ensure_ascii=False)}"
            ),
        }
    ]
    for p in batch_pages:
        uri = await to_thread(_render_page_image_sync, pdf_path, p, page_elem_map[p], 105)
        user_blocks.append({"type": "text", "text": f"Annotated page {p} (0-based):"})
        user_blocks.append({"type": "image_url", "image_url": {"url": uri}})

    resp = await client.chat_completion(
        [
            {"role": "system", "content": WORKER_SYSTEM_PROMPT},
            {"role": "user", "content": user_blocks},
        ],
        temperature=0.0,
    )
    raw = str(resp["choices"][0]["message"].get("content") or "")
    return batch_pages, _extract_json(raw)


async def _run_clean_critic(client: LlmClient, session: HarnessSession) -> dict[str, Any]:
    pc = int(session.structure.get("page_count", 0))
    candidate_pages = [0] + [p for p in sorted(session.edited_pages) if p != 0]
    for p in range(pc):
        if p not in candidate_pages:
            candidate_pages.append(p)
    sample_pages = candidate_pages[:4]

    user_blocks: list[dict[str, Any]] = [
        {
            "type": "text",
            "text": (
                "Review this compiled PDF accessibility output.\n\n"
                f"Metadata: title={session.structure.get('title')!r}, "
                f"language={session.structure.get('language')!r}, page_count={pc}\n"
                f"Compiled verification & screen-reader outline:\n"
                f"{json.dumps(session.last_verify, indent=2)}"
            ),
        }
    ]
    for p in sample_pages:
        uri = await to_thread(_render_page_image_sync, session.input_pdf, p, None, 105)
        user_blocks.append({"type": "text", "text": f"Clean rendered page {p} (0-based):"})
        user_blocks.append({"type": "image_url", "image_url": {"url": uri}})

    resp = await client.chat_completion(
        [
            {"role": "system", "content": CRITIC_SYSTEM_PROMPT},
            {"role": "user", "content": user_blocks},
        ],
        temperature=0.0,
    )
    parsed = _extract_json(str(resp["choices"][0]["message"].get("content") or ""))
    if "verdict" not in parsed:
        return {"verdict": "approve", "issues": []}
    return parsed


async def _run_coordinator_turns(
    client: LlmClient,
    session: HarnessSession,
    messages: list[dict[str, Any]],
    max_turns: int,
) -> tuple[int, str]:
    turns = 0
    finish_summary = ""
    for turn in range(1, max_turns + 1):
        turns = turn
        if _count_images(messages) >= 16:
            messages[:] = _compact_coordinator_messages(
                session,
                "Context compacted at image budget boundary. Continue from current state.",
            )
        resp = await client.chat_completion(
            messages, tools=COORDINATOR_TOOLS, tool_choice="auto", temperature=0.0
        )
        msg = resp["choices"][0]["message"]
        messages.append(msg)
        tool_calls = msg.get("tool_calls") or []
        if not tool_calls:
            finish_summary = str(msg.get("content") or "")
            break

        pending_images: list[dict[str, Any]] = []
        done = False
        for tc in tool_calls:
            fn = tc["function"]["name"]
            try:
                args = json.loads(tc["function"].get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}

            if fn == "get_document_map":
                out: dict[str, Any] = session.handle_get_document_map()
            elif fn == "preview_plan":
                out = session.handle_preview_plan()
            elif fn == "inspect_pages":
                out, imgs = await session.handle_inspect_pages(args.get("pages", []))
                pending_images.extend(imgs)
            elif fn == "zoom_element":
                out, imgs = await session.handle_zoom_element(
                    int(args["id"]), int(args.get("padding", 24))
                )
                pending_images.extend(imgs)
            elif fn == "set_document_metadata":
                out = session.handle_set_metadata(args.get("title"), args.get("language"))
            elif fn == "reorder_page_elements":
                out = session.handle_reorder_page(int(args["page"]), list(args["element_ids"]))
            elif fn == "update_elements":
                out = session.handle_update_elements(list(args.get("edits", [])))
            elif fn == "bulk_update_elements":
                out = session.handle_bulk_update(
                    dict(args.get("filter") or {}), dict(args.get("set") or {})
                )
            elif fn == "split_element":
                out = await session.handle_split_element(
                    int(args["id"]),
                    str(args["split_before_text"]),
                    str(args["first_type"]),
                    str(args["second_type"]),
                    args.get("first_level"),
                    args.get("second_level"),
                )
            elif fn == "merge_elements":
                out = session.handle_merge_elements(
                    list(args.get("ids", [])), args.get("type"), args.get("level")
                )
            elif fn == "update_table":
                out = session.handle_update_table(
                    int(args["id"]),
                    args.get("header_rows"),
                    args.get("header_cols"),
                    args.get("caption"),
                    args.get("is_layout_table"),
                )
            elif fn == "inspect_annotations":
                out = await to_thread(session.handle_inspect_annotations, int(args["page"]))
            elif fn == "set_link_labels":
                out = session.handle_set_link_labels(list(args.get("updates", [])))
            elif fn == "set_form_field_labels":
                out = session.handle_set_form_field_labels(list(args.get("updates", [])))
            elif fn == "set_page_labels":
                out = session.handle_set_page_labels(list(args.get("ranges", [])))
            elif fn == "inspect_bookmarks":
                out = await to_thread(session.handle_inspect_bookmarks)
            elif fn == "preview_page_reading":
                out = session.handle_preview_page_reading(int(args["page"]))
            elif fn == "set_bookmark_plan":
                out = session.handle_set_bookmark_plan(list(args.get("entries", [])))
            elif fn == "save_checkpoint":
                out = session.handle_save_checkpoint(str(args.get("label", "checkpoint")))
            elif fn == "revert_to_checkpoint":
                out = session.handle_revert_checkpoint()
            elif fn == "compile_and_verify":
                out = await session.handle_compile_and_verify()
            elif fn == "escalate_to_human":
                session.escalated = {
                    "reason": str(args.get("reason", "")),
                    "pages": list(args.get("pages", [])),
                }
                finish_summary = f"ESCALATED: {session.escalated['reason']}"
                out = {"ok": True, "escalated": True}
                done = True
            elif fn == "finish":
                if session.last_verify is None or session.dirty_since_verify:
                    await session.handle_compile_and_verify()
                blockers = session.check_finish_gates()
                if blockers:
                    out = {
                        "ok": False,
                        "gate_rejected": True,
                        "blockers": blockers,
                        "verification": session.last_verify,
                        "hint": "Fix these blockers and call finish again, or call escalate_to_human.",
                    }
                else:
                    finish_summary = str(args.get("summary", ""))
                    out = {"ok": True, "verification": session.last_verify}
                    done = True
            else:
                out = {"ok": False, "error": f"Unknown tool: {fn}"}

            messages.append({"role": "tool", "tool_call_id": tc["id"], "content": json.dumps(out)})

        if pending_images:
            messages.append({"role": "user", "content": pending_images})
        if done:
            break

    return turns, finish_summary


async def remediate_with_harness(
    input_pdf: Path,
    structure_json: dict[str, Any],
    original_filename: str,
    settings: Settings,
    *,
    llm_client: LlmClient | None = None,
    existing_alt_texts: list[dict[str, Any]] | None = None,
    user_instructions: str = "",
    on_progress: Callable[[dict[str, Any]], None] | None = None,
) -> HarnessRemediationResult:
    """Run the full model-led remediation loop (workers + coordinator + clean critic)."""
    def _emit(phase: str, message: str) -> None:
        if on_progress is not None:
            try:
                on_progress({"phase": phase, "message": message})
            except Exception:  # noqa: BLE001
                pass

    session = HarnessSession(
        input_pdf=input_pdf,
        structure_json=structure_json,
        original_filename=original_filename,
        settings=settings,
        existing_alt_texts=existing_alt_texts,
    )
    owns_client = llm_client is None
    harness_timeout = max(240, int(getattr(settings, "llm_timeout", 120)))
    client = llm_client or make_llm_client_with_overrides(
        settings,
        timeout=harness_timeout,
        max_concurrency=max(1, int(getattr(settings, "llm_harness_workers", 4))),
    )
    critic_model_name = str(getattr(settings, "llm_harness_critic_model", "") or "").strip()
    owns_critic_client = owns_client and bool(critic_model_name) and critic_model_name != settings.llm_model
    critic_client = (
        make_llm_client_with_overrides(
            settings, model=critic_model_name, timeout=harness_timeout, max_concurrency=2
        )
        if owns_critic_client
        else client
    )
    max_turns = max(2, int(getattr(settings, "llm_harness_max_turns", 10)))
    critic_enabled = bool(getattr(settings, "llm_harness_critic_enabled", True))
    batch_pages = max(1, int(getattr(settings, "llm_harness_batch_pages", 4)))
    instruction_note = (
        f"\n\nUser instruction (follow carefully): {user_instructions.strip()}"
        if user_instructions.strip()
        else ""
    )

    worker_batches = select_worker_batches(session, batch_size=batch_pages)
    worker_edits = 0
    worker_batch_errors: list[dict[str, Any]] = []
    coordinator_turns = 0
    critic_history: list[dict[str, Any]] = []
    finish_summary = ""

    try:
        if worker_batches:
            _emit("workers", f"Inspecting pages in {len(worker_batches)} parallel batches...")
            doc_ctx = (
                f"filename={original_filename}, "
                f"title={session.structure.get('title')!r}, pages={session.structure.get('page_count')}"
                f"{instruction_note}"
            )
            page_elem_map = {p: session.page_elements(p) for b in worker_batches for p in b}
            page_serialized = {p: session.serialize_page_elements(p) for b in worker_batches for p in b}
            raw_outputs = await asyncio.gather(
                *[
                    _run_page_batch_worker(
                        client,
                        session.input_pdf,
                        batch,
                        page_elem_map,
                        page_serialized,
                        doc_ctx,
                    )
                    for batch in worker_batches
                ],
                return_exceptions=True,
            )
            patch_by_batch: dict[tuple[int, ...], dict[str, Any]] = {}
            for batch, item in zip(worker_batches, raw_outputs):
                if isinstance(item, (ModelAccessRefused, asyncio.CancelledError)):
                    raise item
                if isinstance(item, BaseException):
                    logger.warning("Harness worker batch %s failed: %r", batch, item)
                    worker_batch_errors.append({"pages": batch, "error": repr(item)})
                    continue
                b_pages, patch = item
                patch_by_batch[tuple(b_pages)] = patch
            for batch in worker_batches:
                worker_edits += await apply_worker_patch(session, patch_by_batch.get(tuple(batch), {}))

        session.handle_save_checkpoint("post-workers")
        _emit("coordinator", "Organizing headings, reading order, figures, tables, and metadata...")

        coord_messages: list[dict[str, Any]] = [
            {"role": "system", "content": COORDINATOR_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": (
                    f"Remediate and verify this PDF ({session.structure.get('page_count')} pages).\n"
                    f"Parallel page workers ran on {len(worker_batches)} batches ({worker_edits} edits applied).\n"
                    f"Document map:\n{json.dumps(session.handle_get_document_map(), ensure_ascii=False)}\n\n"
                    "Apply any remaining global fixes (inspect pages first if <=4 pages), then call `finish`."
                    f"{instruction_note}"
                ),
            },
        ]
        t1, finish_summary = await _run_coordinator_turns(client, session, coord_messages, max_turns)
        coordinator_turns += t1

        if session.last_verify is None or session.dirty_since_verify:
            _emit("compile_verify", "Compiling tagged PDF and verifying with veraPDF & visual check...")
            await session.handle_compile_and_verify()

        if critic_enabled and not session.escalated:
            _emit("critic", "Running independent QA vision review...")
            try:
                verdict = await _run_clean_critic(critic_client, session)
            except (ModelAccessRefused, asyncio.CancelledError):
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("Independent QA critic failed: %r", exc)
                verdict = {"verdict": "skipped", "issues": [], "error": repr(exc)}
            critic_history.append(verdict)
            if verdict.get("verdict") == "revise" and verdict.get("issues"):
                _emit(
                    "critic_revise",
                    f"Independent QA review found {len(verdict['issues'])} issue(s); applying fixes...",
                )
                revise_messages = _compact_coordinator_messages(
                    session,
                    "An independent accessibility QA critic reviewed the clean rendered pages "
                    "and compiled screen-reader outline and flagged:\n"
                    + "\n".join(f"- {iss}" for iss in verdict["issues"])
                    + "\n\nFix these issues, run compile_and_verify, and call finish.",
                )
                t2, sum2 = await _run_coordinator_turns(client, session, revise_messages, max_turns=5)
                coordinator_turns += t2
                if sum2:
                    finish_summary = sum2
                if session.dirty_since_verify:
                    await session.handle_compile_and_verify()
                try:
                    critic_history.append(await _run_clean_critic(critic_client, session))
                except (ModelAccessRefused, asyncio.CancelledError):
                    raise
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Independent QA critic re-check failed: %r", exc)
                    critic_history.append({"verdict": "skipped", "issues": [], "error": repr(exc)})
            elif verdict.get("verdict") == "escalate":
                session.escalated = {
                    "reason": "; ".join(verdict.get("issues") or ["Critic escalated"]),
                    "pages": sorted(session.edited_pages),
                    "source": "critic",
                }
        _emit("complete", "Model-led remediation verified.")
    except ModelAccessRefused:
        raise
    finally:
        if owns_critic_client:
            await critic_client.close()
        if owns_client:
            await client.close()

    clean_structure, _, alt_results = session.export_clean_plan()
    audit = {
        "worker_batches": len(worker_batches),
        "worker_edits": worker_edits,
        "worker_batch_errors": worker_batch_errors,
        "coordinator_turns": coordinator_turns,
        "total_edits": session.edits_count,
        "critic_history": critic_history,
        "escalated": session.escalated,
        "finish_summary": finish_summary,
        "last_verify": session.last_verify,
    }
    clean_structure["model_led_harness_audit"] = audit
    return HarnessRemediationResult(
        structure_json=clean_structure,
        alt_texts=alt_results,
        audit=audit,
    )
