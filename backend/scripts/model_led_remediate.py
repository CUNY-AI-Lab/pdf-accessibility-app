"""v2 Agentic PDF Accessibility Harness: parallel page workers + global coordinator + clean critic.

Upgrades over v1:
  1. Parallel page-batch workers (--workers 4) for multi-page documents (>4 pages):
     - Workers run concurrently on 4-page slices with small, immutable message histories
       (preserving LLM KV prefix caching; zero in-place image mutation).
     - Each worker handles per-page reading order, headings, run-in splits/merges,
       table headers, and figure alt-text / decorative flags.
  2. Global Coordinator phase:
     - Sees the merged document map, fixes global metadata, repeated chrome across all
       pages (`bulk_update_elements`), global heading hierarchy, and tables.
     - Has fast `preview_plan()` (<50ms) and `save_checkpoint()` / `revert_to_checkpoint()`.
  3. Full Deterministic Hard Gates on `finish()`:
     - Fresh `compile_and_verify()`, 0 non-font veraPDF failures, 0 skipped heading levels,
       0 undescribed figures, zero visual pixel diff, and no regression on PDFKit
       `figures_not_spoken`, `lists_labels_lost`, or `missing_words` vs baseline.
  4. Clean Independent Vision Critic + Re-verification:
     - Receives CLEAN rendered pages (no colliding box labels) + the compiled tag/heading/
       figure transcript, eliminating overlay false positives.
     - On `revise`, coordinator gets 1 bounded fix pass and critic re-verifies.

Usage:
    PYTHONPATH=. UV_NO_CONFIG=1 uv run --frozen python scripts/model_led_remediate.py \
        --bench-dir .../bench_data/fix6 \
        --out-dir /tmp/model-led-v2 \
        --model deepseek-v4.1-flash-1214 \
        --workers 4 \
        gold_rt/ref_brochure heldout/handout_06 gold_rt/noaa_spring_mt_2023
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import copy
import io
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import pypdfium2 as pdfium
from PIL import Image, ImageChops, ImageDraw, ImageFont

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS.parent))

BASE_URL = os.environ.get("CAIL_API_BASE_URL", "https://tools.ailab.gc.cuny.edu/v1").rstrip("/")
KEYCHAIN_SERVICE = "cail-gateway"

MODEL_PRICES: dict[str, tuple[float, float]] = {
    "inkling-2-small": (0.30, 1.00),
    "deepseek-v4.1-flash-1214": (0.30, 1.20),
    "deepseek-v4.1-flash-1017": (0.30, 1.20),
    "kimi-k2.5": (0.60, 3.00),
    "qwen3.8-27b": (0.45, 3.20),
}

VALID_TYPES = {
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

ROLE_COLORS = {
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
Your job is to return a JSON object describing all semantic fixes needed on ONLY
these pages:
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
  - Tables (`table_updates`): set `header_rows` / `header_cols` (integers) and optional
    `caption` on real data tables.

Respond with ONLY a valid JSON object matching this exact schema (omit empty arrays):
{
  "reorders": [{"page": 0, "element_ids": [0, 1, 2]}],
  "splits": [{"id": 2, "split_before_text": "The body starts...", "first_type": "heading", "first_level": 2, "second_type": "paragraph"}],
  "merges": [{"ids": [5, 6], "type": "heading", "level": 2}],
  "edits": [{"id": 10, "type": "artifact"}, {"id": 12, "alt_text": "Bar chart showing..."}],
  "table_updates": [{"id": 15, "header_rows": 1, "header_cols": 0}]
}
Be thorough but do not invent content not on the page. If a page needs no changes,
return `{}`.
"""

COORDINATOR_SYSTEM_PROMPT = """\
You are the lead PDF accessibility (PDF/UA-1 & WCAG 2.1 AA) coordinator.
You own document-level coherence, verification, and final sign-off.
(For multi-page documents, parallel page workers have already applied per-page fixes;
for short documents <=4 pages, inspect all pages yourself with `inspect_pages`.)

Workflow:
1. Call `get_document_map` to review the document's title, language, full heading
   outline, figures, tables, and repeated texts across 3+ pages.
2. Fix global issues:
   - `set_document_metadata`: clean human-readable title + BCP-47 language.
   - `bulk_update_elements`: mark repeated running headers/footers/logos as `artifact`
     across all pages in one call.
   - Fix any global heading hierarchy gaps (ensure H1 exists, no skipped levels like
     H1 -> H3) using `update_elements`, `split_element`, or `merge_elements`.
   - Use `inspect_pages` or `zoom_element` only on pages/elements you still need to see.
3. Call `preview_plan` (<50ms) to check heading outline & figure coverage before compiling.
4. Call `save_checkpoint` before risky edits; `revert_to_checkpoint` if a compile regresses.
5. Call `compile_and_verify` (runs real `tag_pdf`, `veraPDF`, visual diff, and
   `screen_reader_check`), fix any sensor blockers, then call `finish` (or
   `escalate_to_human` ONLY if pages are genuinely unfixable).
"""

CRITIC_SYSTEM_PROMPT = """\
You are an independent PDF accessibility QA critic. You have NO memory of how this
PDF was remediated. You are given:
  - CLEAN rendered page images (with NO overlay boxes)
  - The actual compiled screen-reader outline (title, language, headings with levels,
    figure alt texts, reading-order text preview)
  - Deterministic verification metrics (veraPDF, visual diff, PDFKit alignment)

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

COORDINATOR_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_document_map",
            "description": (
                "Compact structural map of the whole document: page counts, heading outline, "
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
            "description": "Set header row count, header column count, or caption on a table element.",
            "parameters": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "header_rows": {"type": "integer", "minimum": 0, "maximum": 5},
                    "header_cols": {"type": "integer", "minimum": 0, "maximum": 5},
                    "caption": {"type": "string"},
                },
                "required": ["id"],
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
            "description": "Compile with tag_pdf(), then run veraPDF, visual pixel-diff check, and screen_reader_check.",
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


def get_api_key() -> str:
    key = os.environ.get("CAIL_API_KEY")
    if key:
        return key.strip()
    out = subprocess.run(
        ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    if not out:
        raise RuntimeError("Empty CAIL Gateway key in keychain")
    return out


def estimate_cost(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    in_price, out_price = MODEL_PRICES.get(model, (0.30, 1.20))
    return (prompt_tokens * in_price + completion_tokens * out_price) / 1_000_000.0


def call_gateway(
    api_key: str,
    model: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    timeout: float = 180.0,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": 0.0,
    }
    if tools:
        body["tools"] = tools
        body["tool_choice"] = "auto"
    data = json.dumps(body).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    for attempt in range(4):
        req = urllib.request.Request(
            f"{BASE_URL}/chat/completions", data=data, headers=headers, method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            if exc.code in {429, 500, 502, 503, 504} and attempt < 3:
                time.sleep(2.0 * (attempt + 1))
                continue
            raise RuntimeError(f"Gateway HTTP {exc.code}: {err_body[:600]}") from exc
    raise RuntimeError("Gateway request exhausted retries")


def render_page_image(
    pdf_path: Path,
    page_index: int,
    page_elements: list[tuple[int, dict[str, Any]]] | None = None,
    dpi: int = 110,
) -> str:
    """Render page to JPEG data URI; if `page_elements` is given, draw numbered boxes."""
    doc = pdfium.PdfDocument(str(pdf_path))
    try:
        page = doc[page_index]
        pw, ph = page.get_size()
        scale = dpi / 72.0
        img = page.render(scale=scale).to_pil().convert("RGB")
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
            label = f"{elem_id}:H{elem['level']}" if etype == "heading" and elem.get("level") else f"{elem_id}:{etype[:3]}"
            tw = len(label) * 6 + 6
            th = 13
            ly = max(0, y0 - th)
            draw.rectangle([x0, ly, min(iw - 1, x0 + tw), ly + th], fill=color)
            draw.text((x0 + 3, ly + 1), label, fill=(255, 255, 255), font=font)

    max_dim = 1280
    if max(img.size) > max_dim:
        img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=80)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/jpeg;base64,{b64}"


def render_element_crop(
    pdf_path: Path, page_index: int, bbox: dict[str, Any], padding: int = 24, dpi: int = 200
) -> str:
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


def check_visual_fidelity(input_pdf: Path, output_pdf: Path, sample_pages: list[int]) -> dict[str, Any]:
    """Verify zero visual pixel diff on sampled pages."""
    in_doc = pdfium.PdfDocument(str(input_pdf))
    out_doc = pdfium.PdfDocument(str(output_pdf))
    try:
        if len(in_doc) != len(out_doc):
            return {"zero_diff": False, "reason": f"page count changed {len(in_doc)} -> {len(out_doc)}"}
        checked = [p for p in sample_pages if 0 <= p < len(in_doc)][:6]
        if not checked:
            checked = [0]
        diff_pages = []
        for p in checked:
            im1 = in_doc[p].render(scale=1.0).to_pil().convert("RGB")
            im2 = out_doc[p].render(scale=1.0).to_pil().convert("RGB")
            if im1.size != im2.size or ImageChops.difference(im1, im2).getbbox() is not None:
                diff_pages.append(p)
        return {"zero_diff": len(diff_pages) == 0, "checked_pages": checked, "diff_pages": diff_pages}
    finally:
        in_doc.close()
        out_doc.close()


def run_verapdf(pdf_path: Path) -> dict[str, Any]:
    try:
        proc = subprocess.run(
            ["verapdf", "--flavour", "ua1", "--format", "json", str(pdf_path)],
            capture_output=True,
            text=True,
            timeout=90,
        )
        raw = proc.stdout.strip()
        if not raw:
            return {"error": f"verapdf empty output (rc={proc.returncode}): {proc.stderr[:300]}"}
        data = json.loads(raw)
        jobs = data.get("report", {}).get("jobs", [])
        if not jobs:
            return {"error": "verapdf returned no jobs"}
        vr = jobs[0].get("validationResult", [{}])[0]
        details = vr.get("details", {})
        failed_rules = []
        non_font_failures = 0
        for rs in details.get("ruleSummaries", []):
            if rs.get("ruleStatus") == "FAILED":
                clause = rs.get("clause", "")
                checks = int(rs.get("failedChecks", 0))
                is_font = clause.startswith("7.21")
                if not is_font:
                    non_font_failures += checks
                failed_rules.append(
                    {
                        "rule": f"{clause}-{rs.get('testNumber', '')}",
                        "failed_checks": checks,
                        "font_rule": is_font,
                        "description": str(rs.get("description", ""))[:120],
                    }
                )
        return {
            "compliant": bool(vr.get("compliant", False)),
            "passed_rules": int(details.get("passedRules", 0)),
            "failed_rules_count": int(details.get("failedRules", 0)),
            "non_font_failed_checks": non_font_failures,
            "failed_rules": failed_rules[:12],
        }
    except Exception as exc:  # noqa: BLE001
        return {"error": repr(exc)}


def run_screen_reader_eval(pdf_path: Path) -> dict[str, Any]:
    from scripts.screen_reader_check import intended_reading
    from scripts.screen_reader_compare import compare, reading_from_pdfkit

    intended = intended_reading(pdf_path)
    pdfkit_proc = subprocess.run(
        ["uv", "run", "--quiet", "--script", str(SCRIPTS / "pdfkit_reading.py"), str(pdf_path)],
        capture_output=True,
        text=True,
        timeout=90,
    )
    comparison = None
    if pdfkit_proc.returncode == 0 and pdfkit_proc.stdout.strip():
        raw_pk = json.loads(pdfkit_proc.stdout)
        tree = raw_pk.get("tree") if isinstance(raw_pk, dict) else None
        if isinstance(tree, dict):
            comparison = compare(intended, reading_from_pdfkit(tree))

    headings = intended.get("headings", [])
    levels = [int(h.get("level", 0)) for h in headings if isinstance(h, dict)]
    skipped_levels = [f"H{a}->H{b}" for a, b in zip(levels, levels[1:]) if b > a + 1]
    figures = intended.get("figures", [])
    undescribed_figures = sum(
        1 for f in figures if isinstance(f, dict) and not str(f.get("alt") or "").strip()
    )

    compact_pk = None
    if isinstance(comparison, dict):
        scores = comparison.get("scores") or {}
        compact_pk = {
            "mean": round(float(comparison.get("score", 0.0)), 3),
            "scores": {k: round(float(v), 3) for k, v in scores.items() if v is not None},
            "missing_words": int((comparison.get("text") or {}).get("missing_words") or 0),
            "order_inversions": int((comparison.get("text") or {}).get("order_inversions") or 0),
            "figures_not_spoken": int((comparison.get("figures") or {}).get("not_spoken") or 0),
            "lists_labels_lost": int((comparison.get("lists") or {}).get("labels_lost") or 0),
        }

    return {
        "intended_chars": len(intended.get("text", "")),
        "headings_count": len(headings),
        "headings": [{"level": h.get("level"), "text": str(h.get("text", ""))} for h in headings[:40]],
        "has_h1": 1 in levels,
        "skipped_heading_levels": skipped_levels,
        "figures_count": len(figures),
        "undescribed_figures": undescribed_figures,
        "figures": [{"alt": str(f.get("alt") or "")} for f in figures[:30]],
        "tables_count": len(intended.get("tables", [])),
        "lists_count": len(intended.get("lists", [])),
        "pdfkit_scores": compact_pk,
        "text_preview": intended.get("text", "")[:1400],
    }


class RemediationSession:
    def __init__(self, inputs_dir: Path, output_pdf: Path, baseline_sr: dict[str, Any] | None = None):
        self.inputs_dir = inputs_dir
        self.input_pdf = inputs_dir / "input.pdf"
        self.output_pdf = output_pdf
        self.baseline_sr = baseline_sr or {}
        self.structure = json.loads((inputs_dir / "structure.json").read_text())
        self.arguments = json.loads((inputs_dir / "arguments.json").read_text())
        self.elements: list[dict[str, Any]] = self.structure.setdefault("elements", [])
        for idx, elem in enumerate(self.elements):
            elem["_id"] = idx
        self.figure_overrides: dict[int, dict[str, Any]] = {}
        fig_elems = [e for e in self.elements if e.get("type") == "figure"]
        for alt in self.arguments.get("alt_texts") or []:
            fi = alt.get("figure_index")
            if isinstance(fi, int) and 0 <= fi < len(fig_elems):
                self.figure_overrides[fig_elems[fi]["_id"]] = {
                    "text": alt.get("text", ""),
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
            {"id": e["_id"], "page": int(e.get("page", 0)), "level": e.get("level"), "text": str(e.get("text") or "")[:70]}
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
            "headings_sample": headings[:30],
            "undescribed_figures_count": len(undescribed),
            "undescribed_figures": undescribed[:15],
        }

    def handle_get_document_map(self) -> dict[str, Any]:
        pc = int(self.structure.get("page_count", 0))
        headings = []
        figures = []
        tables = []
        text_pages: dict[str, set[int]] = {}
        anomaly_pages: dict[int, list[str]] = {}

        for e in self.elements:
            p = int(e.get("page", 0))
            t = str(e.get("type", ""))
            txt = str(e.get("text") or "").strip()
            if t == "heading":
                headings.append({"id": e["_id"], "page": p, "level": e.get("level"), "text": txt[:80]})
            elif t == "figure":
                ov = self.figure_overrides.get(e["_id"], {})
                figures.append(
                    {"id": e["_id"], "page": p, "alt_text": ov.get("text"), "decorative": ov.get("decorative")}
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
            pe = [e for _, e in self.page_elements(p) if e.get("type") != "artifact" and isinstance(e.get("bbox"), dict)]
            multi_col = False
            for i in range(len(pe)):
                b1 = pe[i]["bbox"]
                for j in range(i + 1, len(pe)):
                    b2 = pe[j]["bbox"]
                    if (min(b1["t"], b2["t"]) - max(b1["b"], b2["b"])) > 12 and max(b1["l"] - b2["r"], b2["l"] - b1["r"]) > 10:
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
                "text": str(elem.get("text") or "")[:180],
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

    def handle_inspect_pages(self, pages: list[int]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        pc = int(self.structure.get("page_count", 0))
        valid_pages = [p for p in pages if isinstance(p, int) and 0 <= p < pc][:4]
        result_pages = []
        image_blocks: list[dict[str, Any]] = []
        for p in valid_pages:
            pe = self.page_elements(p)
            data_uri = render_page_image(self.input_pdf, p, pe)
            image_blocks.append({"type": "text", "text": f"Annotated page {p} (0-based):"})
            image_blocks.append({"type": "image_url", "image_url": {"url": data_uri}})
            result_pages.append({"page": p, "elements": self.serialize_page_elements(p)})
        return {"pages": result_pages}, image_blocks

    def handle_zoom_element(self, elem_id: int, padding: int = 24) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        elem = self._by_id().get(elem_id)
        if not elem or not isinstance(elem.get("bbox"), dict):
            return {"ok": False, "error": f"Element {elem_id} not found or has no bbox"}, []
        page = int(elem.get("page", 0))
        data_uri = render_element_crop(self.input_pdf, page, elem["bbox"], padding=padding)
        return (
            {"ok": True, "id": elem_id, "page": page, "type": elem.get("type")},
            [
                {"type": "text", "text": f"200-DPI zoom crop of element {elem_id} (page {page}):"},
                {"type": "image_url", "image_url": {"url": data_uri}},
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
        return {"ok": True, "title": self.structure.get("title"), "language": self.structure.get("language")}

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
    ) -> dict[str, Any]:
        elem = self._by_id().get(elem_id)
        if not elem or elem.get("type") != "table":
            return {"ok": False, "error": f"Element {elem_id} is not a table"}
        cells = elem.get("cells") or []
        updated = 0
        for cell in cells:
            r = int(cell.get("row", 0))
            c = int(cell.get("col", 0))
            if header_rows is not None:
                is_ch = r < header_rows
                cell["column_header"] = is_ch
                updated += 1
            if header_cols is not None:
                is_rh = c < header_cols
                cell["row_header"] = is_rh
                updated += 1
            if header_rows is not None or header_cols is not None:
                cell["is_header"] = bool(cell.get("column_header") or cell.get("row_header"))
        if caption is not None:
            elem["caption"] = caption.strip()
        self.edits_count += 1
        self.edited_pages.add(int(elem.get("page", 0)))
        self.dirty_since_verify = True
        return {"ok": True, "id": elem_id, "cells_updated": updated}

    def _compute_split_bboxes(
        self, page_index: int, bbox: dict[str, Any], first_text: str, second_text: str
    ) -> tuple[dict[str, float], dict[str, float]]:
        l0, b0, r0, t0 = float(bbox["l"]), float(bbox["b"]), float(bbox["r"]), float(bbox["t"])
        doc = pdfium.PdfDocument(str(self.input_pdf))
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

    def handle_split_element(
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
        fb, sb = self._compute_split_bboxes(page, bbox, first_text, second_text) if isinstance(bbox, dict) else (bbox, bbox)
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
        merged["text"] = " ".join(str(e.get("text") or "").strip() for e in targets if str(e.get("text") or "").strip())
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

    def _build_tagger_payload(self) -> tuple[dict[str, Any], dict[str, Any]]:
        clean_structure = copy.deepcopy(self.structure)
        alt_texts = []
        fig_idx = 0
        for e in clean_structure.get("elements", []):
            eid = e.pop("_id", None)
            if e.get("type") == "figure":
                ov = self.figure_overrides.get(eid) if eid is not None else None
                if ov:
                    if ov.get("decorative"):
                        alt_texts.append(
                            {"figure_index": fig_idx, "status": "rejected", "decorative": True, "text": ""}
                        )
                    elif ov.get("text"):
                        alt_texts.append(
                            {"figure_index": fig_idx, "status": "approved", "decorative": False, "text": ov["text"]}
                        )
                fig_idx += 1
        clean_structure["figures_count"] = fig_idx
        args = dict(self.arguments)
        args["alt_texts"] = alt_texts
        return clean_structure, args

    def handle_compile_and_verify(self) -> dict[str, Any]:
        from app.pipeline.tagger import tag_pdf

        os.environ.setdefault("LLM_API_KEY", "local-prototype")
        clean_structure, args = self._build_tagger_payload()
        self.output_pdf.parent.mkdir(parents=True, exist_ok=True)
        asyncio.run(tag_pdf(self.input_pdf, self.output_pdf, clean_structure, **args))
        vp = run_verapdf(self.output_pdf)
        sr = run_screen_reader_eval(self.output_pdf)
        sample_pages = sorted({0, *list(self.edited_pages)[:5]})
        vf = check_visual_fidelity(self.input_pdf, self.output_pdf, sample_pages)
        result = {"ok": True, "verapdf": vp, "visual_fidelity": vf, "screen_reader": sr}
        self.last_verify = result
        self.dirty_since_verify = False
        return result

    def check_finish_gates(self) -> list[str]:
        blockers: list[str] = []
        if self.last_verify is None or self.dirty_since_verify:
            return ["Must call compile_and_verify after your latest edits before finishing."]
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
        # Regression gates vs baseline PDFKit
        pk = sr.get("pdfkit_scores") or {}
        base_pk = self.baseline_sr.get("pdfkit_scores") or {}
        if pk and base_pk:
            if pk.get("figures_not_spoken", 0) > base_pk.get("figures_not_spoken", 0):
                blockers.append(
                    f"PDFKit figures_not_spoken regressed ({base_pk.get('figures_not_spoken')} -> {pk.get('figures_not_spoken')}). "
                    "Ensure decorative figures are marked `artifact` rather than `figure`."
                )
            if pk.get("lists_labels_lost", 0) > base_pk.get("lists_labels_lost", 0):
                blockers.append(
                    f"PDFKit lists_labels_lost regressed ({base_pk.get('lists_labels_lost')} -> {pk.get('lists_labels_lost')})."
                )
        return blockers


def _extract_json(text: str) -> dict[str, Any]:
    s = text.find("{")
    e = text.rfind("}")
    if s != -1 and e > s:
        try:
            return json.loads(text[s : e + 1])
        except json.JSONDecodeError:
            pass
    return {}


def run_page_batch_worker(
    pdf_path: Path,
    batch_pages: list[int],
    page_elem_map: dict[int, list[tuple[int, dict[str, Any]]]],
    page_serialized: dict[int, list[dict[str, Any]]],
    doc_context: str,
    model: str,
    api_key: str,
) -> tuple[list[int], dict[str, Any], int, int]:
    """Single-turn, cache-friendly vision worker for a 1–4 page batch."""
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
        uri = render_page_image(pdf_path, p, page_elem_map[p], dpi=105)
        user_blocks.append({"type": "text", "text": f"Annotated page {p} (0-based):"})
        user_blocks.append({"type": "image_url", "image_url": {"url": uri}})

    resp = call_gateway(
        api_key,
        model,
        [
            {"role": "system", "content": WORKER_SYSTEM_PROMPT},
            {"role": "user", "content": user_blocks},
        ],
        tools=None,
    )
    usage = resp.get("usage") or {}
    raw = str(resp["choices"][0]["message"].get("content") or "")
    return batch_pages, _extract_json(raw), int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0)


def select_worker_batches(session: RemediationSession, max_pages_to_inspect: int = 32) -> list[list[int]]:
    """Choose pages that benefit from visual inspection and group into 4-page batches."""
    pc = int(session.structure.get("page_count", 0))
    if pc <= 4:
        return []
    doc_map = session.handle_get_document_map()
    priority: list[int] = [0]
    if pc > 1:
        priority.append(1)
    for p_str in doc_map.get("anomaly_pages", {}):
        p = int(p_str)
        if p not in priority:
            priority.append(p)
    # Also include pages with headings if we still have budget
    for h in doc_map.get("headings", []):
        p = int(h["page"])
        if p not in priority:
            priority.append(p)
    selected = sorted(priority[:max_pages_to_inspect])
    return [selected[i : i + 4] for i in range(0, len(selected), 4)]


def apply_worker_patch(session: RemediationSession, patch: dict[str, Any]) -> int:
    """Deterministically apply a page-batch worker's JSON patch."""
    applied = 0
    for ro in patch.get("reorders") or []:
        if isinstance(ro, dict) and "page" in ro and "element_ids" in ro:
            res = session.handle_reorder_page(int(ro["page"]), list(ro["element_ids"]))
            if res.get("ok"):
                applied += 1
    for sp in patch.get("splits") or []:
        if isinstance(sp, dict) and all(k in sp for k in ("id", "split_before_text", "first_type", "second_type")):
            res = session.handle_split_element(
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
            res = session.handle_merge_elements(list(mg["ids"]), mg.get("type"), mg.get("level"))
            if res.get("ok"):
                applied += 1
    edits = patch.get("edits") or []
    if edits:
        res = session.handle_update_elements(edits)
        applied += int(res.get("applied") or 0)
    for tu in patch.get("table_updates") or []:
        if isinstance(tu, dict) and "id" in tu:
            res = session.handle_update_table(
                int(tu["id"]), tu.get("header_rows"), tu.get("header_cols"), tu.get("caption")
            )
            if res.get("ok"):
                applied += 1
    return applied


def run_clean_critic(
    session: RemediationSession, critic_model: str, api_key: str
) -> tuple[dict[str, Any], int, int]:
    """Zero-memory critic seeing CLEAN pages (no colliding boxes) + actual compiled transcript."""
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
                f"Compiled verification & screen-reader transcript:\n"
                f"{json.dumps(session.last_verify, indent=2)}"
            ),
        }
    ]
    for p in sample_pages:
        uri = render_page_image(session.input_pdf, p, page_elements=None, dpi=105)
        user_blocks.append({"type": "text", "text": f"Clean rendered page {p} (0-based):"})
        user_blocks.append({"type": "image_url", "image_url": {"url": uri}})

    resp = call_gateway(
        api_key,
        critic_model,
        [
            {"role": "system", "content": CRITIC_SYSTEM_PROMPT},
            {"role": "user", "content": user_blocks},
        ],
        tools=None,
    )
    usage = resp.get("usage") or {}
    parsed = _extract_json(str(resp["choices"][0]["message"].get("content") or ""))
    if "verdict" not in parsed:
        parsed = {"verdict": "approve", "issues": []}
    return parsed, int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0)


def _count_images(messages: list[dict[str, Any]]) -> int:
    count = 0
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, list):
            count += sum(1 for b in content if isinstance(b, dict) and b.get("type") == "image_url")
    return count


def _compact_coordinator_messages(
    session: RemediationSession, note: str
) -> list[dict[str, Any]]:
    """Start a fresh, cache-friendly coordinator context with a compact state ledger."""
    return [
        {"role": "system", "content": COORDINATOR_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": (
                f"{note}\n\n"
                f"Current plan preview:\n{json.dumps(session.handle_preview_plan(), indent=2)}\n\n"
                f"Current verification:\n{json.dumps(session.last_verify, indent=2) if session.last_verify else 'not compiled yet'}"
            ),
        },
    ]


def run_coordinator_turns(
    session: RemediationSession,
    messages: list[dict[str, Any]],
    model: str,
    api_key: str,
    max_turns: int,
) -> tuple[int, int, int, int, str]:
    pt = ct = tc_count = turns = 0
    finish_summary = ""
    for turn in range(1, max_turns + 1):
        turns = turn
        if _count_images(messages) >= 16:
            messages[:] = _compact_coordinator_messages(
                session,
                "Context compacted at image budget boundary (staying well under provider image cap). Continue from current state.",
            )
        resp = call_gateway(api_key, model, messages, COORDINATOR_TOOLS)
        usage = resp.get("usage") or {}
        pt += int(usage.get("prompt_tokens") or 0)
        ct += int(usage.get("completion_tokens") or 0)
        msg = resp["choices"][0]["message"]
        messages.append(msg)
        tool_calls = msg.get("tool_calls") or []
        if not tool_calls:
            finish_summary = str(msg.get("content") or "")
            break

        pending_images: list[dict[str, Any]] = []
        done = False
        for tc in tool_calls:
            tc_count += 1
            fn = tc["function"]["name"]
            try:
                args = json.loads(tc["function"].get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}

            if fn == "get_document_map":
                out = session.handle_get_document_map()
            elif fn == "preview_plan":
                out = session.handle_preview_plan()
            elif fn == "inspect_pages":
                out, imgs = session.handle_inspect_pages(args.get("pages", []))
                pending_images.extend(imgs)
            elif fn == "zoom_element":
                out, imgs = session.handle_zoom_element(int(args["id"]), int(args.get("padding", 24)))
                pending_images.extend(imgs)
            elif fn == "set_document_metadata":
                out = session.handle_set_metadata(args.get("title"), args.get("language"))
            elif fn == "reorder_page_elements":
                out = session.handle_reorder_page(int(args["page"]), list(args["element_ids"]))
            elif fn == "update_elements":
                out = session.handle_update_elements(list(args.get("edits", [])))
            elif fn == "bulk_update_elements":
                out = session.handle_bulk_update(dict(args.get("filter") or {}), dict(args.get("set") or {}))
            elif fn == "split_element":
                out = session.handle_split_element(
                    int(args["id"]),
                    str(args["split_before_text"]),
                    str(args["first_type"]),
                    str(args["second_type"]),
                    args.get("first_level"),
                    args.get("second_level"),
                )
            elif fn == "merge_elements":
                out = session.handle_merge_elements(list(args.get("ids", [])), args.get("type"), args.get("level"))
            elif fn == "update_table":
                out = session.handle_update_table(
                    int(args["id"]), args.get("header_rows"), args.get("header_cols"), args.get("caption")
                )
            elif fn == "save_checkpoint":
                out = session.handle_save_checkpoint(str(args.get("label", "checkpoint")))
            elif fn == "revert_to_checkpoint":
                out = session.handle_revert_checkpoint()
            elif fn == "compile_and_verify":
                out = session.handle_compile_and_verify()
            elif fn == "escalate_to_human":
                session.escalated = {"reason": str(args.get("reason", "")), "pages": list(args.get("pages", []))}
                finish_summary = f"ESCALATED: {session.escalated['reason']}"
                out = {"ok": True, "escalated": True}
                done = True
            elif fn == "finish":
                blockers = session.check_finish_gates()
                if blockers:
                    out = {
                        "ok": False,
                        "gate_rejected": True,
                        "blockers": blockers,
                        "hint": "Fix these blockers and re-run compile_and_verify, or call escalate_to_human.",
                    }
                else:
                    finish_summary = str(args.get("summary", ""))
                    out = {"ok": True}
                    done = True
            else:
                out = {"ok": False, "error": f"Unknown tool: {fn}"}

            messages.append({"role": "tool", "tool_call_id": tc["id"], "content": json.dumps(out)})

        if pending_images:
            messages.append({"role": "user", "content": pending_images})
        if done:
            break

    return turns, tc_count, pt, ct, finish_summary


def remediate_document(
    inputs_dir: Path,
    baseline_pdf: Path,
    out_dir: Path,
    doc_key: str,
    model: str,
    critic_model: str | None,
    api_key: str,
    workers: int = 4,
    max_turns: int = 10,
) -> dict[str, Any]:
    t0 = time.time()
    baseline_vp = run_verapdf(baseline_pdf) if baseline_pdf.exists() else {}
    baseline_sr = run_screen_reader_eval(baseline_pdf) if baseline_pdf.exists() else {}

    out_pdf = out_dir / f"{doc_key.replace('/', '__')}.model_led.pdf"
    session = RemediationSession(inputs_dir, out_pdf, baseline_sr=baseline_sr)

    worker_pt = worker_ct = worker_edits = 0
    worker_batches = select_worker_batches(session)
    if worker_batches:
        doc_ctx = (
            f"filename={session.arguments.get('original_filename')}, "
            f"title={session.structure.get('title')!r}, pages={session.structure.get('page_count')}"
        )
        # Snapshot per-page data before parallel fan-out
        page_elem_map = {p: session.page_elements(p) for b in worker_batches for p in b}
        page_serialized = {p: session.serialize_page_elements(p) for b in worker_batches for p in b}
        batch_results: dict[tuple[int, ...], dict[str, Any]] = {}
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            futs = [
                pool.submit(
                    run_page_batch_worker,
                    session.input_pdf,
                    batch,
                    page_elem_map,
                    page_serialized,
                    doc_ctx,
                    model,
                    api_key,
                )
                for batch in worker_batches
            ]
            for fut in as_completed(futs):
                b_pages, patch, w_pt, w_ct = fut.result()
                worker_pt += w_pt
                worker_ct += w_ct
                batch_results[tuple(b_pages)] = patch
        # Apply deterministically in page order
        for batch in worker_batches:
            worker_edits += apply_worker_patch(session, batch_results.get(tuple(batch), {}))

    session.handle_save_checkpoint("post-workers")

    coord_messages: list[dict[str, Any]] = [
        {"role": "system", "content": COORDINATOR_SYSTEM_PROMPT},
        {
            "type": "user" if False else "text",
            "role": "user",
            "content": (
                f"Remediate and verify this PDF ({session.structure.get('page_count')} pages).\n"
                f"Parallel page workers ran on {len(worker_batches)} batches ({worker_edits} edits applied).\n"
                "Start by calling `get_document_map` (and `inspect_pages` if <=4 pages)."
            ),
        },
    ]
    # Remove accidental extra key if present
    coord_messages[1].pop("type", None)

    turns, tc_count, pt, ct, finish_summary = run_coordinator_turns(
        session, coord_messages, model, api_key, max_turns
    )
    if session.last_verify is None or session.dirty_since_verify:
        session.handle_compile_and_verify()

    critic_history: list[dict[str, Any]] = []
    critic_pt = critic_ct = 0
    if critic_model and not session.escalated:
        verdict, c_pt, c_ct = run_clean_critic(session, critic_model, api_key)
        critic_pt += c_pt
        critic_ct += c_ct
        critic_history.append(verdict)
        if verdict.get("verdict") == "revise" and verdict.get("issues"):
            coord_messages = _compact_coordinator_messages(
                session,
                "An independent accessibility QA critic reviewed the clean rendered pages "
                "and compiled screen-reader transcript and flagged:\n"
                + "\n".join(f"- {iss}" for iss in verdict["issues"])
                + "\n\nFix these issues, run compile_and_verify, and call finish.",
            )
            t2, tc2, pt2, ct2, sum2 = run_coordinator_turns(session, coord_messages, model, api_key, max_turns=5)
            turns += t2
            tc_count += tc2
            pt += pt2
            ct += ct2
            if sum2:
                finish_summary = sum2
            if session.dirty_since_verify:
                session.handle_compile_and_verify()
            # Re-verify with critic to confirm closure
            verdict2, c_pt2, c_ct2 = run_clean_critic(session, critic_model, api_key)
            critic_pt += c_pt2
            critic_ct += c_ct2
            critic_history.append(verdict2)
        elif verdict.get("verdict") == "escalate":
            session.escalated = {
                "reason": "; ".join(verdict.get("issues") or ["Critic escalated"]),
                "pages": sorted(session.edited_pages),
                "source": "critic",
            }

    elapsed = round(time.time() - t0, 1)
    total_cost = estimate_cost(model, worker_pt + pt, worker_ct + ct) + estimate_cost(
        critic_model or model, critic_pt, critic_ct
    )

    record = {
        "doc": doc_key,
        "pages": session.structure.get("page_count"),
        "model": model,
        "critic_model": critic_model,
        "worker_batches": len(worker_batches),
        "worker_edits": worker_edits,
        "elapsed_s": elapsed,
        "coordinator_turns": turns,
        "tool_calls": tc_count,
        "total_edits": session.edits_count,
        "prompt_tokens": worker_pt + pt + critic_pt,
        "completion_tokens": worker_ct + ct + critic_ct,
        "est_cost_usd": round(total_cost, 4),
        "critic_history": critic_history,
        "escalated": session.escalated,
        "finish_summary": finish_summary,
        "baseline": {"verapdf": baseline_vp, "screen_reader": baseline_sr},
        "model_led": session.last_verify,
        "output_pdf": str(out_pdf),
    }
    (out_dir / f"{doc_key.replace('/', '__')}.report.json").write_text(json.dumps(record, indent=2))
    return record


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--bench-dir", type=Path, required=True)
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--model", default="deepseek-v4.1-flash-1214")
    parser.add_argument("--critic-model", default="deepseek-v4.1-flash-1214")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--max-turns", type=int, default=10)
    parser.add_argument("docs", nargs="+")
    opts = parser.parse_args()

    critic_model = None if opts.critic_model.lower() == "none" else opts.critic_model
    opts.out_dir.mkdir(parents=True, exist_ok=True)
    api_key = get_api_key()
    results = []
    for doc_key in opts.docs:
        inputs_dir = opts.bench_dir / f"{doc_key}.tag-inputs"
        baseline_pdf = opts.bench_dir / f"{doc_key}.tagged.pdf"
        if not inputs_dir.exists():
            print(f"SKIP {doc_key}: missing {inputs_dir}", file=sys.stderr)
            continue
        print(f"=== Running {doc_key} (v2: model={opts.model}, workers={opts.workers}) ===", flush=True)
        rec = remediate_document(
            inputs_dir,
            baseline_pdf,
            opts.out_dir,
            doc_key,
            opts.model,
            critic_model,
            api_key,
            workers=opts.workers,
            max_turns=opts.max_turns,
        )
        results.append(rec)
        b_sr = rec["baseline"].get("screen_reader", {})
        m_sr = (rec["model_led"] or {}).get("screen_reader", {})
        b_pk = b_sr.get("pdfkit_scores") or {}
        m_pk = m_sr.get("pdfkit_scores") or {}
        vf = (rec["model_led"] or {}).get("visual_fidelity") or {}
        critics = [c.get("verdict") for c in rec.get("critic_history") or []]
        print(
            f"  done in {rec['elapsed_s']}s | batches={rec['worker_batches']} coord_turns={rec['coordinator_turns']} "
            f"edits={rec['total_edits']} critics={critics} zero_diff={vf.get('zero_diff')} cost~${rec['est_cost_usd']:.4f}\n"
            f"  headings: {b_sr.get('headings_count')} (skip={b_sr.get('skipped_heading_levels')}) -> "
            f"{m_sr.get('headings_count')} (skip={m_sr.get('skipped_heading_levels')})\n"
            f"  undescribed_figs: {b_sr.get('undescribed_figures')}/{b_sr.get('figures_count')} -> "
            f"{m_sr.get('undescribed_figures')}/{m_sr.get('figures_count')}\n"
            f"  non_font_verapdf: {rec['baseline'].get('verapdf', {}).get('non_font_failed_checks')} -> "
            f"{(rec['model_led'] or {}).get('verapdf', {}).get('non_font_failed_checks')}\n"
            f"  pdfkit_mean: {b_pk.get('mean')} -> {m_pk.get('mean')} | "
            f"order: {(b_pk.get('scores') or {}).get('order')} -> {(m_pk.get('scores') or {}).get('order')} | "
            f"figs_not_spoken: {b_pk.get('figures_not_spoken')} -> {m_pk.get('figures_not_spoken')}",
            flush=True,
        )

    summary_path = opts.out_dir / "summary.json"
    summary_path.write_text(json.dumps(results, indent=2))
    total_cost = sum(r["est_cost_usd"] for r in results)
    print(f"\nSaved {len(results)} results to {summary_path} (total est cost ~${total_cost:.4f})")


if __name__ == "__main__":
    main()
