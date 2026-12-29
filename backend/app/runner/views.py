"""What the Worker serves for a job, rendered by the shared response code.

The Worker applies review statuses changed since the last task (keep and
resolve) on top of these views; it does not re-implement them.
"""

import json
import logging
import math
import mimetypes
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pypdfium2 as pdfium
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import get_settings
from app.models import AltTextEntry, AppliedChange, Job, ReviewTask
from app.pdfium_guard import PDFIUM_LOCK
from app.pipeline.page_frame import PageFrame
from app.schemas import ValidationReportResponse
from app.services.applied_changes import change_to_response_payload, list_figure_changes
from app.services.html_export import export_html
from app.services.html_report import render_batch_parts, render_html_report
from app.services.job_views import job_to_response, visible_review_tasks
from app.services.pdf_preview import render_page_png_bytes
from app.services.thread_work import to_thread

logger = logging.getLogger(__name__)

OUTPUT_READY_STATUSES = frozenset({"complete", "manual_remediation"})
# Optional revision output; counterpart: worker/src/contract.ts.
DOCUMENT_HTML_FILE = "document.html"
PREVIEW_PAGES_PER_TASK = 3
PREVIEW_TARGET_KEYS = (
    "poor_links",
    "broken_links",
    "table_review_targets",
    "targets",
    "field_review_targets",
)


@dataclass
class RenderedFile:
    name: str
    body: bytes | Path
    content_type: str


@dataclass
class RenderedViews:
    job: dict[str, Any]
    files: list[RenderedFile] = field(default_factory=list)
    figures: list[int] = field(default_factory=list)
    previews: list[int] = field(default_factory=list)


def preview_pages_for_task(metadata: dict[str, Any]) -> list[int]:
    """The pages the review screen previews for one task.

    Mirrors ``previewPagesForTask`` in frontend/src/pages/reviewHelpers.ts.
    """
    pages: set[int] = set()
    listed = metadata.get("pages_to_check")
    if isinstance(listed, list):
        for item in listed:
            try:
                page = float(item)
            except (TypeError, ValueError):
                continue
            if page > 0 and page.is_integer():
                pages.add(int(page))
    for key in PREVIEW_TARGET_KEYS:
        entries = metadata.get(key)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            page = entry.get("page") if isinstance(entry, dict) else None
            if isinstance(page, int) and not isinstance(page, bool) and page > 0:
                pages.add(page)
    return sorted(pages)[:PREVIEW_PAGES_PER_TASK]


def _add_preview_highlights(tasks: list[dict], path: Path) -> None:
    targets: dict[int, list[tuple[dict, dict, bool]]] = {}
    for task in tasks:
        metadata = task["metadata"]
        pages = preview_pages_for_task(metadata)
        for key in PREVIEW_TARGET_KEYS:
            entries = metadata.get(key)
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, dict) or entry.get("page") not in pages:
                    continue
                box = entry.get("bbox")
                if isinstance(box, dict) and all(isinstance(box.get(k), (float, int)) and math.isfinite(box[k]) for k in "lbrt"):
                    targets.setdefault(entry["page"], []).append((metadata, box, "field_review_id" in entry))
    if not targets:
        return
    with PDFIUM_LOCK, closing(pdfium.PdfDocument(path)) as document:
        for number, entries in targets.items():
            if number > len(document):
                continue
            with closing(document[number - 1]) as page:
                frame = PageFrame.of(page)
            width, height = frame.width, frame.height
            if min(width, height) <= 0:
                continue
            for metadata, box, user_space in entries:
                shown = frame.to_docling(box) if user_space else box
                left, right = max(0.0, shown["l"] / width), min(1.0, shown["r"] / width)
                top, bottom = max(0.0, 1 - shown["t"] / height), min(1.0, 1 - shown["b"] / height)
                if left < right and top < bottom:
                    boxes = metadata.setdefault("preview_highlights", {}).setdefault(str(number), [])
                    boxes.append([left, top, right - left, bottom - top])


def _json_file(name: str, value: Any) -> RenderedFile:
    return RenderedFile(name, json.dumps(value).encode(), "application/json")


async def _job_with_steps(db: AsyncSession, job_id: str) -> Job:
    return (
        await db.execute(select(Job).options(selectinload(Job.steps)).where(Job.id == job_id))
    ).scalar_one()


async def render_steps(db: AsyncSession, job_id: str) -> list[dict[str, Any]]:
    return job_to_response(await _job_with_steps(db, job_id)).model_dump(mode="json")["steps"]


async def render_views(db: AsyncSession, job_id: str) -> RenderedViews:
    job = await _job_with_steps(db, job_id)
    rendered = RenderedViews(job=job_to_response(job).model_dump(mode="json"))
    if job.status not in OUTPUT_READY_STATUSES:
        return rendered

    alt_texts = list(
        (
            await db.execute(
                select(AltTextEntry)
                .where(AltTextEntry.job_id == job_id)
                .order_by(AltTextEntry.figure_index)
            )
        ).scalars()
    )
    review_tasks = list(
        (
            await db.execute(
                select(ReviewTask)
                .where(ReviewTask.job_id == job_id)
                .order_by(ReviewTask.blocking.desc(), ReviewTask.created_at.asc())
            )
        ).scalars()
    )
    reviewable_changes = list(
        (
            await db.execute(
                select(AppliedChange)
                .where(AppliedChange.job_id == job_id, AppliedChange.reviewable.is_(True))
                .order_by(AppliedChange.created_at.asc())
            )
        ).scalars()
    )
    figure_changes = await list_figure_changes(db=db, job_id=job_id)
    visible_tasks = [task.model_dump(mode="json") for task in visible_review_tasks(review_tasks)]

    preview_source = Path(job.output_path or job.input_path)
    try:
        await to_thread(_add_preview_highlights, visible_tasks, preview_source)
    except (OSError, pdfium.PdfiumError):
        logger.warning("Preview geometry unavailable for job %s", job_id)
    rendered.files += [
        _json_file("views/review-tasks.json", visible_tasks),
        _json_file(
            "views/applied-changes.json",
            [change_to_response_payload(change) for change in reviewable_changes],
        ),
        _json_file(
            "views/figure-changes.json",
            [change_to_response_payload(change) for change in figure_changes],
        ),
    ]

    if job.validation_json:
        validation = json.loads(job.validation_json)
        rendered.files += [
            _json_file(
                "views/report.json",
                ValidationReportResponse.model_validate(validation).model_dump(mode="json"),
            ),
            RenderedFile(
                "report.html",
                render_html_report(job, validation, alt_texts, review_tasks).encode(),
                "text/html; charset=utf-8",
            ),
            _json_file(
                "views/batch-parts.json",
                render_batch_parts(job, validation, alt_texts, review_tasks),
            ),
        ]

    if job.output_path and Path(job.output_path).exists():
        rendered.files.append(RenderedFile("output.pdf", Path(job.output_path), "application/pdf"))
        try:
            document = await to_thread(export_html, Path(job.output_path))
            rendered.files.append(
                RenderedFile(DOCUMENT_HTML_FILE, document.encode("utf-8"), "text/html; charset=utf-8")
            )
        except Exception as exc:
            # Exception messages and tracebacks may contain document text or
            # paths. Keep this optional-output diagnostic to identifiers/types.
            logger.warning(json.dumps({
                "event": "html_export_failed",
                "job_id": job_id,
                "error_type": type(exc).__name__,
            }))

    repair_dir = get_settings().processing_dir / job_id / "external-repair"
    repaired, check = repair_dir / "repair.pdf", repair_dir / "repair-check.json"
    if repaired.is_file() and check.is_file():
        rendered.files.extend([
            RenderedFile("repair.pdf", repaired, "application/pdf"),
            RenderedFile("repair-check.json", check, "application/json"),
        ])

    for entry in alt_texts:
        image = Path(entry.image_path) if entry.image_path else None
        if image is None or not image.exists():
            continue
        content_type = mimetypes.guess_type(image.name)[0] or "image/png"
        rendered.files.append(RenderedFile(f"figures/{entry.figure_index}", image, content_type))
        rendered.figures.append(entry.figure_index)

    pages = sorted(
        {page for task in visible_tasks for page in preview_pages_for_task(task["metadata"])}
    )
    for page in pages:
        if job.page_count and page > job.page_count:
            continue
        try:
            png = await to_thread(render_page_png_bytes, preview_source, page)
        except Exception:
            logger.exception("Could not render page %s of job %s for review", page, job_id)
            continue
        rendered.files.append(RenderedFile(f"previews/{page}", png, "image/png"))
        rendered.previews.append(page)
    return rendered
