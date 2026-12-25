from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Pictures in a larger request are shrunk until it fits. The Gateway takes 16 MiB,
# and Inkling 2 Small answered requests of 14 when tested in December 2026.
DEFAULT_LLM_MAX_REQUEST_BYTES = 15 * 1024 * 1024

BASE_DIR = Path(__file__).resolve().parent.parent.parent  # pdf-accessibility-app/
PLACEHOLDER_LLM_KEYS = {
    "",
    "ollama",
    "changeme",
    "your-api-key",
    "replace_me",
}
LOCAL_LLM_HOSTS = {"localhost", "127.0.0.1", "::1"}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=BASE_DIR / ".env", extra="ignore")

    # File storage
    upload_dir: Path = BASE_DIR / "data" / "uploads"
    processing_dir: Path = BASE_DIR / "data" / "processing"
    output_dir: Path = BASE_DIR / "data" / "output"

    # Model lane: an open-weight vision model through the CAIL Gateway, given
    # rendered page images.
    llm_base_url: str = "https://tools.ailab.gc.cuny.edu/v1"
    llm_api_key: str = ""
    llm_model: str = "inkling-2-small"
    # What each model charges, in dollars a million tokens: to read, to read
    # again what it has cached, and to write. The Gateway reports no cost per
    # call, so a document's cost is worked out from its tokens at these.
    # Workers AI's published prices, December 2026.
    llm_prices: dict[str, tuple[float, float, float]] = {"inkling-2-small": (0.30, 0.10, 1.00)}
    # Ask for a strict JSON schema only for a model the Gateway lists with
    # structured output (GET /v1/models). It refuses json_schema for this
    # model, so requests ask for json_object and state the schema instead.
    llm_json_schema: bool = False
    llm_cache_breakpoints: bool = False
    # Requests ask about a page's form fields in batches and show bookmarks a
    # sample of page images.
    llm_page_candidate_batch_size: int = 12
    llm_bookmark_preview_pages: int = 4
    # Includes base64 images, all prompt text, history and the response schema.
    llm_max_request_bytes: int = Field(default=DEFAULT_LLM_MAX_REQUEST_BYTES, ge=64 * 1024)
    # The model thinks before it answers, and the thinking counts as output.
    # Over 415 Gateway requests on the gold set (December 2026) it wrote
    # 200-260 tokens a second: the longest answer, 16,088 tokens about an
    # 84-page report's headings, took 62 s, and the longest about a table
    # (7,269 tokens) took 35 s.
    llm_timeout: int = 180
    llm_pretag_timeout: int = 90
    # One table or field at a time, after its page's batch call. The longest
    # such answer, 5,548 tokens, needs about 27 s.
    llm_pretag_fallback_timeout: int = 60
    llm_strict_validation: bool = True
    auto_approve_generated_alt_text: bool = True
    skip_alt_text_generation: bool = False
    alt_text_max_concurrency: int = 8
    alt_text_global_max_concurrency: int = 12
    alt_text_cache_enabled: bool = True
    alt_text_cache_dir: Path | None = None
    auto_apply_llm_font_map: bool = True
    auto_apply_grounded_text: bool = True
    auto_apply_table_intelligence: bool = True
    auto_apply_form_intelligence: bool = True
    assist_toc_with_llm: bool = True
    assist_title_with_llm: bool = True
    assist_bookmarks_with_llm: bool = True
    # Model-led remediation: models fix every page with tools, others check it.
    use_model_led_harness: bool = False
    # Requests each model may have open at once for one document.
    llm_harness_workers: int = 24
    # Models that read every page in turn, separated by commas. One named twice
    # reads twice. Empty turns review off.
    llm_harness_review_models: str = "inkling-2-small,inkling-2-small"
    # Model that decides whether a reported problem is real. Empty: a reader
    # that did not report it.
    llm_harness_judge_model: str = ""
    # How long models think before answering: none, low, medium or high.
    llm_harness_fixer_effort: str = "low"
    llm_harness_review_effort: str = "low"
    # Requests a minute to each model, over all jobs together (0 = no set pace).
    # Either way, when a model refuses a request, every request to it waits.
    llm_model_rpm_limit: int = 0

    # veraPDF
    verapdf_path: str = "verapdf"
    verapdf_flavour: str = "ua1"

    # External binaries
    ghostscript_path: str = "gs"
    tesseract_path: str = "tesseract"
    pdftoppm_path: str = "pdftoppm"
    binary_search_dirs: str = ""

    # OCR
    # "gateway" recognizes text with ocr_model through the LLM connection
    # (llm_base_url, llm_api_key); "tesseract" runs locally.
    ocr_engine: Literal["tesseract", "gateway"] = "tesseract"
    ocr_model: str = "qwen3-vl-235b-a22b-instruct"
    # Gateway OCR waits on the network, so pages run in parallel, each within
    # a time limit (retries included) after which it falls back to Tesseract.
    ocr_gateway_jobs: int = 8
    ocr_gateway_page_seconds: int = 300
    ocr_language: str = "eng"
    ocr_rotate_pages: bool = True
    ocr_deskew: bool = True
    font_remediation_enable_force_ocr: bool = False
    font_remediation_allow_ocr_on_digital: bool = False
    font_remediation_ocr_max_pages: int = 40
    # Pages the OCR font mapping reads to recover Unicode no font data gives.
    font_remediation_ocr_tounicode_max_pages: int = 300
    font_remediation_ocr_suspect_max_pages: int = 200

    # Subprocess timeouts (seconds)
    subprocess_timeout_ocr: int = 900  # 15 min — large scanned PDFs
    subprocess_timeout_ghostscript: int = 120  # 2 min
    subprocess_timeout_validation: int = 600  # 10 min — veraPDF on large docs
    subprocess_timeout_preview: int = 30  # single page render

    # Upload limits
    max_upload_size_bytes: int = 100 * 1024 * 1024  # 100 MB
    max_upload_pages: int = 300
    # Previews render at their display width, so a poster-size page needs no
    # more memory than a letter page there.
    max_upload_page_render_pixels: int = 300_000_000
    upload_preflight_render_dpi: int = 300
    max_upload_image_pixels: int = 75_000_000
    max_upload_total_image_pixels: int = 1_000_000_000
    max_upload_image_heavy_pages: int = 75
    # Tagging no longer holds a scan's decoded images (#77): the largest CDHA
    # scan, 2,377 MP over 154 pages, peaked at 2.5 GB. OCR/Paper Capture
    # scans now share the image limits of other PDFs.
    max_upload_ocr_scan_total_image_pixels: int = 1_000_000_000
    max_upload_ocr_scan_image_heavy_pages: int = 75
    upload_image_heavy_page_min_pixels: int = 4_000_000
    # Decompression bombs: non-image Flate streams (content, fonts, forms)
    # may not decode past these, and a PDF may not hold more objects.
    max_upload_decoded_stream_bytes: int = 256 * 1024 * 1024
    max_upload_decoded_total_bytes: int = 2 * 1024 * 1024 * 1024
    max_upload_objects: int = 1_000_000
    ocrmypdf_jobs: int = 1
    ocrmypdf_max_image_mpixels: int = 75

    # LLM retry
    llm_max_retries: int = 3
    llm_pretag_max_retries: int = 0
    llm_retry_backoff_base: float = 2.0
    llm_retry_max_backoff_seconds: float = 60.0
    llm_max_concurrency: int = 4

    # Docling-serve persistent server (preferred — zero cold start)
    docling_serve_url: str = ""
    docling_serve_token: str = ""  # Shared Docling API key or bearer token for an auth proxy
    docling_serve_timeout: int = 300  # 5 min
    docling_serve_ocr_engine: str = "rapidocr"

    # Table structure from a small local vision model (PaddleOCR-VL-1.5),
    # text from the page (app/pipeline/table_model.py). Off unless a URL is
    # set: an OpenAI-compatible endpoint on the pipeline host, never the
    # Gateway. A table whose model grid does not align keeps Docling's.
    table_model_url: str = ""
    table_model_name: str = "paddleocr-vl-1.5"
    table_model_timeout: float = 60.0
    # The share of both texts that must align (born digital, then OCR'd
    # pages, whose text aligns less reliably): measured best on the
    # olmOCR-Bench tables categories.
    table_model_min_coverage: float = 0.7
    table_model_min_coverage_scan: float = 0.9
    # On scans, read a cell as the model's text where it differs from the OCR
    # text only by known OCR confusions (as /ActualText).
    table_model_scan_text: bool = False

    # Runner (v2): pulls work from the Worker at runner_worker_url, which
    # relays each job's model calls with that person's Gateway credential.
    runner_worker_url: str = ""
    runner_token: str = ""
    runner_id: str = ""
    runner_slots: int = 2
    runner_poll_seconds: float = 2.0
    runner_heartbeat_seconds: float = 30.0
    # Touched every 30 seconds while the runner is running, for its health check.
    runner_alive_file: str = ""
    # No answer from the Worker, or no Python code able to run, for this long:
    # exit with an error so Docker restarts the runner. Any task's lease
    # (3 minutes) has lapsed by then.
    runner_contact_timeout_seconds: float = 600.0
    # On SIGTERM, how long running tasks get to finish before they are handed
    # back to the queue. Keep it under the container's stop grace period.
    runner_drain_seconds: float = 40.0
    # How long a finished task waits for its threads (pikepdf, pdfium, tool
    # calls) before the runner gives up on them and restarts.
    runner_thread_join_seconds: float = 120.0

    @model_validator(mode="after")
    def validate_llm_settings(self):
        base_url = self.llm_base_url.strip()
        model = self.llm_model.strip()
        api_key = self.llm_api_key.strip()

        if not base_url:
            raise ValueError("LLM_BASE_URL must be set")
        if not model:
            raise ValueError("LLM_MODEL must be set")

        parsed = urlparse(base_url)
        if parsed.scheme not in {"http", "https"}:
            raise ValueError("LLM_BASE_URL must be a valid http(s) URL")

        host = (parsed.hostname or "").lower()
        is_local = host in LOCAL_LLM_HOSTS

        # A runner gets its endpoint and credential from each task.
        is_runner = bool(self.runner_worker_url.strip())
        if self.llm_strict_validation and not is_local and not is_runner:
            if api_key.lower() in PLACEHOLDER_LLM_KEYS:
                raise ValueError(
                    "LLM_API_KEY is required for remote LLM endpoints (set a real API key in .env)"
                )
        return self


_settings: Settings | None = None
_task_settings: ContextVar[Settings | None] = ContextVar("runner_settings", default=None)


@contextmanager
def task_settings(settings: Settings):
    token = _task_settings.set(settings)
    try:
        yield
    finally:
        _task_settings.reset(token)


def get_settings() -> Settings:
    scoped = _task_settings.get()
    if scoped is not None:
        return scoped
    global _settings
    if _settings is None:
        _settings = Settings()
    return _settings
