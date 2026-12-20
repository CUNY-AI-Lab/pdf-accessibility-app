"""v1 Agentic PDF Accessibility Harness: thin deterministic spine + model-led loop + critic.

Architecture (informed by modern agent-harness design):
  1. Deterministic Spine (never bypassed):
     - `tag_pdf()` (pikepdf PDF/UA structure tree, zero visual change)
     - `verapdf` (PDF/UA-1 compliance)
     - `screen_reader_check` (intended reading + macOS PDFKit/VoiceOver diff)
  2. Actor Toolset:
     - `get_document_map()`: progressive disclosure (outline, figures, repeated chrome, anomalies)
     - `inspect_pages(pages)`: annotated page images with numbered element boxes (max 4)
     - `zoom_element(id, padding)`: 200-DPI tight crop for QR codes, tables, math, fine graphics
     - `set_document_metadata(title, language)`
     - `reorder_page_elements(page, element_ids)`: strict permutation (cannot drop text)
     - `update_elements(edits)`: roles, heading levels, figure alt text / decorative
     - `bulk_update_elements(filter, set)`: fix repeated headers/footers/logos across long docs
     - `compile_and_verify()`: runs real tag_pdf + veraPDF + screen_reader_check
     - `finish(summary)`: gated by deterministic sensors (rejects if stale or hard checks fail)
     - `escalate_to_human(reason, pages)`: explicit escape hatch for genuinely broken pages
  3. Context Pruning:
     - Keeps at most the latest 4 images in message history; older images are replaced with
       compact stubs so 20–100 page PDFs stay fast and cheap.
  4. Independent Critic Pass (Evaluator-Optimizer):
     - Zero-memory vision critic inspects compiled output (pages + screen-reader transcript)
       and returns approve / revise / escalate. On revise, actor gets 1 bounded fix pass.

Usage:
    PYTHONPATH=. UV_NO_CONFIG=1 uv run --frozen python scripts/model_led_remediate.py \
        --bench-dir .../bench_data/fix6 \
        --out-dir /tmp/model-led-v1 \
        --model deepseek-v4.1-flash-1214 \
        gold_rt/ref_brochure heldout2/handout_06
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
from pathlib import Path
from typing import Any

import pypdfium2 as pdfium
from PIL import Image, ImageDraw, ImageFont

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

SYSTEM_PROMPT = """\
You are an expert PDF accessibility (PDF/UA-1 & WCAG 2.1 AA) remediation agent.
You are given a PDF document and its initial automated layout extraction (Docling).
Your job is to inspect the document, fix semantic accessibility issues using your
tools, compile and verify with `compile_and_verify`, resolve any sensor issues,
and call `finish` (or `escalate_to_human` only if pages are genuinely unfixable).

Core principles:
1. Start with `get_document_map` on multi-page documents (>4 pages) to see headings,
   figures, repeated headers/footers, and anomaly pages before inspecting pages.
   On short documents (<=4 pages), inspect all pages with `inspect_pages`.
   On long documents, focus `inspect_pages` on cover/title pages, pages with figures,
   multi-column/anomaly pages, and sample body pages; use `bulk_update_elements` to
   fix repeated running headers/footers/logos across all pages in one call.
2. Use `zoom_element` when you need to read fine text inside a QR code, small diagram,
   logo, or dense graphic before writing alt text.
3. Document metadata: ensure `title` is clean and human-readable (never a filename,
   temp path, or all-caps run-together text) and `language` is the right BCP-47 code.
4. Reading order: make each page read in natural human reading order. Sidebars and
   callouts belong where they fit logically (before or after related main text is
   acceptable). Mark running headers, footers, page numbers, and repeated chrome as
   `artifact`.
5. Heading hierarchy: logical outline starting at H1 with no skipped levels (e.g.
   never H1 -> H3). Fix misclassified headings, captions, and paragraphs. If Docling
   fused a heading and body paragraph into one block, use `split_element` to separate
   them cleanly; if Docling split one heading or paragraph into fragments, use
   `merge_elements`.
6. Figures: for every `figure`, either write concise, accurate, informative `alt_text`
   grounded in what you see on the page, OR set `decorative: true` if purely decorative
   (repeated header logo/ornament, border, divider, or fully redundant with adjacent text).
7. Hard gates: `finish` will reject if `compile_and_verify` is stale or if non-font
   veraPDF failures, skipped heading levels, or undescribed figures remain.
8. Be efficient: batch edits per turn and never invent content not on the page.
"""

CRITIC_SYSTEM_PROMPT = """\
You are an independent PDF accessibility QA critic. You have NO memory of how this
PDF was remediated. You are given:
  - Rendered images of key pages from the document
  - The compiled screen-reader outline (document title, language, headings, figure
    alt texts, and reading-order text preview)
  - Deterministic verification metrics (veraPDF, PDFKit alignment)

Check ONLY for real, concrete accessibility problems that would hurt a screen-reader
user:
  1. Clearly wrong reading order (e.g., jumping across columns or reading back panel
     before cover)
  2. Broken heading hierarchy or major misclassified headings (e.g., decorative
     display text or figure caption tagged as H1/H2, or obvious main title missing H1)
  3. Wrong, hallucinated, or missing figure alt text (or repeated decorative header
     logos announced on every page)
  4. Bad document title (filename, garbled text, or wrong title)

Do NOT nitpick minor style preferences or acceptable sidebar placements.
Respond with ONLY a JSON object:
{
  "verdict": "approve" | "revise" | "escalate",
  "issues": ["concrete, actionable issue with page number and element detail", ...]
}
Use "approve" when the output is solid for a screen-reader user.
Use "revise" when there are 1+ concrete semantic issues the remediation agent can fix.
Use "escalate" only when the underlying PDF/OCR is genuinely broken beyond tagging.
"""

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_document_map",
            "description": (
                "Get a compact structural map of the whole document: page counts, "
                "current heading outline, all figures, repeated text across pages "
                "(likely running headers/footers), and pages flagged with anomalies "
                "(figures, multi-column layout, skipped headings)."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "inspect_pages",
            "description": (
                "Render up to 4 pages (0-based indices) with numbered bounding boxes "
                "overlaid for every element, and return each element's id, type, level, "
                "bbox, text snippet, and current alt_text."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "pages": {
                        "type": "array",
                        "items": {"type": "integer", "minimum": 0},
                        "description": "0-based page indices to inspect (max 4 per call).",
                    }
                },
                "required": ["pages"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "zoom_element",
            "description": (
                "Render a high-DPI (200 DPI) tight crop around a single element by id "
                "(useful for reading QR codes, small labels, dense tables, or logos)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "padding": {
                        "type": "integer",
                        "minimum": 0,
                        "maximum": 120,
                        "description": "Padding in PDF points around the element bbox (default 24).",
                    },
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
                    "title": {"type": "string", "description": "Clean human-readable title."},
                    "language": {"type": "string", "description": "BCP-47 language code, e.g. 'en'."},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "reorder_page_elements",
            "description": (
                "Set the exact reading order of all elements on a single page. "
                "`element_ids` must be an exact permutation of every element id on that page."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "page": {"type": "integer", "minimum": 0},
                    "element_ids": {
                        "type": "array",
                        "items": {"type": "integer"},
                    },
                },
                "required": ["page", "element_ids"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "update_elements",
            "description": (
                "Update semantic role, heading level, figure alt_text, or decorative flag "
                "for one or more elements by id."
            ),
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
            "description": (
                "Apply a role/level/decorative update to all elements matching a filter "
                "across the document (e.g. mark repeated running headers/footers as artifact "
                "or repeated header logos as decorative across many pages in one call)."
            ),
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
            "description": (
                "Split a single fused element (e.g. a heading merged with its body paragraph) "
                "into two elements at `split_before_text`, computing tight PDF bounding boxes "
                "for each half from the page's character geometry."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer", "description": "Element id to split."},
                    "split_before_text": {
                        "type": "string",
                        "description": "Exact starting substring of the second half inside the element's text.",
                    },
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
            "description": (
                "Merge 2 or more elements on the same page that Docling split apart "
                "(e.g. a multi-line heading split into two blocks) into a single element "
                "with their union bounding box and joined text."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "ids": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "minItems": 2,
                    },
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
            "name": "compile_and_verify",
            "description": (
                "Compile the current semantic plan into a tagged PDF with tag_pdf(), "
                "then run veraPDF (PDF/UA-1) and screen_reader_check (PDFKit + intended reading). "
                "Returns scores, heading outline, figure status, and any errors."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "finish",
            "description": (
                "Finish remediation once compile_and_verify has run after your latest edits "
                "and all hard deterministic checks pass."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "summary": {"type": "string", "description": "Concise summary of fixes made."},
                },
                "required": ["summary"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "escalate_to_human",
            "description": (
                "Escalate this document to a human reviewer ONLY if one or more pages are "
                "genuinely broken beyond semantic tagging (e.g. garbled OCR or unfixable layout)."
            ),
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


def prune_old_images(messages: list[dict[str, Any]], max_images: int = 4) -> None:
    """Keep at most the newest `max_images` image_url blocks across user messages."""
    image_locs: list[tuple[int, int]] = []
    for mi, msg in enumerate(messages):
        if msg.get("role") != "user":
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for bi, block in enumerate(content):
            if isinstance(block, dict) and block.get("type") == "image_url":
                image_locs.append((mi, bi))
    if len(image_locs) <= max_images:
        return
    to_prune = image_locs[:-max_images]
    for mi, bi in to_prune:
        messages[mi]["content"][bi] = {
            "type": "text",
            "text": "[Previous page/crop image pruned to bound context; call inspect_pages/zoom_element to view again.]",
        }


def render_annotated_page(
    pdf_path: Path,
    page_index: int,
    page_elements: list[tuple[int, dict[str, Any]]],
    dpi: int = 115,
) -> str:
    """Render page to JPEG base64 data URI with numbered bounding boxes."""
    doc = pdfium.PdfDocument(str(pdf_path))
    try:
        page = doc[page_index]
        pw, ph = page.get_size()
        scale = dpi / 72.0
        bitmap = page.render(scale=scale)
        img = bitmap.to_pil().convert("RGB")
    finally:
        doc.close()

    draw = ImageDraw.Draw(img)
    iw, ih = img.size
    sx = iw / pw if pw else 1.0
    sy = ih / ph if ph else 1.0
    font = ImageFont.load_default()

    for elem_id, elem in page_elements:
        bbox = elem.get("bbox")
        if not isinstance(bbox, dict):
            continue
        left = float(bbox.get("l", 0.0))
        bottom = float(bbox.get("b", 0.0))
        right = float(bbox.get("r", 0.0))
        top = float(bbox.get("t", 0.0))
        x0 = max(0, min(iw - 1, int(left * sx)))
        x1 = max(0, min(iw - 1, int(right * sx)))
        y0 = max(0, min(ih - 1, int((ph - top) * sy)))
        y1 = max(0, min(ih - 1, int((ph - bottom) * sy)))
        if x1 <= x0:
            x1 = min(iw - 1, x0 + 2)
        if y1 <= y0:
            y1 = min(ih - 1, y0 + 2)

        etype = str(elem.get("type", "paragraph"))
        color = ROLE_COLORS.get(etype, (60, 60, 60))
        draw.rectangle([x0, y0, x1, y1], outline=color, width=2)

        label = f"{elem_id}:{etype[:3]}"
        if etype == "heading" and elem.get("level"):
            label = f"{elem_id}:H{elem['level']}"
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
    pdf_path: Path,
    page_index: int,
    bbox: dict[str, Any],
    padding: int = 24,
    dpi: int = 200,
) -> str:
    """Render a high-DPI crop around a single element."""
    doc = pdfium.PdfDocument(str(pdf_path))
    try:
        page = doc[page_index]
        pw, ph = page.get_size()
        scale = dpi / 72.0
        bitmap = page.render(scale=scale)
        img = bitmap.to_pil().convert("RGB")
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
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/jpeg;base64,{b64}"


def run_verapdf(pdf_path: Path) -> dict[str, Any]:
    """Run veraPDF UA-1 validation and return compact rule failure counts."""
    try:
        proc = subprocess.run(
            ["verapdf", "--flavour", "ua1", "--format", "json", str(pdf_path)],
            capture_output=True,
            text=True,
            timeout=60,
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
        rule_summaries = details.get("ruleSummaries", [])
        failed_rules = []
        non_font_failures = 0
        for rs in rule_summaries:
            if rs.get("ruleStatus") == "FAILED":
                clause = rs.get("clause", "")
                test_num = rs.get("testNumber", "")
                checks = int(rs.get("failedChecks", 0))
                desc = str(rs.get("description", ""))[:120]
                is_font = clause.startswith("7.21")
                if not is_font:
                    non_font_failures += checks
                failed_rules.append(
                    {
                        "rule": f"{clause}-{test_num}",
                        "failed_checks": checks,
                        "font_rule": is_font,
                        "description": desc,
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
    """Run intended_reading + PDFKit comparison and structural quality checks."""
    from scripts.screen_reader_check import intended_reading
    from scripts.screen_reader_compare import compare, reading_from_pdfkit

    intended = intended_reading(pdf_path)
    pdfkit_proc = subprocess.run(
        ["uv", "run", "--quiet", "--script", str(SCRIPTS / "pdfkit_reading.py"), str(pdf_path)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    comparison = None
    if pdfkit_proc.returncode == 0 and pdfkit_proc.stdout.strip():
        raw_pk = json.loads(pdfkit_proc.stdout)
        tree = raw_pk.get("tree") if isinstance(raw_pk, dict) else None
        if isinstance(tree, dict):
            pdfkit_data = reading_from_pdfkit(tree)
            comparison = compare(intended, pdfkit_data)

    headings = intended.get("headings", [])
    levels = [int(h.get("level", 0)) for h in headings if isinstance(h, dict)]
    skipped_levels = []
    for prev, curr in zip(levels, levels[1:]):
        if curr > prev + 1:
            skipped_levels.append(f"H{prev}->H{curr}")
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
            "missing_words": (comparison.get("text") or {}).get("missing_words"),
            "order_inversions": (comparison.get("text") or {}).get("order_inversions"),
            "figures_not_spoken": (comparison.get("figures") or {}).get("not_spoken"),
            "lists_labels_lost": (comparison.get("lists") or {}).get("labels_lost"),
        }

    return {
        "intended_chars": len(intended.get("text", "")),
        "headings_count": len(headings),
        "headings": [
            {"level": h.get("level"), "text": str(h.get("text", ""))[:80]}
            for h in headings[:25]
        ],
        "has_h1": 1 in levels,
        "skipped_heading_levels": skipped_levels,
        "figures_count": len(figures),
        "undescribed_figures": undescribed_figures,
        "figures": [{"alt": str(f.get("alt") or "")[:120]} for f in figures[:20]],
        "tables_count": len(intended.get("tables", [])),
        "lists_count": len(intended.get("lists", [])),
        "pdfkit_scores": compact_pk,
        "text_preview": intended.get("text", "")[:1400],
    }


class RemediationSession:
    def __init__(self, inputs_dir: Path, output_pdf: Path):
        self.inputs_dir = inputs_dir
        self.input_pdf = inputs_dir / "input.pdf"
        self.output_pdf = output_pdf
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

    def _by_id(self) -> dict[int, dict[str, Any]]:
        return {e["_id"]: e for e in self.elements}

    def page_elements(self, page: int) -> list[tuple[int, dict[str, Any]]]:
        return [(e["_id"], e) for e in self.elements if int(e.get("page", 0)) == page]

    def summary_for_prompt(self) -> str:
        pc = int(self.structure.get("page_count", 0))
        by_page: dict[int, int] = {}
        fig_count = 0
        for e in self.elements:
            p = int(e.get("page", 0))
            by_page[p] = by_page.get(p, 0) + 1
            if e.get("type") == "figure":
                fig_count += 1
        return json.dumps(
            {
                "filename": self.arguments.get("original_filename"),
                "page_count": pc,
                "current_title": self.structure.get("title"),
                "current_language": self.structure.get("language"),
                "total_elements": len(self.elements),
                "figures_count": fig_count,
                "elements_per_page": {str(p): by_page.get(p, 0) for p in range(pc)},
            },
            indent=2,
        )

    def handle_get_document_map(self) -> dict[str, Any]:
        pc = int(self.structure.get("page_count", 0))
        headings = []
        figures = []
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
                    {
                        "id": e["_id"],
                        "page": p,
                        "alt_text": ov.get("text"),
                        "decorative": ov.get("decorative"),
                    }
                )
                anomaly_pages.setdefault(p, []).append("has_figure")
            if txt and len(txt) <= 100:
                text_pages.setdefault(txt, set()).add(p)

        # Detect multi-column pages (two non-artifact elements side-by-side vertically overlapping)
        for p in range(pc):
            pe = [e for _, e in self.page_elements(p) if e.get("type") != "artifact" and isinstance(e.get("bbox"), dict)]
            multi_col = False
            for i in range(len(pe)):
                b1 = pe[i]["bbox"]
                for j in range(i + 1, len(pe)):
                    b2 = pe[j]["bbox"]
                    y_overlap = min(b1["t"], b2["t"]) - max(b1["b"], b2["b"])
                    x_sep = max(b1["l"] - b2["r"], b2["l"] - b1["r"])
                    if y_overlap > 12 and x_sep > 10:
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
            "headings": headings[:40],
            "figures": figures[:30],
            "repeated_texts_across_3plus_pages": repeated[:15],
            "anomaly_pages": {
                str(p): sorted(set(reasons)) for p, reasons in sorted(anomaly_pages.items())
            },
        }

    def handle_inspect_pages(self, pages: list[int]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        pc = int(self.structure.get("page_count", 0))
        valid_pages = [p for p in pages if isinstance(p, int) and 0 <= p < pc][:4]
        result_pages = []
        image_blocks: list[dict[str, Any]] = []
        for p in valid_pages:
            pe = self.page_elements(p)
            data_uri = render_annotated_page(self.input_pdf, p, pe)
            image_blocks.append({"type": "text", "text": f"Annotated page {p} (0-based):"})
            image_blocks.append({"type": "image_url", "image_url": {"url": data_uri}})
            items = []
            for eid, elem in pe:
                ov = self.figure_overrides.get(eid, {})
                items.append(
                    {
                        "id": eid,
                        "type": elem.get("type"),
                        "level": elem.get("level"),
                        "text": str(elem.get("text") or "")[:180],
                        "bbox": elem.get("bbox"),
                        "alt_text": ov.get("text") if ov else None,
                        "decorative": ov.get("decorative") if ov else None,
                    }
                )
            result_pages.append({"page": p, "elements": items})
        return {"pages": result_pages}, image_blocks

    def handle_zoom_element(self, elem_id: int, padding: int = 24) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        elem = self._by_id().get(elem_id)
        if not elem or not isinstance(elem.get("bbox"), dict):
            return {"ok": False, "error": f"Element {elem_id} not found or has no bbox"}, []
        page = int(elem.get("page", 0))
        data_uri = render_element_crop(self.input_pdf, page, elem["bbox"], padding=padding)
        img_blocks = [
            {"type": "text", "text": f"200-DPI zoom crop of element {elem_id} (page {page}):"},
            {"type": "image_url", "image_url": {"url": data_uri}},
        ]
        return {"ok": True, "id": elem_id, "page": page, "type": elem.get("type")}, img_blocks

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
                "error": (
                    f"element_ids must be an exact permutation of page {page} ids "
                    f"(expected {len(current_ids)} ids: {current_ids}, got {element_ids})"
                ),
            }
        id_map = self._by_id()
        reordered = [id_map[eid] for eid in element_ids]
        it = iter(reordered)
        self.elements[:] = [
            next(it) if int(e.get("page", 0)) == page else e for e in self.elements
        ]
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
        edits = [{"id": eid, **updates} for eid in matched_ids]
        res = self.handle_update_elements(edits)
        res["matched_count"] = len(matched_ids)
        return res

    def _compute_split_bboxes(
        self, page_index: int, bbox: dict[str, Any], first_text: str, second_text: str
    ) -> tuple[dict[str, float], dict[str, float]]:
        """Compute tight PDF bboxes for two halves of an element using PDFium char boxes."""
        l0, b0, r0, t0 = float(bbox["l"]), float(bbox["b"]), float(bbox["r"]), float(bbox["t"])
        doc = pdfium.PdfDocument(str(self.input_pdf))
        try:
            page = doc[page_index]
            tp = page.get_textpage()
            n_chars = tp.count_chars()
            in_box: list[tuple[str, tuple[float, float, float, float]]] = []
            for i in range(n_chars):
                ch = tp.get_text_range(i, 1)
                cl, cb, cr, ct = tp.get_charbox(i, loose=True)
                cx = 0.5 * (cl + cr)
                cy = 0.5 * (cb + ct)
                if (l0 - 3) <= cx <= (r0 + 3) and (b0 - 3) <= cy <= (t0 + 3):
                    in_box.append((ch, (cl, cb, cr, ct)))
        finally:
            doc.close()

        # Match normalized text prefix to partition character boxes
        def _norm_with_map(pairs: list[tuple[str, tuple[float, float, float, float]]]) -> tuple[str, list[int]]:
            out_chars: list[str] = []
            idx_map: list[int] = []
            for idx, (ch, _) in enumerate(pairs):
                if not ch.isspace():
                    out_chars.append(ch.lower())
                    idx_map.append(idx)
            return "".join(out_chars), idx_map

        norm_all, idx_map = _norm_with_map(in_box)
        norm_second = "".join(c.lower() for c in second_text if not c.isspace())[:24]
        split_at = norm_all.find(norm_second) if norm_second else -1
        if split_at > 0 and split_at < len(idx_map):
            cut = idx_map[split_at]
            first_boxes = [bx for ch, bx in in_box[:cut] if not ch.isspace()]
            second_boxes = [bx for ch, bx in in_box[cut:] if not ch.isspace()]
            if first_boxes and second_boxes:
                fb = {
                    "l": round(min(x[0] for x in first_boxes), 2),
                    "b": round(min(x[1] for x in first_boxes), 2),
                    "r": round(max(x[2] for x in first_boxes), 2),
                    "t": round(max(x[3] for x in first_boxes), 2),
                }
                sb = {
                    "l": round(min(x[0] for x in second_boxes), 2),
                    "b": round(min(x[1] for x in second_boxes), 2),
                    "r": round(max(x[2] for x in second_boxes), 2),
                    "t": round(max(x[3] for x in second_boxes), 2),
                }
                return fb, sb

        # Fallback: proportional vertical split
        frac = max(0.15, min(0.85, len(first_text) / max(1, len(first_text) + len(second_text))))
        mid_y = round(t0 - (t0 - b0) * frac, 2)
        return (
            {"l": l0, "b": mid_y, "r": r0, "t": t0},
            {"l": l0, "b": b0, "r": r0, "t": mid_y},
        )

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
            return {
                "ok": False,
                "error": f"Could not find split_before_text {needle!r} after start of element text {full_text[:120]!r}",
            }
        first_text = full_text[:idx].strip()
        second_text = full_text[idx:].strip()
        if not first_text or not second_text:
            return {"ok": False, "error": "Split would produce an empty half"}

        page = int(elem.get("page", 0))
        bbox = elem.get("bbox")
        if isinstance(bbox, dict):
            first_bbox, second_bbox = self._compute_split_bboxes(page, bbox, first_text, second_text)
        else:
            first_bbox, second_bbox = bbox, bbox

        next_id = max((e["_id"] for e in self.elements), default=0) + 1
        first_elem = copy.deepcopy(elem)
        first_elem["text"] = first_text
        first_elem["type"] = first_type
        first_elem["bbox"] = first_bbox
        if first_type == "heading" and first_level:
            first_elem["level"] = first_level
        elif first_type != "heading":
            first_elem.pop("level", None)

        second_elem = copy.deepcopy(elem)
        second_elem["_id"] = next_id
        second_elem["text"] = second_text
        second_elem["type"] = second_type
        second_elem["bbox"] = second_bbox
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
            "first": {"id": first_elem["_id"], "type": first_type, "text": first_text[:100], "bbox": first_bbox},
            "second": {"id": second_elem["_id"], "type": second_type, "text": second_text[:100], "bbox": second_bbox},
        }

    def handle_merge_elements(
        self,
        ids: list[int],
        new_type: str | None = None,
        level: int | None = None,
    ) -> dict[str, Any]:
        if len(ids) < 2:
            return {"ok": False, "error": "Need at least 2 element ids to merge"}
        id_map = self._by_id()
        missing = [i for i in ids if i not in id_map]
        if missing:
            return {"ok": False, "error": f"Unknown ids: {missing}"}
        targets = [id_map[i] for i in ids]
        pages = {int(e.get("page", 0)) for e in targets}
        if len(pages) != 1:
            return {"ok": False, "error": f"Cannot merge elements across different pages: {sorted(pages)}"}
        page = next(iter(pages))
        keep_id = ids[0]
        drop_ids = set(ids[1:])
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
        return {
            "ok": True,
            "merged_id": keep_id,
            "dropped_ids": sorted(drop_ids),
            "text": merged["text"][:140],
        }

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
        result = {"ok": True, "verapdf": vp, "screen_reader": sr}
        self.last_verify = result
        self.dirty_since_verify = False
        return result

    def check_finish_gates(self) -> list[str]:
        blockers: list[str] = []
        if self.last_verify is None or self.dirty_since_verify:
            blockers.append("Must call compile_and_verify after your latest edits before finishing.")
            return blockers
        vp = self.last_verify.get("verapdf") or {}
        sr = self.last_verify.get("screen_reader") or {}
        if int(vp.get("non_font_failed_checks") or 0) > 0:
            blockers.append(f"veraPDF has {vp['non_font_failed_checks']} non-font failed checks.")
        if sr.get("skipped_heading_levels"):
            blockers.append(f"Skipped heading levels remain: {sr['skipped_heading_levels']}.")
        if int(sr.get("undescribed_figures") or 0) > 0:
            blockers.append(f"{sr['undescribed_figures']} figures still have no alt text.")
        return blockers


def run_critic_review(
    session: RemediationSession,
    critic_model: str,
    api_key: str,
) -> tuple[dict[str, Any], int, int]:
    """Fresh, zero-memory vision critic checking the compiled PDF."""
    pc = int(session.structure.get("page_count", 0))
    # Pick up to 4 most informative pages to show the critic (page 0 + edited/figure pages)
    candidate_pages = [0]
    for p in sorted(session.edited_pages):
        if p not in candidate_pages:
            candidate_pages.append(p)
    for p in range(pc):
        if p not in candidate_pages:
            candidate_pages.append(p)
    sample_pages = candidate_pages[:4]

    user_blocks: list[dict[str, Any]] = [
        {
            "type": "text",
            "text": (
                "Review this remediated PDF output.\n\n"
                f"Document metadata: title={session.structure.get('title')!r}, "
                f"language={session.structure.get('language')!r}, page_count={pc}\n"
                f"Verification report:\n{json.dumps(session.last_verify, indent=2)}"
            ),
        }
    ]
    for p in sample_pages:
        data_uri = render_annotated_page(session.input_pdf, p, session.page_elements(p), dpi=105)
        user_blocks.append({"type": "text", "text": f"Page {p} (0-based) with final tags:"})
        user_blocks.append({"type": "image_url", "image_url": {"url": data_uri}})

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
    pt = int(usage.get("prompt_tokens") or 0)
    ct = int(usage.get("completion_tokens") or 0)
    raw_text = str(resp["choices"][0]["message"].get("content") or "").strip()
    # Extract JSON object
    start = raw_text.find("{")
    end = raw_text.rfind("}")
    if start != -1 and end > start:
        try:
            verdict = json.loads(raw_text[start : end + 1])
            return verdict, pt, ct
        except json.JSONDecodeError:
            pass
    return {"verdict": "approve", "issues": [], "raw": raw_text[:300]}, pt, ct


def run_actor_turns(
    session: RemediationSession,
    messages: list[dict[str, Any]],
    model: str,
    api_key: str,
    max_turns: int,
) -> tuple[int, int, int, int, str]:
    prompt_tokens = 0
    completion_tokens = 0
    tool_calls_total = 0
    turns = 0
    finish_summary = ""

    for turn in range(1, max_turns + 1):
        turns = turn
        prune_old_images(messages, max_images=4)
        resp = call_gateway(api_key, model, messages, TOOLS)
        usage = resp.get("usage") or {}
        prompt_tokens += int(usage.get("prompt_tokens") or 0)
        completion_tokens += int(usage.get("completion_tokens") or 0)

        msg = resp["choices"][0]["message"]
        messages.append(msg)
        tool_calls = msg.get("tool_calls") or []
        if not tool_calls:
            finish_summary = str(msg.get("content") or "")
            break

        pending_images: list[dict[str, Any]] = []
        done = False
        for tc in tool_calls:
            tool_calls_total += 1
            fn = tc["function"]["name"]
            try:
                args = json.loads(tc["function"].get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}

            if fn == "get_document_map":
                out = session.handle_get_document_map()
            elif fn == "inspect_pages":
                out, imgs = session.handle_inspect_pages(args.get("pages", []))
                pending_images.extend(imgs)
            elif fn == "zoom_element":
                out, imgs = session.handle_zoom_element(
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
                out = session.handle_split_element(
                    int(args["id"]),
                    str(args["split_before_text"]),
                    str(args["first_type"]),
                    str(args["second_type"]),
                    args.get("first_level"),
                    args.get("second_level"),
                )
            elif fn == "merge_elements":
                out = session.handle_merge_elements(
                    list(args.get("ids", [])),
                    args.get("type"),
                    args.get("level"),
                )
            elif fn == "compile_and_verify":
                out = session.handle_compile_and_verify()
            elif fn == "escalate_to_human":
                session.escalated = {
                    "reason": str(args.get("reason", "")),
                    "pages": list(args.get("pages", [])),
                }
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

            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "content": json.dumps(out),
                }
            )

        if pending_images:
            messages.append({"role": "user", "content": pending_images})
        if done:
            break

    return turns, tool_calls_total, prompt_tokens, completion_tokens, finish_summary


def remediate_document(
    inputs_dir: Path,
    baseline_pdf: Path,
    out_dir: Path,
    doc_key: str,
    model: str,
    critic_model: str | None,
    api_key: str,
    max_turns: int = 12,
) -> dict[str, Any]:
    t0 = time.time()
    out_pdf = out_dir / f"{doc_key.replace('/', '__')}.model_led.pdf"
    session = RemediationSession(inputs_dir, out_pdf)

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {
            "role": "user",
            "content": (
                "Please remediate this PDF for accessibility using your tools.\n\n"
                f"Document overview:\n{session.summary_for_prompt()}"
            ),
        },
    ]

    turns, tc_count, pt, ct, finish_summary = run_actor_turns(
        session, messages, model, api_key, max_turns
    )
    if session.last_verify is None or session.dirty_since_verify:
        session.handle_compile_and_verify()

    critic_result = None
    critic_pt = 0
    critic_ct = 0
    if critic_model and not session.escalated:
        critic_result, c_pt, c_ct = run_critic_review(session, critic_model, api_key)
        critic_pt += c_pt
        critic_ct += c_ct
        if critic_result.get("verdict") == "revise" and critic_result.get("issues"):
            messages.append(
                {
                    "role": "user",
                    "content": (
                        "An independent accessibility QA critic reviewed your compiled PDF and "
                        "flagged these concrete issues:\n"
                        + "\n".join(f"- {iss}" for iss in critic_result["issues"])
                        + "\n\nPlease fix these issues, run compile_and_verify, and call finish."
                    ),
                }
            )
            t2, tc2, pt2, ct2, sum2 = run_actor_turns(session, messages, model, api_key, max_turns=5)
            turns += t2
            tc_count += tc2
            pt += pt2
            ct += ct2
            if sum2:
                finish_summary = sum2
            if session.dirty_since_verify:
                session.handle_compile_and_verify()
        elif critic_result.get("verdict") == "escalate":
            session.escalated = {
                "reason": "; ".join(critic_result.get("issues") or ["Critic escalated"]),
                "pages": sorted(session.edited_pages),
                "source": "critic",
            }

    baseline_vp = run_verapdf(baseline_pdf) if baseline_pdf.exists() else {}
    baseline_sr = run_screen_reader_eval(baseline_pdf) if baseline_pdf.exists() else {}

    elapsed = round(time.time() - t0, 1)
    actor_cost = estimate_cost(model, pt, ct)
    critic_cost = estimate_cost(critic_model or model, critic_pt, critic_ct)

    record = {
        "doc": doc_key,
        "pages": session.structure.get("page_count"),
        "model": model,
        "critic_model": critic_model,
        "elapsed_s": elapsed,
        "turns": turns,
        "tool_calls": tc_count,
        "edits_count": session.edits_count,
        "prompt_tokens": pt + critic_pt,
        "completion_tokens": ct + critic_ct,
        "est_cost_usd": round(actor_cost + critic_cost, 4),
        "critic": critic_result,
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
    parser.add_argument(
        "--critic-model",
        default="deepseek-v4.1-flash-1214",
        help="Independent vision critic model (pass 'none' to disable).",
    )
    parser.add_argument("--max-turns", type=int, default=12)
    parser.add_argument("docs", nargs="+", help="Doc keys like gold_rt/ref_brochure")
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
        print(f"=== Running {doc_key} (actor={opts.model}, critic={critic_model}) ===", flush=True)
        rec = remediate_document(
            inputs_dir,
            baseline_pdf,
            opts.out_dir,
            doc_key,
            opts.model,
            critic_model,
            api_key,
            opts.max_turns,
        )
        results.append(rec)
        b_sr = rec["baseline"].get("screen_reader", {})
        m_sr = (rec["model_led"] or {}).get("screen_reader", {})
        b_pk = b_sr.get("pdfkit_scores") or {}
        m_pk = m_sr.get("pdfkit_scores") or {}
        critic_v = (rec.get("critic") or {}).get("verdict")
        print(
            f"  done in {rec['elapsed_s']}s | turns={rec['turns']} edits={rec['edits_count']} "
            f"critic={critic_v} cost~${rec['est_cost_usd']:.4f}\n"
            f"  headings: {b_sr.get('headings_count')} (skip={b_sr.get('skipped_heading_levels')}) -> "
            f"{m_sr.get('headings_count')} (skip={m_sr.get('skipped_heading_levels')})\n"
            f"  undescribed_figs: {b_sr.get('undescribed_figures')}/{b_sr.get('figures_count')} -> "
            f"{m_sr.get('undescribed_figures')}/{m_sr.get('figures_count')}\n"
            f"  non_font_verapdf: {rec['baseline'].get('verapdf', {}).get('non_font_failed_checks')} -> "
            f"{(rec['model_led'] or {}).get('verapdf', {}).get('non_font_failed_checks')}\n"
            f"  pdfkit_mean: {b_pk.get('mean')} -> {m_pk.get('mean')} | "
            f"order: {(b_pk.get('scores') or {}).get('order')} -> {(m_pk.get('scores') or {}).get('order')}",
            flush=True,
        )

    summary_path = opts.out_dir / "summary.json"
    summary_path.write_text(json.dumps(results, indent=2))
    total_cost = sum(r["est_cost_usd"] for r in results)
    print(f"\nSaved {len(results)} results to {summary_path} (total est cost ~${total_cost:.4f})")


if __name__ == "__main__":
    main()
