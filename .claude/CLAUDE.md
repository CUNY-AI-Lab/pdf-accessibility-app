# PDF Accessibility App

## Project Structure
- `backend/` — FastAPI (Python 3.12, managed with `uv`)
- `frontend/` — React + Vite + TypeScript (managed with `bun`)
- `data/` — Runtime storage (git-ignored): uploads, processing, output, SQLite DB

## Development

### Backend
```bash
cd backend
uv run uvicorn app.main:app --reload --port 8001
```

### Frontend
```bash
cd frontend
bun dev
```

Frontend proxies `/api` and `/health` to `http://localhost:8001` via Vite config.

## Conventions
- Python: ruff for linting/formatting, async everywhere, type hints required
- TypeScript: strict mode, TanStack Query for server state, Tailwind CSS 4
- Database: SQLite via SQLAlchemy async + aiosqlite
- API: RESTful, all under `/api/` prefix, Pydantic schemas for validation

## Key Files
- `backend/app/main.py` — FastAPI app entry point
- `backend/app/pipeline/` — 7-step PDF accessibility pipeline
- `backend/app/api/` — API route handlers
- `backend/app/models.py` — SQLAlchemy ORM models (Job, JobStep, AltTextEntry)
- `frontend/src/pages/` — React pages (Upload, Dashboard, JobDetail, Review)
- `frontend/src/api/jobs.ts` — TanStack Query hooks for API calls

## Pipeline Steps
1. Classify (scanned vs digital + language detection)
2. OCR (OCRmyPDF, auto-detected language)
3. Structure (Docling, through docling-serve)
4. Pages (a vision LLM works on each page with tools; the step is still named `alt_text`, see `docs/model-led-harness.md`)
5. Tag (pikepdf PDF/UA)
6. Validate (veraPDF)
7. Fidelity (see below)

## Fidelity Check
Post-remediation quality gate in `backend/app/pipeline/fidelity.py`. Runs after
tagging/validation to detect content issues the validator can't catch.

Key checks: text drift, reading order, table coverage, form labels, font fidelity.

**Text drift** uses classification-aware comparison:
- **Digital PDFs**: strict symmetric similarity via `rapidfuzz` (`Indel`, threshold 0.82)
- **Mixed/Scanned PDFs**: asymmetric metrics via `rapidfuzz` — measures *containment*
  (is original text preserved in output?) and *preservation* (were original characters
  corrupted?) rather than penalizing OCR-added text. This avoids false positives when
  OCR legitimately expands the text layer.

Blocking fidelity tasks surface on the review page via `FidelityIssueCard` with
task-type-specific metadata (similarity scores, page numbers, table counts, etc.)
and a "Mark as Resolved" button. Cards show the LLM's plain-language analysis
("What we found") and suggested fix. A resolved task can be reopened. Resolving
every blocking task never changes the job's status or makes the PDF count as
compliant: the job stays `manual_remediation`, and the Worker's
`issues_resolved` says a person has been through them all. Task types are registered in
`backend/app/services/review_surface.py`.

## OCR Language Detection
Auto-detects document language during classification. Shared utilities in
`backend/app/pipeline/language.py` (BCP-47 ↔ Tesseract code mappings).

- **Digital/mixed PDFs**: text extraction via pdfminer → lingua-py detection
- **Scanned PDFs**: probe OCR on page 1 with all installed Tesseract packs →
  lingua-py on the OCR'd text
- Per-job `ocr_language` stored on the Job model; falls back to `OCR_LANGUAGE`
  env var (default: `eng`)
- Docker image includes 18 language packs (CUNY-relevant subset)

## docling-serve (Structure Extraction)
Persistent Docling HTTP server. Production uses the CUDA docling-serve 1.35.0
on actual-dell (`deploy/actual-dell/docling.compose.yml`); the v2 runner on the
same host reaches it at `http://127.0.0.1:5001`. Tailscale Serve also publishes
it on port 8444 to the tailnet, which `worker/dev/e2e.mjs` uses.

- Production config: `deploy/actual-dell/compose.yml` sets the runner's
  `DOCLING_SERVE_URL`
- Local dev: `DOCLING_DEVICE=mps docling-serve run --host 0.0.0.0 --port 5001`,
  then `DOCLING_SERVE_URL=http://localhost:5001`
- OCR engine: RapidOCR (set via `DOCLING_SERVE_OCR_ENGINE`)
- API: async — POST `/v1/convert/file/async`, poll `/v1/status/poll/{id}`, GET `/v1/result/{id}`
- Structure extraction needs `DOCLING_SERVE_URL`; there is no local fallback
