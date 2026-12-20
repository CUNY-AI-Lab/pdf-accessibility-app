# Model-Led PDF Accessibility Harness (v1 Prototype & Design Review)

## Why change the architecture?

The current PDF accessibility pipeline (`backend/app/pipeline/orchestrator.py`, ~163 KB, 45 pipeline modules, ~70 service modules) was built when vision models were much weaker. It relies on heavy heuristic glue plus ~15 disconnected single-shot micro-LLM services (`bookmark_intelligence`, `title_intelligence`, `intelligence_reading_order`, `intelligence_figures`, `intelligence_tables`, etc.), each wrapped in defensive confidence gates.

Many real-world failures stem from that fragmentation:
- Micro-prompts lack document-wide visual context (e.g., an alt-text crop misreads a slide icon as *"Blue square with white abstract chain-link design"* instead of reading the slide's actual title and bullets).
- Heuristics override valid author structure or misclassify cover boilerplate and decorative display text as headings.
- Confidence gates hold too many documents for human review instead of trusting stronger modern vision models.

## v1 Architecture: Thin Deterministic Spine + Model-Led Loop + Independent Critic

The v1 prototype (`backend/scripts/model_led_remediate.py`) separates **byte-level PDF engineering** (strictly deterministic) from **semantic accessibility judgment** (owned by a single vision+tool-calling model):

1. **Deterministic Spine (never bypassed):**
   - `tag_pdf()` (`pikepdf` PDF/UA structure tree, MCIDs, parent tree, XMP metadata — guarantees zero visual pixel change).
   - `verapdf --flavour ua1` (PDF/UA-1 compliance).
   - `screen_reader_check` (`intended_reading` + macOS PDFKit/VoiceOver diff).
   - Structural invariants enforced in code (`reorder_page_elements` requires an exact permutation so text can never be dropped or duplicated; `split_element` computes real character bounding boxes via PDFium).

2. **Actor Toolset (one coherent document-level session):**
   - *Progressive disclosure*: `get_document_map()` (page counts, heading outline, figures, repeated chrome across ≥3 pages, multi-column/figure anomaly pages), `inspect_pages(pages)` (annotated page images with numbered element boxes), `zoom_element(id)` (200-DPI tight crop for QR codes, small diagrams, dense tables).
   - *Semantic edits*: `set_document_metadata(title, language)`, `reorder_page_elements(page, element_ids)`, `update_elements(edits)`, `bulk_update_elements(filter, set)`, `split_element(id, split_before_text, ...)`, `merge_elements(ids, ...)`.
   - *Verification & gates*: `compile_and_verify()` runs `tag_pdf()` + `veraPDF` + `screen_reader_check`; `finish(summary)` rejects if `compile_and_verify()` is stale or if non-font `veraPDF` failures, skipped heading levels, or undescribed figures remain; `escalate_to_human(reason, pages)` is the explicit escape hatch for genuinely broken OCR/layouts.

3. **Context Pruning:**
   - Keeps at most the 4 newest page/crop images in message history, replacing older base64 payloads with compact stubs so 20–100+ page PDFs stay fast and bounded in cost.

4. **Independent Zero-Memory Vision Critic:**
   - After the actor passes deterministic gates, a fresh critic call (with no memory of the actor's rationale) inspects key compiled pages + the screen-reader transcript and returns `approve`, `revise` (giving the actor 1 bounded fix pass), or `escalate`.

## Benchmark Results (2026-12-19)

### 1. Head-to-head: `inkling-2-small` vs `deepseek-v4.1-flash-1214` (8 docs, 27 pages)
Evaluated on `flyer_01`, `ref_brochure`, `flyer_05`, `handout_06`, `handout_11`, `form_03`, `bb_pubs_363`, `slides_03` from `bench_data/fix6`:

| Metric | Baseline | v0 (`inkling-2-small`) | v0 (`deepseek-v4.1-flash-1214`) |
|---|---:|---:|---:|
| Total est. cost | — | \$0.2238 (2.8¢/doc) | **\$0.2000 (2.5¢/doc)** |
| Turns / edits | — | 60 / 76 | **44 / 118** |
| Wall-clock time | — | **3m12s (~24s/doc)** | 6m56s (~52s/doc) |
| Non-font `veraPDF` failures | 0 | 0 | 0 |
| Skipped heading levels | 0 | 0 | 0 |
| Undescribed figures | 0 | 0 | 0 |
| PDFKit `order` / `tables` / `figures` | 0.999 / 1.000 / 1.000 | 0.995 / 1.000 / 0.786 | 0.995 / 1.000 / **0.812** |

Key semantic wins for `deepseek-v4.1-flash-1214`:
- `gold_rt/ref_brochure`: solved the tri-fold panel order in 4 turns (\$0.016) with cover `"PDF/UA"` as the single H1 and accurate visual alt text (`inkling-2-small` hit the 12-turn cap and left 6 H1s).
- `heldout2/flyer_05`: described the QR code with its actual destination URL from the page (`inkling-2-small` called it `"Checklist"`).
- `heldout/slides_03`: fixed `"Figure PP1A – 1"` from H2 to `caption` and described all 5 slides consistently (baseline described slide 2 from a blind crop as *"Blue square with white abstract chain-link design"*).

### 2. v1 Stress Test (actor + independent critic + pruning + bulk tools, 53 pages)

| Document | Pages | Time | Turns / Edits | Critic | Cost | Non-font `veraPDF` | PDFKit mean (base → v1) |
|---|---:|---:|---:|---|---:|---:|---:|
| `gold_rt/ref_brochure` | 2 | 104s | 7 / 8 | `approve` | \$0.039 | 0 | 0.999 → **0.999** |
| `heldout/handout_06` | 3 | 106s | 9 / 23 | `revise` → fixed | \$0.051 | 0 | 1.000 → **1.000** |
| `heldout2/handout_06` | 24 | 354s | 16 / 106 | `revise` → fixed | \$0.182 | 0 | 0.983 → 0.979 |
| `cuny_elo_badging_in_stem_slides` | 24 | 133s | 12 / 98 | `approve` | \$0.102 | 0 | 0.971 → **0.973** |

Total across 53 pages: **\$0.37** (~0.7¢/page), 0 non-font `veraPDF` failures, 0 skipped heading levels, 0 undescribed figures. The independent critic specifically surfaced fused Docling blocks on both `handout_06` docs, directly motivating `split_element` and `merge_elements`.

### 3. v2 Parallel Harness + Clean Critic + Full Hard Gates (including 84-page NOAA report)

Upgrades in v2:
- **Parallel 4-page workers (`--workers 4`)** for docs >4 pages with immutable single-turn histories (preserving KV prefix caching), merged deterministically into a global coordinator.
- **Phase-boundary context compaction** (resets coordinator context to a compact state ledger at 16 images or before critic-revision turns, avoiding DeepSeek's 32-image provider cap without mid-phase cache busting).
- **Clean critic + re-verification**: critic sees clean rendered pages (no colliding box overlays) + full untruncated compiled headings/alt text, and re-verifies after a `revise` pass.
- **Full hard gates on `finish()`**: `non_font_verapdf == 0`, `zero_diff == True` (pixel diff check), `skipped_heading_levels == []`, `undescribed_figures == 0`, and no PDFKit regression on `figures_not_spoken` or `lists_labels_lost`.
- **Additional tools**: `split_element` (PDFium char bboxes), `merge_elements`, `update_table` (header rows/cols + caption), `preview_plan` (<50ms), `save_checkpoint` / `revert_to_checkpoint`.

| Document | Pages | Time | Batches / Edits | Critics | Cost | Zero Pixel Diff | Non-font `veraPDF` | PDFKit mean (base → v2) |
|---|---:|---:|---:|---|---:|---:|---:|---:|
| `heldout/handout_06` | 3 | **49.7s** | 0 / 11 | `['approve']` | **\$0.041** | True | 0 | 1.000 → **1.000** |
| `heldout2/handout_06` | 24 | 450s | 5 / 114 | `['revise', 'approve']` | \$0.241 | True | 0 | 0.983 → 0.982 |
| `gold_rt/noaa_spring_mt_2023` | **84** | 598s | 8 / 291 | `['revise', 'revise']` | **\$0.183** | True | 0 | 0.985 → **0.985** |

On 84-page `noaa_spring_mt_2023` (782 elements, 44 figures, 18 tables), v2 completed end-to-end for **\$0.18 (~0.22¢/page)** with 0 pixel diffs, 0 non-font `veraPDF` failures, `pdfkit_mean=0.985`, and `order=0.998`. Its independent critic even caught a subtle structural bug on page 6 (four `H3` Abbreviations subsections nested under `H2` `"LIST OF FIGURES"`).

## Path to Production Integration

1. **Expand tool coverage**: add bookmark-pruning, page-label, and table-header/span tools so one agent owns the entire semantic layer.
2. **Parallel section workers for 50–200+ page books**: keep a single global coordinator for metadata, outline consistency, and repeated chrome (`bulk_update_elements`), while fanning out page-range inspection/alt-text across concurrent bounded workers.
3. **Wire behind a feature flag in `orchestrator.py`**: reuse `app/services/llm_client.py` (for Gateway relay auth, quota accounting, and cancellation) so we can A/B test on the full 196-doc corpus and weekly NVDA runs before retiring the ~15 legacy micro-services.
