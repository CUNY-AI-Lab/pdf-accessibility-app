"""Step 2: OCR scanned PDFs using OCRmyPDF."""

import asyncio
import json
import logging
import math
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pikepdf

from app.config import get_settings
from app.pipeline.page_orientation import turned_copy, upright_copy
from app.pipeline.subprocess_utils import (
    SubprocessTimeout,
    communicate_with_timeout,
    subprocess_process_group_kwargs,
)
from app.services.llm_client import (
    current_model_endpoint,
    raise_if_model_access_refused,
    refuse_model_access,
)
from app.services.ocr_access import OcrJobAccess
from app.services.runtime_paths import enriched_subprocess_env
from app.services.thread_work import to_thread

logger = logging.getLogger(__name__)

GATEWAY_OCR_PLUGIN = "app.pipeline.ocr_vlm_plugin"
# Time for Tesseract to read a page after the Gateway gave up on it.
GATEWAY_PAGE_FALLBACK_SECONDS = 60
# The structure key holding the 1-based pages this step force-OCR'd: their
# text was drawn as shapes, so all of it comes from OCR (see fidelity's
# _check_forced_ocr_text).
FORCED_OCR_PAGES_KEY = "forced_ocr_pages"
# The structure key holding the 1-based pages whose misread OCR layer this step
# replaced: their text is not in the source to compare with.
REREAD_PAGES_KEY = "reread_ocr_pages"


@dataclass
class OcrResult:
    success: bool
    output_path: Path
    skipped: bool = False
    message: str = ""
    # Why it failed, in a word: "timed_out" or OCRmyPDF's exit code.
    code: str = ""


class OcrFailed(RuntimeError):
    def __init__(self, message: str, code: str):
        super().__init__(message)
        self.code = code


def build_ocrmypdf_args(
    *,
    input_path: Path,
    output_path: Path,
    language: str,
    mode: str,
    rotate_pages: bool,
    deskew: bool,
    jobs: int | None = None,
    max_image_mpixels: int | None = None,
    engine: str = "tesseract",
    pages: list[int] | None = None,
) -> list[str]:
    settings = get_settings()
    default_jobs = settings.ocr_gateway_jobs if engine == "gateway" else settings.ocrmypdf_jobs
    try:
        resolved_jobs = int(jobs if jobs is not None else default_jobs)
    except (TypeError, ValueError):
        resolved_jobs = 1
    try:
        resolved_max_image_mpixels = int(
            max_image_mpixels
            if max_image_mpixels is not None
            else settings.ocrmypdf_max_image_mpixels
        )
    except (TypeError, ValueError):
        resolved_max_image_mpixels = 75

    args = [
        sys.executable,
        "-m",
        "ocrmypdf",
        "--language",
        language,
        "--output-type",
        "pdf",
        "--jobs",
        str(max(1, resolved_jobs)),
        # Keep Pillow's decompression guard low enough that high-DPI scans fail
        # cleanly instead of expanding until the app/container is killed.
        "--max-image-mpixels",
        str(max(1, resolved_max_image_mpixels)),
    ]
    if engine == "gateway":
        args.extend(["--plugin", GATEWAY_OCR_PLUGIN])
    if mode == "redo":
        if rotate_pages:
            args.append("--rotate-pages")
        args.append("--redo-ocr")
    elif mode == "force":
        if rotate_pages:
            args.append("--rotate-pages")
        if deskew:
            args.append("--deskew")
        args.append("--force-ocr")
    else:
        # Default behavior for the primary OCR step.
        if rotate_pages:
            args.append("--rotate-pages")
        if deskew:
            args.append("--deskew")
        args.append("--skip-text")
    if pages:
        # OCRmyPDF numbers pages from 1.
        args.extend(["--pages", ",".join(str(page + 1) for page in pages)])
        # Do not optimize fonts/images on pages outside this selection.
        args.extend(["--optimize", "0"])
    args.extend([str(input_path), str(output_path)])
    return args


def _ocr_output_error(input_path: Path, output_path: Path) -> str:
    """Check the output against the whole input, even for page-limited OCR."""
    try:
        with pikepdf.open(input_path) as source:
            expected_pages = len(source.pages)
        with pikepdf.open(output_path) as output:
            actual_pages = len(output.pages)
        if actual_pages != expected_pages:
            return f"Output has {actual_pages} pages; expected {expected_pages}"
    except (OSError, pikepdf.PdfError) as exc:
        return f"Cannot open OCR output or source: {exc}"
    return ""


async def run_ocr(
    input_path: Path,
    output_path: Path,
    language: str = "eng",
    mode: str = "skip",
    *,
    rotate_pages: bool = True,
    deskew: bool = True,
    timeout_seconds: int | None = None,
    jobs: int | None = None,
    max_image_mpixels: int | None = None,
    engine: str = "tesseract",
    pages: list[int] | None = None,
    force_pages: list[int] | None = None,
) -> OcrResult:
    """Run OCRmyPDF as a subprocess to add text layer to scanned PDFs.

    OCRmyPDF is not thread-safe, so we run it as a separate process.

    With ``rotate_pages``, OCRmyPDF turns a page whose text Tesseract's
    orientation detection finds sideways with enough confidence. A page that
    is mostly picture, such as a map, rarely gives it that confidence, and
    Tesseract then reads the text it finds running sideways in a direction
    of its own choosing, sometimes upside down. A page that draws glyphs
    shows which way its text runs, even when its fonts map them to no
    Unicode, so a page whose visible glyphs mostly run sideways is turned
    upright first (see page_orientation), as OCRmyPDF turns a page it is
    confident about, and stays so.
    """
    if force_pages:
        # Rasterize only outlined pages, retaining native text elsewhere.
        # A second pass handles scanned inserts without rasterizing them again.
        remaining = sorted(set(pages or []) - set(force_pages))
        forced_output = output_path.with_name(f"{output_path.stem}.forced.pdf") if remaining else output_path
        options = dict(
            rotate_pages=rotate_pages, deskew=deskew, timeout_seconds=timeout_seconds,
            jobs=jobs, max_image_mpixels=max_image_mpixels, engine=engine,
        )
        forced = await run_ocr(
            input_path, forced_output, language, mode="force", pages=force_pages, **options,
        )
        if not forced.success or not remaining:
            return forced
        try:
            return await run_ocr(
                forced.output_path, output_path, language, mode=mode, pages=remaining, **options,
            )
        finally:
            forced_output.unlink(missing_ok=True)
    logger.info(f"Running OCR on {input_path.name} (language={language}, engine={engine})")
    if engine == "gateway":
        raise_if_model_access_refused()
    # The directory lasts through both OCRmyPDF attempts, is shared by every
    # page process, and is never reused by a later job.
    with tempfile.TemporaryDirectory(prefix="ocr-access-") as access_dir:
        ocr_input, turned = input_path, {}
        if rotate_pages:
            ocr_input, turned = await to_thread(
                upright_copy, input_path, Path(access_dir) / "upright", pages
            )
        args = build_ocrmypdf_args(
            input_path=ocr_input,
            output_path=output_path,
            language=language,
            mode=mode,
            rotate_pages=rotate_pages,
            deskew=deskew,
            jobs=jobs,
            max_image_mpixels=max_image_mpixels,
            engine=engine,
            pages=pages,
        )
        result = await _run_ocr_process(
            args, input_path, output_path, engine, mode, jobs, timeout_seconds, Path(access_dir),
        )
    if turned and result.success and not result.skipped:
        note = f"Turned sideways page(s) {sorted(i + 1 for i in turned)} upright to read them"
        result.message = "; ".join(filter(None, [note, result.message]))
    return result


async def read_again(
    input_path: Path, output_path: Path, language: str, misread: Mapping[int, int], **options: Any
) -> OcrResult:
    """Replace the misread OCR layers of the pages (0-based) in ``misread``,
    each with the /Rotate that shows its print upright, which it is read at and
    keeps. OCRmyPDF does not do this to a file with a form or a signature."""
    with tempfile.TemporaryDirectory(prefix="ocr-turned-") as directory:
        turned = await to_thread(turned_copy, input_path, Path(directory), misread)
        return await run_ocr(
            turned, output_path, language, mode="redo", pages=sorted(misread), **options
        )


async def _run_ocr_process(
    args: list[str], input_path: Path, output_path: Path, engine: str, mode: str,
    jobs: int | None, timeout_seconds: int | None, access_dir: Path,
) -> OcrResult:
    env = enriched_subprocess_env()
    if engine == "gateway":
        settings = get_settings()
        env["CAIL_OCR_ACCESS_DIR"] = str(access_dir)
        endpoint = current_model_endpoint(settings)
        env["CAIL_OCR_BASE_URL"] = endpoint.base_url
        env["CAIL_OCR_HEADERS"] = json.dumps(endpoint.headers)
        env["CAIL_OCR_MAX_REQUEST_BYTES"] = str(settings.llm_max_request_bytes)
        env["CAIL_OCR_MODEL"] = settings.ocr_model
        env["CAIL_OCR_PAGE_SECONDS"] = str(settings.ocr_gateway_page_seconds)
        # Pages run in rounds of --jobs, each round within the page limit, so
        # the whole run can take longer than the configured OCR timeout.
        with pikepdf.open(input_path) as pdf:
            rounds = math.ceil(len(pdf.pages) / max(1, jobs or settings.ocr_gateway_jobs))
        needed = rounds * (settings.ocr_gateway_page_seconds + GATEWAY_PAGE_FALLBACK_SECONDS)
        timeout_seconds = max(timeout_seconds or 0, needed)

    warnings: list[str] = []
    for attempt in range(2):
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            **subprocess_process_group_kwargs(),
        )
        try:
            stdout, stderr = await communicate_with_timeout(proc, timeout_seconds)
        except SubprocessTimeout:
            if refusal := OcrJobAccess(access_dir).refusal:
                raise refuse_model_access(refusal)
            msg = f"OCR timed out after {timeout_seconds}s"
            logger.error(msg)
            return OcrResult(success=False, output_path=input_path, message=msg, code="timed_out")

        if refusal := OcrJobAccess(access_dir).refusal:
            raise refuse_model_access(refusal)
        if engine == "gateway":
            raise_if_model_access_refused()
        stderr_text = stderr.decode("utf-8", errors="replace")
        stdout_text = stdout.decode("utf-8", errors="replace")

        if proc.returncode == 4 or (attempt == 1 and proc.returncode == 0):
            output_error = _ocr_output_error(input_path, output_path)
            if not output_error:
                if proc.returncode == 4:
                    warning = (
                        "OCRmyPDF exited with code 4 (invalid output PDF), but the output "
                        "opens with pikepdf and has the expected page count; continuing"
                    )
                    logger.warning(warning)
                    warnings.append(warning)
                return OcrResult(
                    success=True, output_path=output_path, message="; ".join(warnings)
                )
            if attempt == 0:
                warning = (
                    f"OCRmyPDF exited with code 4 and the output is unusable: {output_error}; "
                    "retrying once with --output-type pdf -O0 (optimization disabled)"
                )
                logger.warning(warning)
                warnings.append(warning)
                # Do not let the retry mistake the first attempt's file for new output.
                output_path.unlink(missing_ok=True)
                args[-2:-2] = ["-O0"]
                continue
            msg = (
                f"OCR failed after retry (exit {proc.returncode}): {output_error}; "
                f"{stderr_text or stdout_text}"
            )
            logger.error(msg)
            return OcrResult(
                success=False, output_path=input_path, message=msg, code=f"exit_{proc.returncode}"
            )

        if proc.returncode == 0:
            logger.info(f"OCR complete: {output_path.name}")
            return OcrResult(success=True, output_path=output_path)
        elif proc.returncode == 6 and mode == "skip":
            # Exit code 6 = "file already has text" — not an error
            logger.info(f"OCR skipped (already has text): {input_path.name}")
            return OcrResult(
                success=True,
                output_path=input_path,  # Use original
                skipped=True,
                message="File already contains text",
            )
        else:
            msg = f"OCR failed (exit {proc.returncode}): {stderr_text or stdout_text}"
            logger.error(msg)
            return OcrResult(
                success=False, output_path=input_path, message=msg, code=f"exit_{proc.returncode}"
            )

    raise AssertionError("OCR retry loop must return a result")
