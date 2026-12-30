# PDF Accessibility App

An automated PDF remediation tool from the [CUNY AI Lab](https://ailab.gc.cuny.edu/) that converts uploaded PDFs into accessible, PDF/UA-1 compliant documents.

Upload a PDF and the app classifies it, runs OCR if needed, extracts structure, generates alt text, writes PDF/UA tags, and validates the result against veraPDF. Documents that can't be fully remediated automatically are flagged for manual review.

## Features

- **Automatic classification** of digital, mixed, and scanned PDFs
- **OCR with language auto-detection** via OCRmyPDF and Tesseract
- **Structure extraction** via [Docling](https://github.com/docling-project/docling), with optional remote `docling-serve` for GPU acceleration
- **LLM-generated alt text** for figures, with decorative-image detection
- **LLM-assisted semantic tagging** for tables, forms, reading order, and grounded text
- **Deterministic PDF/UA tag writing** via [pikepdf](https://github.com/pikepdf/pikepdf)
- **Compliance gating** with [veraPDF](https://verapdf.org/) PDF/UA-1 validation
- **Fidelity checks** for text drift, reading order, table coverage, and form labels
- **CUNY sign-in** through Doorway; each person sees only their own jobs, and model use counts against their own Gateway budget

## Tech Stack

| Layer | Technology |
|---|---|
| API and hosting | Cloudflare Worker, Durable Object, R2 |
| Pipeline runner | Python 3.12, SQLAlchemy (per-task async SQLite) |
| Frontend | React, TypeScript, Vite, Tailwind CSS 4, TanStack Query |
| PDF Processing | pikepdf, OCRmyPDF, Ghostscript, Poppler, QPDF |
| Structure Extraction | Docling (local or `docling-serve`) |
| Semantic Analysis | Open-weight vision models through the CAIL Gateway |
| Validation | veraPDF |

## Requirements

- Python 3.12+ and [uv](https://docs.astral.sh/uv/)
- [Bun](https://bun.sh/)
- [Ghostscript](https://www.ghostscript.com/)
- [OCRmyPDF](https://ocrmypdf.readthedocs.io/)
- [Tesseract](https://github.com/tesseract-ocr/tesseract)
- [Poppler](https://poppler.freedesktop.org/) (`pdftoppm`)
- [veraPDF](https://verapdf.org/) and a Java runtime
- A personal CAIL Gateway key for local evaluation; production uses the Worker relay

On macOS, install system dependencies via Homebrew. On Debian/Ubuntu, install `ghostscript`, `poppler-utils`, `tesseract-ocr`, and a Java runtime.

## Quick Start

Install backend, frontend, and Worker dependencies:

```bash
cd backend
UV_NO_CONFIG=1 uvx uv@0.13.4 sync --locked --extra dev
cd ../frontend
bun install
cd ../worker
bun install
```

The v2 development harness starts the Worker and runner with temporary local
identity keys. From `worker/`, use your personal Gateway key and a PDF:

```bash
DEV_GATEWAY_KEY="$(security find-generic-password -s cail-gateway -w)" \
DOCLING_SERVE_URL=http://localhost:5001 \
E2E_BROWSER=1 node dev/e2e.mjs /path/to/file.pdf
```

This processes the PDF and exercises the browser flow. See
[worker/README.md](worker/README.md) for the harness and
[frontend/README.md](frontend/README.md#development) for the Vite proxy.

## Docker

The image contains the Python runner and PDF tools. The Worker serves the
frontend and API separately. Configure `RUNNER_WORKER_URL` and `RUNNER_TOKEN`
for the Worker the runner should claim from; production setup is in
[deploy/actual-dell/README.md](deploy/actual-dell/README.md).

```bash
cp .env.example .env
# Set the runner credentials and Docling URL in .env.
docker compose up -d --build
```

The default command is `python -m app.runner`. It makes outbound requests and
opens no HTTP port. Docker checks the file named by `RUNNER_ALIVE_FILE`
(default `/tmp/runner-alive`), which the runner touches each time the Worker
answers a claim or a progress report. Docker's restart policy ignores an
unhealthy container, so the runner exits with an error itself when the Worker
refuses `RUNNER_TOKEN` three times in a row or hasn't answered for
`RUNNER_CONTACT_TIMEOUT_SECONDS` (default 600); its restart policy then
restarts it.

The image expects `DOCLING_SERVE_URL` to point to a remote `docling-serve`.
Set `WITH_LOCAL_DOCLING=true` before building to include local Docling and
preload its models. Evaluation containers override the command with a Python
script and disable the runner health check.

Tesseract language packs included: English, Spanish, French, German, Chinese (Simplified and Traditional), Russian, Arabic, Korean, Bengali, Polish, Hebrew, Yiddish, Haitian Creole, Hindi, Italian, Portuguese, and Japanese. Add others by extending the Dockerfile.

## Version 2 (Worker behind Doorway)

Version 2 serves the app at `https://tools.ailab.gc.cuny.edu/pdf-accessibility/`
for signed-in CUNY people. A Cloudflare Worker (`worker/`) owns the app, its
API, jobs, and files; the pipeline runs on actual-dell (`python -m app.runner`)
and takes work from the Worker. Each person's model calls use their own
Gateway budget. See [docs/architecture.md](docs/architecture.md#version-2),
[deploy/actual-dell/README.md](deploy/actual-dell/README.md), and
[worker/README.md](worker/README.md).

## Version 1 on NML (retired)

Version 1 ran on the NML host (lw4av) from `/data/pdf-accessibility-app`
until 2026-10-28, when v2 replaced it. Its container and volumes are removed
and the secrets in its `.env` files are blanked. The host's nginx now answers
`/pdf-accessibility` with a permanent redirect to v2 (`debian/alt-text.conf` in
whisper-server-nml). Local development uses the Worker and runner too.

## Configuration

Configure the app via `.env`. Key variables:

| Variable | Description | Default |
|---|---|---|
| `LLM_BASE_URL` | Chat-completions base URL (the CAIL Gateway) | `https://tools.ailab.gc.cuny.edu/v1` |
| `LLM_API_KEY` | Personal Gateway key for standalone benchmark scripts; the runner uses a task lease instead | — |
| `LLM_MODEL` | Open-weight vision model on the Gateway | `inkling-2-small` |
| `LLM_JSON_SCHEMA` | Ask for a strict JSON schema (`response_format: json_schema`). Set `true` only for a model the Gateway lists with `json` in `GET /v1/models`; otherwise requests ask for `json_object` and state the schema in the prompt | `false` |
| `LLM_MAX_REQUEST_BYTES` | Maximum complete encoded vision request body; oversized page/crop images are recompressed or downscaled before transport | `15728640` (15 MiB; the Worker's relay and the Gateway take 16) |
| `ALT_TEXT_MAX_CONCURRENCY` | Max concurrent alt-text requests per PDF | `8` |
| `ALT_TEXT_GLOBAL_MAX_CONCURRENCY` | Process-wide cap for alt-text requests | `12` |
| `MAX_UPLOAD_SIZE_BYTES` | Maximum raw upload size accepted by the app | `104857600` |
| `MAX_UPLOAD_PAGES` | Maximum pages accepted for self-service processing | `300` |
| `MAX_UPLOAD_PAGE_RENDER_PIXELS` | Maximum estimated pixels for one page rendered at `UPLOAD_PREFLIGHT_RENDER_DPI` | `300000000` |
| `MAX_UPLOAD_IMAGE_PIXELS` | Maximum pixels in the images one page draws | `75000000` |
| `MAX_UPLOAD_TOTAL_IMAGE_PIXELS` | Maximum image pixels across the PDF, added up page by page | `1000000000` |
| `MAX_UPLOAD_IMAGE_HEAVY_PAGES` | Maximum pages with at least `UPLOAD_IMAGE_HEAVY_PAGE_MIN_PIXELS` image pixels | `75` |
| `MAX_UPLOAD_OCR_SCAN_TOTAL_IMAGE_PIXELS` | Embedded scan-image pixel cap for OCR/Paper Capture PDFs | `1000000000` |
| `MAX_UPLOAD_OCR_SCAN_IMAGE_HEAVY_PAGES` | Image-heavy page cap for OCR/Paper Capture PDFs | `75` |
| `OCRMYPDF_JOBS` | OCRmyPDF worker count per PDF; keep low on shared hosts | `1` |
| `OCRMYPDF_MAX_IMAGE_MPIXELS` | OCRmyPDF image decompression ceiling per image | `75` |
| `WITH_LOCAL_DOCLING` | Include local Docling in Docker builds | `false` |
| `DOCLING_SERVE_URL` | Remote `docling-serve` URL (falls back to local Docling when unset) | — |
| `DOCLING_SERVE_TOKEN` | Shared Docling API key. The runner sends `X-Api-Key` and supports bearer-authenticated proxies | — |
| `OCR_LANGUAGE` | Fallback Tesseract language code | `eng` |
| `VERAPDF_PATH` | Path to the veraPDF binary | `verapdf` |
| `GHOSTSCRIPT_PATH` | Path to the Ghostscript binary | `gs` |

### Structure extraction with `docling-serve`

Structure extraction is the slowest pipeline step. Running a persistent `docling-serve` process eliminates cold starts and enables GPU acceleration. Start it with:

```bash
DOCLING_DEVICE=mps docling-serve run --host 0.0.0.0 --port 5001
```

Then set `DOCLING_SERVE_URL=http://localhost:5001` in `.env`. Without `DOCLING_SERVE_URL`, the app falls back to local Docling on CPU.

### OCR language detection

The app auto-detects document language during classification and selects the matching Tesseract pack for OCR. Digital and mixed PDFs use [lingua-py](https://github.com/pemistahl/lingua-py) on the extracted text. Scanned PDFs probe OCR on page 1 with every installed language pack, then run lingua-py on the result. If no pack is installed for the detected language, the app falls back to `OCR_LANGUAGE`.

On macOS, `brew install tesseract-lang` installs all packs. On Debian/Ubuntu, install individual packs with `apt install tesseract-ocr-<lang>`.

## Pipeline

Each upload runs through seven steps:

1. **Classify** — Determine whether the PDF is digital, mixed, or scanned
2. **OCR** — Add a searchable text layer to scanned pages
3. **Structure** — Extract document structure via Docling, with LLM-assisted TOC enhancement
4. **Alt Text** — Generate alt text for figures and reclassify misidentified elements
5. **Tag** — Resolve ambiguous semantics (tables, forms, reading order) via LLM, then write PDF/UA tags deterministically
6. **Validate** — Check PDF/UA-1 compliance with veraPDF
7. **Fidelity** — Verify output faithfulness (text drift, reading order, table coverage, form labels)

## Project Structure

```
backend/
  app/
    runner/           Worker task claims, pipeline execution, and view publication
    pipeline/         Classify, OCR, structure, tag, validate, fidelity
    services/         Semantic adjudication, storage, LLM client
    models.py         SQLAlchemy ORM models
    config.py         App settings
  tests/

frontend/
  src/
    pages/            Upload, Dashboard, JobDetail, Review
    components/
    api/              TanStack Query hooks
    types/

data/                 Runtime storage (git-ignored)
```

## Development

```bash
# Backend tests
cd backend
PYTHONPATH=. uv run pytest tests -q

# Frontend lint, state tests and build
cd frontend
bun run check
```

From the repository root, run the credential-free source gate (backend Ruff,
Pyright and pytest; frontend lint/tests/build; Worker checks):

```bash
./scripts/check.sh
```

Verify the effective runtime (LLM provider, Docling target, installed binaries) with:

```bash
cd backend
PYTHONPATH=. uv run python scripts/runtime_diagnostics.py
```

The Worker's `/pdf-accessibility/health` checks Worker liveness. The runner's
container health check checks its heartbeat file; runtime diagnostics above
inspect local PDF dependencies.

## Documentation

- [Sending PDFs from a script](docs/api.md)
- [Architecture](docs/architecture.md)
- [Benchmarks](docs/benchmarks.md)
- [Accessibility Coverage](ACCESSIBILITY_COVERAGE.md)
- [Accessibility Coverage Matrix](docs/a11y_coverage_matrix.md)
- [PDF/UA Rule Coverage](docs/pdfua_rule_coverage_matrix.md)
- [Backend README](backend/README.md)
- [Frontend README](frontend/README.md)

## Sign-in and models

v2 at `tools.ailab.gc.cuny.edu/pdf-accessibility/` is for signed-in CUNY
people: Doorway signs them in and checks Admission membership, and anonymous
use ended at the cutover. Every AI step calls the CAIL Gateway with rendered
page images, never PDF files. In v2 each call goes through the Worker's relay
with the person's own Gateway credential, so it counts against their budget;
the Gateway admits only open-weight models. The local development harness
uses temporary signed identities and a personal key in its dev Gateway. See
[docs/cail-integration-plan.md](docs/cail-integration-plan.md).

## License

Copyright © 2026 CUNY AI Lab, The Graduate Center, City University of New York.

This software is licensed under the [GNU Affero General Public License v3.0 or later](LICENSE) (AGPL-3.0-or-later). You may use, study, change, and share it, including for commercial purposes. If you distribute a modified version, or run one as a network service that other people use, you must make its complete source code available to them under the same license.

This license applies to every version of this repository, including earlier commits. Third-party components keep their own licenses: `worker/tools/oxlint/anti-slop/` is vendored under its own license (see its `LICENSE`).

Questions about licensing: [ailab@gc.cuny.edu](mailto:ailab@gc.cuny.edu). See CAIL's [licensing page](https://ailab.gc.cuny.edu/license/).
