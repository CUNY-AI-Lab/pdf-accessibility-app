#!/usr/bin/env python3
"""Run structure/tagging/validation benchmarks across a local PDF corpus."""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import re
import shutil
import sqlite3
import time
import uuid
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

import pikepdf
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import get_settings
from app.models import AppliedChange, Base, Job, JobStep, ReviewTask
from app.pipeline.orchestrator import run_pipeline
from app.services.file_storage import cleanup_job_files
from app.services.llm_client import track_llm_usage
from app.services.pipeline_progress import NullProgress, ProgressReporter
from app.services.review_state import transition_review

ROOT_DIR = Path(__file__).resolve().parents[1]
OUTPUT_ROOT = ROOT_DIR / "data" / "benchmarks"
DEFAULT_SCAN_ROOTS = [
    Path("/Users/stephenzweibel/Downloads"),
    Path("/Users/stephenzweibel/Documents"),
    Path("/Users/stephenzweibel/Desktop"),
]
EXCLUDE_PARTS = {
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    ".trash",
    "Library",
}
EXCLUDE_NAME_SUFFIXES = (
    "_tagged.pdf",
    "_fontfix_tagged.pdf",
    "_fontfix_ocred.pdf",
    "_fontfix_repair_dicts.pdf",
    "_fontfix_repair_tounicode.pdf",
    ".gsfix.pdf",
    ".repaired.pdf",
)
EXCLUDE_NAME_EXACT = {
    "repaired_input.pdf",
}
PIPELINE_STEPS = ("classify", "ocr", "structure", "alt_text", "tagging", "validation", "fidelity")
BENCHMARK_OWNER_SESSION_HASH = "benchmark-session"


@dataclass
class DocMetrics:
    source_path: str
    file_size_bytes: int
    pages: int
    link_annots_in_source: int
    source_has_forms: bool
    classification: str
    structure_secs: float
    tagging_secs: float
    validation_secs: float
    total_secs: float
    llm_requests: int
    llm_prompt_tokens: int
    llm_completion_tokens: int
    llm_total_tokens: int
    llm_cost_usd: float
    structure_ok: bool
    tag_ok: bool
    validation_ok: bool
    error: str
    baseline_validator: str
    baseline_compliant: bool
    baseline_validation_errors: int
    baseline_validation_warnings: int
    validator: str
    final_status: str
    compliant: bool
    fidelity_passed: bool
    validation_errors: int
    validation_warnings: int
    validation_errors_reduced: int
    validation_warnings_reduced: int
    review_tasks_total: int
    blocking_review_tasks: int
    blocking_validation_tasks: int
    blocking_fidelity_tasks: int
    advisory_review_tasks: int
    font_lane_attempted: bool
    font_lane_applied: bool
    font_lane_first_errors: int
    font_lane_first_warnings: int
    font_lane_second_errors: int
    font_lane_second_warnings: int
    elements_total: int
    elements_headings: int
    elements_figures: int
    elements_tables: int
    elements_list_items: int
    elements_toc_captions: int
    elements_toc_items: int
    tags_total: int
    struct_elems_created: int
    headings_tagged: int
    figures_tagged: int
    decorative_figures_artifacted: int
    tables_tagged: int
    lists_tagged: int
    links_tagged: int
    bookmarks_added: int
    toc_llm_assist_attempted: bool
    toc_llm_assist_applied: bool
    toc_llm_groups_considered: int
    toc_llm_groups_applied: int
    heading_coverage: float
    figure_coverage: float
    table_coverage: float
    list_coverage: float
    link_coverage: float


def _should_skip(path: Path) -> bool:
    lowered = [part.lower() for part in path.parts]
    if any(ex.lower() in lowered for ex in EXCLUDE_PARTS):
        return True

    name = path.name.lower()
    if name.startswith("accessible_"):
        return True
    if name in EXCLUDE_NAME_EXACT:
        return True
    if any(name.endswith(pattern) for pattern in EXCLUDE_NAME_SUFFIXES):
        return True

    return False


def discover_pdfs(
    *,
    exclude_wac: bool = False,
    scan_roots: list[Path] | None = None,
) -> list[Path]:
    roots = scan_roots if scan_roots is not None else list(DEFAULT_SCAN_ROOTS)
    found: dict[str, Path] = {}
    for root in roots:
        if not root.exists():
            continue
        if root.is_file():
            if root.suffix.lower() == ".pdf" and not _should_skip(root):
                found[str(root.resolve())] = root
            continue
        for path in root.rglob("*.pdf"):
            if _should_skip(path):
                continue
            key = str(path.resolve())
            found[key] = path

    wac = ROOT_DIR / "test_wac.pdf"
    if scan_roots is None and wac.exists() and not exclude_wac:
        found[str(wac.resolve())] = wac

    # most-recent first
    ordered = sorted(
        found.values(),
        key=lambda p: p.stat().st_mtime if p.exists() else 0.0,
        reverse=True,
    )
    return ordered


def _safe_ratio(num: int, denom: int) -> float:
    if denom <= 0:
        return 1.0
    return num / denom


def _violation_count(validation, severity: str) -> int:
    total = 0
    for violation in validation.violations:
        if severity == "error" and violation.severity != "error":
            continue
        if severity != "error" and violation.severity == "error":
            continue
        count = violation.count if isinstance(violation.count, int) and violation.count > 0 else 1
        total += count
    return total


def _count_source_features(path: Path) -> tuple[int, int, bool]:
    try:
        with pikepdf.open(str(path)) as pdf:
            total = 0
            for page in pdf.pages:
                annots = page.get("/Annots")
                if not isinstance(annots, pikepdf.Array):
                    continue
                for annot in annots:
                    try:
                        if annot.get("/Subtype") == pikepdf.Name("/Link"):
                            total += 1
                    except Exception:
                        continue
            has_forms = bool(pdf.Root.get("/AcroForm"))
            return len(pdf.pages), total, has_forms
    except Exception:
        return -1, 0, False


def _parse_json(raw: str | None) -> dict:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _violation_payload_count(violation: dict) -> int:
    count = violation.get("count", 0)
    return count if isinstance(count, int) and count > 0 else 1


def _build_rule_backlog(workflow_db_path: Path) -> list[dict]:
    if not workflow_db_path.exists():
        return []

    backlog_by_rule: dict[str, dict] = {}
    with sqlite3.connect(workflow_db_path) as conn:
        rows = conn.execute(
            """
            select filename, validation_json
            from jobs
            where validation_json is not null and validation_json != ''
            """
        ).fetchall()

    for filename, raw_validation in rows:
        validation_json = _parse_json(raw_validation)
        violations = validation_json.get("violations", [])
        if not isinstance(violations, list):
            continue

        for violation in violations:
            if not isinstance(violation, dict):
                continue
            if str(violation.get("severity", "")).strip() != "error":
                continue

            rule_id = str(violation.get("rule_id", "") or "").strip()
            if not rule_id:
                continue

            count = _violation_payload_count(violation)
            entry = backlog_by_rule.setdefault(
                rule_id,
                {
                    "rule_id": rule_id,
                    "description": str(violation.get("description", "") or "").strip(),
                    "category": str(violation.get("category", "") or "").strip() or None,
                    "fix_hint": str(violation.get("fix_hint", "") or "").strip() or None,
                    "total_errors": 0,
                    "documents": {},
                },
            )
            entry["total_errors"] += count
            entry["documents"][filename] = entry["documents"].get(filename, 0) + count

    backlog: list[dict] = []
    for entry in backlog_by_rule.values():
        doc_items = sorted(
            entry["documents"].items(),
            key=lambda item: (-item[1], item[0].lower()),
        )
        backlog.append(
            {
                "rule_id": entry["rule_id"],
                "description": entry["description"],
                "category": entry["category"],
                "fix_hint": entry["fix_hint"],
                "total_errors": entry["total_errors"],
                "documents_affected": len(doc_items),
                "documents": [
                    {"filename": filename, "errors": errors} for filename, errors in doc_items
                ],
            }
        )

    backlog.sort(
        key=lambda entry: (
            -entry["total_errors"],
            -entry["documents_affected"],
            entry["rule_id"],
        )
    )
    return backlog


def _build_review_backlog(workflow_db_path: Path) -> list[dict]:
    if not workflow_db_path.exists():
        return []

    backlog_by_task: dict[tuple[str, str, bool], dict] = {}
    with sqlite3.connect(workflow_db_path) as conn:
        rows = conn.execute(
            """
            select jobs.filename, review_tasks.task_type, review_tasks.title,
                   review_tasks.severity, review_tasks.source, review_tasks.blocking
            from review_tasks
            join jobs on jobs.id = review_tasks.job_id
            """
        ).fetchall()

    for filename, task_type, title, severity, source, blocking in rows:
        key = (
            str(task_type or "").strip() or "manual_review",
            str(source or "").strip() or "fidelity",
            bool(blocking),
        )
        entry = backlog_by_task.setdefault(
            key,
            {
                "task_type": key[0],
                "title": str(title or "").strip() or "Manual review task",
                "severity": str(severity or "").strip() or "medium",
                "source": key[1],
                "blocking": key[2],
                "documents": {},
            },
        )
        entry["documents"][filename] = entry["documents"].get(filename, 0) + 1

    backlog: list[dict] = []
    for entry in backlog_by_task.values():
        doc_items = sorted(
            entry["documents"].items(),
            key=lambda item: (-item[1], item[0].lower()),
        )
        backlog.append(
            {
                "task_type": entry["task_type"],
                "title": entry["title"],
                "severity": entry["severity"],
                "source": entry["source"],
                "blocking": entry["blocking"],
                "documents_affected": len(doc_items),
                "occurrences": sum(count for _, count in doc_items),
                "documents": [
                    {"filename": filename, "occurrences": count} for filename, count in doc_items
                ],
            }
        )

    backlog.sort(
        key=lambda entry: (
            0 if entry["blocking"] else 1,
            -entry["documents_affected"],
            -entry["occurrences"],
            entry["task_type"],
        )
    )
    return backlog


def _step_duration_secs(step: JobStep | None) -> float:
    if not step or not step.started_at or not step.completed_at:
        return 0.0
    return max(0.0, (step.completed_at - step.started_at).total_seconds())


async def _init_workflow_db(db_path: Path) -> tuple:
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    return engine, session_maker


async def _finalize_review_if_needed(
    job_id: str,
    session_maker: async_sessionmaker[AsyncSession],
) -> None:
    """Acknowledge finished benchmark decisions without scheduling another run."""
    async with session_maker() as db:
        job = await db.get(Job, job_id)
        if job is None or job.status not in {"complete", "manual_remediation"}:
            return
        changes = (
            await db.execute(
                select(AppliedChange)
                .where(
                    AppliedChange.job_id == job_id,
                    AppliedChange.review_status == "pending_review",
                    AppliedChange.reviewable.is_(True),
                )
                .order_by(AppliedChange.created_at.asc())
            )
        ).scalars().all()
        if not changes:
            return
        for change in changes:
            await transition_review(db, change, "kept")
        job.updated_at = datetime.now(UTC)
        await db.commit()


async def benchmark_one_workflow(
    pdf_path: Path,
    run_dir: Path,
    settings,
    session_maker: async_sessionmaker[AsyncSession],
    job_manager: ProgressReporter,
) -> DocMetrics:
    started = time.perf_counter()
    pages, source_links, source_has_forms = _count_source_features(pdf_path)
    size = pdf_path.stat().st_size if pdf_path.exists() else 0

    structure_secs = 0.0
    tagging_secs = 0.0
    validation_secs = 0.0
    structure_ok = False
    tag_ok = False
    validation_ok = False
    error = ""

    baseline_validator = "unknown"
    baseline_compliant = False
    baseline_validation_errors = 0
    baseline_validation_warnings = 0
    validator = "unknown"
    final_status = "unknown"
    compliant = False
    fidelity_passed = False
    validation_errors = 0
    validation_warnings = 0
    validation_errors_reduced = 0
    validation_warnings_reduced = 0
    review_tasks_total = 0
    blocking_review_tasks = 0
    blocking_validation_tasks = 0
    blocking_fidelity_tasks = 0
    advisory_review_tasks = 0

    font_lane_attempted = False
    font_lane_applied = False
    font_lane_first_errors = 0
    font_lane_first_warnings = 0
    font_lane_second_errors = 0
    font_lane_second_warnings = 0

    classification_type = "unknown"
    elements_total = 0
    elements_headings = 0
    elements_figures = 0
    elements_tables = 0
    elements_list_items = 0
    elements_toc_captions = 0
    elements_toc_items = 0
    tags_total = 0
    struct_elems_created = 0
    headings_tagged = 0
    figures_tagged = 0
    decorative_figures_artifacted = 0
    tables_tagged = 0
    lists_tagged = 0
    links_tagged = 0
    bookmarks_added = 0
    toc_llm_assist_attempted = False
    toc_llm_assist_applied = False
    toc_llm_groups_considered = 0
    toc_llm_groups_applied = 0
    llm_requests = 0
    llm_prompt_tokens = 0
    llm_completion_tokens = 0
    llm_total_tokens = 0
    llm_cost_usd = 0.0

    job_id = str(uuid.uuid4())

    try:
        async with session_maker() as db:
            job = Job(
                id=job_id,
                filename=pdf_path.name,
                original_filename=pdf_path.name,
                owner_session_hash=BENCHMARK_OWNER_SESSION_HASH,
                status="queued",
                input_path=str(pdf_path),
                file_size_bytes=size,
            )
            db.add(job)
            for step_name in PIPELINE_STEPS:
                db.add(JobStep(job_id=job_id, step_name=step_name))
            await db.commit()

        with track_llm_usage() as llm_usage:
            await run_pipeline(job_id, session_maker, settings, job_manager)
            await _finalize_review_if_needed(job_id, session_maker)
        llm_requests = llm_usage.request_count
        llm_prompt_tokens = llm_usage.prompt_tokens
        llm_completion_tokens = llm_usage.completion_tokens
        llm_total_tokens = llm_usage.total_tokens
        llm_cost_usd = llm_usage.cost_usd

        async with session_maker() as db:
            job = await db.get(Job, job_id)
            if not job:
                raise RuntimeError("Workflow benchmark job not found after execution")

            if job.error:
                error = re.sub(r"\s+", " ", str(job.error)).strip()

            classification_type = (job.classification or "unknown").strip() or "unknown"
            structure_json = _parse_json(job.structure_json)
            if structure_json:
                (run_dir / f"{pdf_path.stem}_workflow_structure.json").write_text(
                    json.dumps(structure_json, indent=2, sort_keys=True) + "\n"
                )
            validation_json = _parse_json(job.validation_json)
            fidelity_json = _parse_json(job.fidelity_json)
            final_status = str(job.status or "unknown")

            elements = structure_json.get("elements")
            if isinstance(elements, list):
                elements_total = len(elements)
                elements_headings = sum(
                    1 for e in elements if isinstance(e, dict) and e.get("type") == "heading"
                )
                elements_figures = sum(
                    1 for e in elements if isinstance(e, dict) and e.get("type") == "figure"
                )
                elements_tables = sum(
                    1 for e in elements if isinstance(e, dict) and e.get("type") == "table"
                )
                elements_list_items = sum(
                    1 for e in elements if isinstance(e, dict) and e.get("type") == "list_item"
                )
                elements_toc_captions = sum(
                    1 for e in elements if isinstance(e, dict) and e.get("type") == "toc_caption"
                )
                elements_toc_items = sum(
                    1
                    for e in elements
                    if isinstance(e, dict) and e.get("type") in {"toc_item", "toc_item_table"}
                )

            steps_result = await db.execute(select(JobStep).where(JobStep.job_id == job_id))
            steps = {step.step_name: step for step in steps_result.scalars().all()}
            structure_step = steps.get("structure")
            tagging_step = steps.get("tagging")
            validation_step = steps.get("validation")

            structure_ok = bool(structure_step and structure_step.status == "complete")
            tag_ok = bool(tagging_step and tagging_step.status == "complete")
            validation_ok = bool(validation_step and validation_step.status == "complete")

            structure_secs = _step_duration_secs(structure_step)
            tagging_secs = _step_duration_secs(tagging_step)
            validation_secs = _step_duration_secs(validation_step)

            structure_metrics = (
                _parse_json(structure_step.result_json)
                if structure_step and structure_step.result_json
                else {}
            )
            if isinstance(structure_metrics, dict):
                toc_assist = structure_metrics.get("toc_llm_assist", {})
                if isinstance(toc_assist, dict):
                    toc_llm_assist_attempted = bool(toc_assist.get("attempted", False))
                    toc_llm_assist_applied = bool(toc_assist.get("applied", False))
                    toc_llm_groups_considered = int(toc_assist.get("groups_considered", 0) or 0)
                    toc_llm_groups_applied = int(toc_assist.get("groups_applied", 0) or 0)

            tagging_metrics = validation_json.get("tagging", {})
            if isinstance(tagging_metrics, dict):
                headings_tagged = int(tagging_metrics.get("headings_tagged", 0) or 0)
                figures_tagged = int(tagging_metrics.get("figures_tagged", 0) or 0)
                decorative_figures_artifacted = int(
                    tagging_metrics.get("decorative_figures_artifacted", 0) or 0
                )
                tables_tagged = int(tagging_metrics.get("tables_tagged", 0) or 0)
                lists_tagged = int(tagging_metrics.get("lists_tagged", 0) or 0)
                links_tagged = int(tagging_metrics.get("links_tagged", 0) or 0)
                bookmarks_added = int(tagging_metrics.get("bookmarks_added", 0) or 0)
                struct_elems_created = (
                    headings_tagged
                    + figures_tagged
                    + tables_tagged
                    + lists_tagged
                    + links_tagged
                    + decorative_figures_artifacted
                )
                tags_total = struct_elems_created

            baseline_metrics = validation_json.get("baseline", {})
            if isinstance(baseline_metrics, dict):
                baseline_compliant = bool(baseline_metrics.get("compliant", False))
                baseline_validator = str(baseline_metrics.get("validator", "unknown") or "unknown")
                summary = baseline_metrics.get("summary", {})
                if isinstance(summary, dict):
                    baseline_validation_errors = int(summary.get("errors", 0) or 0)
                    baseline_validation_warnings = int(summary.get("warnings", 0) or 0)

            validator = str(validation_json.get("validator", "unknown") or "unknown")
            compliant = bool(validation_json.get("compliant", False))
            fidelity_passed = bool(fidelity_json.get("passed", False))

            summary_metrics = validation_json.get("summary", {})
            if isinstance(summary_metrics, dict):
                validation_errors = int(summary_metrics.get("errors", 0) or 0)
                validation_warnings = int(summary_metrics.get("warnings", 0) or 0)

            remediation_metrics = validation_json.get("remediation", {})
            if isinstance(remediation_metrics, dict):
                validation_errors_reduced = int(remediation_metrics.get("errors_reduced", 0) or 0)
                validation_warnings_reduced = int(
                    remediation_metrics.get("warnings_reduced", 0) or 0
                )
                font_metrics = remediation_metrics.get("font_remediation", {})
                if isinstance(font_metrics, dict):
                    font_lane_attempted = bool(font_metrics.get("attempted", False))
                    font_lane_applied = bool(font_metrics.get("applied", False))
                    font_lane_first_errors = int(font_metrics.get("first_pass_errors", 0) or 0)
                    font_lane_first_warnings = int(font_metrics.get("first_pass_warnings", 0) or 0)
                    font_lane_second_errors = int(font_metrics.get("second_pass_errors", 0) or 0)
                    font_lane_second_warnings = int(
                        font_metrics.get("second_pass_warnings", 0) or 0
                    )

            review_tasks_result = await db.execute(
                select(ReviewTask).where(ReviewTask.job_id == job_id)
            )
            review_tasks = review_tasks_result.scalars().all()
            review_tasks_total = len(review_tasks)
            blocking_review_tasks = sum(1 for task in review_tasks if bool(task.blocking))
            blocking_validation_tasks = sum(
                1
                for task in review_tasks
                if bool(task.blocking) and str(task.source) == "validation"
            )
            blocking_fidelity_tasks = sum(
                1
                for task in review_tasks
                if bool(task.blocking) and str(task.source) != "validation"
            )
            advisory_review_tasks = review_tasks_total - blocking_review_tasks

            output_path = Path(job.output_path) if job.output_path else None
            if output_path and output_path.exists():
                dest = run_dir / f"{pdf_path.stem}_workflow_output.pdf"
                shutil.copy2(output_path, dest)

            if not validation_json and not error:
                if job.status == "manual_remediation":
                    blocking_pending = sum(
                        1
                        for task in review_tasks
                        if bool(task.blocking) and str(task.status) == "pending_review"
                    )
                    pending_changes = await db.execute(
                        select(AppliedChange).where(
                            AppliedChange.job_id == job_id,
                            AppliedChange.review_status == "pending_review",
                            AppliedChange.reviewable.is_(True),
                        )
                    )
                    pending_change_count = len(pending_changes.scalars().all())
                    if blocking_pending or pending_change_count:
                        pending_parts: list[str] = []
                        if pending_change_count:
                            pending_parts.append(
                                f"{pending_change_count} applied change review item(s)"
                            )
                        if blocking_pending:
                            pending_parts.append(f"{blocking_pending} blocking review item(s)")
                        error = "Review still pending: " + " and ".join(pending_parts)
                    else:
                        error = (
                            "Workflow finished in review without validation or pending review items"
                        )
                else:
                    error = f"Workflow finished with status={job.status} but no validation payload"

    except Exception as exc:
        error = re.sub(r"\s+", " ", str(exc)).strip()
    finally:
        cleanup_job_files(job_id, input_path=None)

    total_secs = time.perf_counter() - started
    return DocMetrics(
        source_path=str(pdf_path),
        file_size_bytes=size,
        pages=pages,
        link_annots_in_source=source_links,
        source_has_forms=source_has_forms,
        classification=classification_type,
        structure_secs=round(structure_secs, 3),
        tagging_secs=round(tagging_secs, 3),
        validation_secs=round(validation_secs, 3),
        total_secs=round(total_secs, 3),
        llm_requests=llm_requests,
        llm_prompt_tokens=llm_prompt_tokens,
        llm_completion_tokens=llm_completion_tokens,
        llm_total_tokens=llm_total_tokens,
        llm_cost_usd=round(llm_cost_usd, 6),
        structure_ok=structure_ok,
        tag_ok=tag_ok,
        validation_ok=validation_ok,
        error=error,
        baseline_validator=baseline_validator,
        baseline_compliant=baseline_compliant,
        baseline_validation_errors=baseline_validation_errors,
        baseline_validation_warnings=baseline_validation_warnings,
        validator=validator,
        final_status=final_status,
        compliant=compliant,
        fidelity_passed=fidelity_passed,
        validation_errors=validation_errors,
        validation_warnings=validation_warnings,
        validation_errors_reduced=validation_errors_reduced,
        validation_warnings_reduced=validation_warnings_reduced,
        review_tasks_total=review_tasks_total,
        blocking_review_tasks=blocking_review_tasks,
        blocking_validation_tasks=blocking_validation_tasks,
        blocking_fidelity_tasks=blocking_fidelity_tasks,
        advisory_review_tasks=advisory_review_tasks,
        font_lane_attempted=font_lane_attempted,
        font_lane_applied=font_lane_applied,
        font_lane_first_errors=font_lane_first_errors,
        font_lane_first_warnings=font_lane_first_warnings,
        font_lane_second_errors=font_lane_second_errors,
        font_lane_second_warnings=font_lane_second_warnings,
        elements_total=elements_total,
        elements_headings=elements_headings,
        elements_figures=elements_figures,
        elements_tables=elements_tables,
        elements_list_items=elements_list_items,
        elements_toc_captions=elements_toc_captions,
        elements_toc_items=elements_toc_items,
        tags_total=tags_total,
        struct_elems_created=struct_elems_created,
        headings_tagged=headings_tagged,
        figures_tagged=figures_tagged,
        decorative_figures_artifacted=decorative_figures_artifacted,
        tables_tagged=tables_tagged,
        lists_tagged=lists_tagged,
        links_tagged=links_tagged,
        bookmarks_added=bookmarks_added,
        toc_llm_assist_attempted=toc_llm_assist_attempted,
        toc_llm_assist_applied=toc_llm_assist_applied,
        toc_llm_groups_considered=toc_llm_groups_considered,
        toc_llm_groups_applied=toc_llm_groups_applied,
        heading_coverage=round(_safe_ratio(headings_tagged, elements_headings), 3),
        figure_coverage=round(_safe_ratio(figures_tagged, elements_figures), 3),
        table_coverage=round(_safe_ratio(tables_tagged, elements_tables), 3),
        list_coverage=round(_safe_ratio(lists_tagged, elements_list_items), 3),
        link_coverage=round(_safe_ratio(links_tagged, source_links), 3),
    )


def write_outputs(output_dir: Path, rows: list[DocMetrics]) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    csv_path = output_dir / "corpus_summary.csv"
    json_path = output_dir / "corpus_summary.json"
    md_path = output_dir / "corpus_report.md"
    rule_backlog_path = output_dir / "rule_backlog.json"
    review_backlog_path = output_dir / "review_backlog.json"

    dict_rows = [asdict(r) for r in rows]
    fields = list(dict_rows[0].keys()) if dict_rows else []

    with csv_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(dict_rows)

    with json_path.open("w", encoding="utf-8") as f:
        json.dump(dict_rows, f, indent=2)

    rule_backlog = _build_rule_backlog(output_dir / "workflow_benchmark.sqlite3")
    with rule_backlog_path.open("w", encoding="utf-8") as f:
        json.dump(rule_backlog, f, indent=2)

    review_backlog = _build_review_backlog(output_dir / "workflow_benchmark.sqlite3")
    with review_backlog_path.open("w", encoding="utf-8") as f:
        json.dump(review_backlog, f, indent=2)

    total = len(rows)
    completed = [r for r in rows if r.error == ""]
    failed = [r for r in rows if r.error != ""]
    compliant = [r for r in completed if r.compliant]
    fidelity_passed = [r for r in completed if r.fidelity_passed]
    release_ready = [r for r in completed if r.final_status == "complete"]
    manual_remediation = [r for r in completed if r.final_status == "manual_remediation"]
    non_compliant = [r for r in completed if not r.compliant]
    font_attempted = [r for r in completed if r.font_lane_attempted]
    font_applied = [r for r in completed if r.font_lane_applied]
    toc_assist_attempted = [r for r in completed if r.toc_llm_assist_attempted]
    toc_assist_applied = [r for r in completed if r.toc_llm_assist_applied]
    font_improved = [
        r
        for r in completed
        if r.font_lane_attempted
        and (
            r.font_lane_second_errors < r.font_lane_first_errors
            or (
                r.font_lane_second_errors == r.font_lane_first_errors
                and r.font_lane_second_warnings < r.font_lane_first_warnings
            )
        )
    ]
    link_gaps = sorted(
        [r for r in completed if r.link_annots_in_source > 0 and r.link_coverage < 1.0],
        key=lambda r: r.link_coverage,
    )
    heading_gaps = sorted(
        [r for r in completed if r.elements_headings > 0 and r.heading_coverage < 1.0],
        key=lambda r: r.heading_coverage,
    )

    with md_path.open("w", encoding="utf-8") as f:
        f.write("# Corpus Accessibility Benchmark Report\n\n")
        f.write(f"Generated: {datetime.now().isoformat()}\n\n")
        f.write("## Summary\n\n")
        baseline_errors = sum(r.baseline_validation_errors for r in completed)
        baseline_warnings = sum(r.baseline_validation_warnings for r in completed)
        remediated_errors = sum(r.validation_errors for r in completed)
        remediated_warnings = sum(r.validation_warnings for r in completed)
        total_llm_requests = sum(r.llm_requests for r in completed)
        total_llm_prompt_tokens = sum(r.llm_prompt_tokens for r in completed)
        total_llm_completion_tokens = sum(r.llm_completion_tokens for r in completed)
        total_llm_tokens = sum(r.llm_total_tokens for r in completed)
        total_llm_cost = sum(r.llm_cost_usd for r in completed)
        error_delta = baseline_errors - remediated_errors
        warning_delta = baseline_warnings - remediated_warnings
        f.write(f"- PDFs processed: {total}\n")
        f.write(f"- Successful runs: {len(completed)}\n")
        f.write(f"- Failed runs: {len(failed)}\n")
        f.write(f"- Compliant outputs: {len(compliant)} / {len(completed) if completed else 0}\n")
        f.write(
            f"- Fidelity-passed outputs: {len(fidelity_passed)} / {len(completed) if completed else 0}\n"
        )
        f.write(
            f"- Release-ready outputs: {len(release_ready)} / {len(completed) if completed else 0}\n"
        )
        f.write(f"- Manual remediation required: {len(manual_remediation)}\n")
        f.write(f"- Non-compliant outputs: {len(non_compliant)}\n")
        f.write(
            f"- Validation errors before/after: {baseline_errors} -> {remediated_errors} "
            f"(delta {error_delta:+d})\n"
        )
        f.write(
            f"- Validation warnings before/after: {baseline_warnings} -> {remediated_warnings} "
            f"(delta {warning_delta:+d})\n"
        )
        f.write(
            f"- Font lane attempted/applied: {len(font_attempted)} / {len(font_applied)} "
            f"(improved {len(font_improved)})\n"
        )
        f.write(
            f"- TOC LLM assist attempted/applied: {len(toc_assist_attempted)} / {len(toc_assist_applied)}\n"
        )
        f.write(
            f"- LLM requests / tokens / cost: {total_llm_requests} / {total_llm_tokens} "
            f"(prompt {total_llm_prompt_tokens}, completion {total_llm_completion_tokens}) / "
            f"${total_llm_cost:.6f}\n"
        )
        if completed:
            f.write(
                f"- Average LLM cost per successful PDF: ${total_llm_cost / len(completed):.6f}\n"
            )
        f.write("\n## Top Link Coverage Gaps\n\n")
        if link_gaps:
            for row in link_gaps[:10]:
                f.write(
                    f"- {Path(row.source_path).name}: "
                    f"{row.links_tagged}/{row.link_annots_in_source} ({row.link_coverage:.3f})\n"
                )
        else:
            f.write("- None\n")
        f.write("\n## TOC LLM Assist\n\n")
        if toc_assist_attempted:
            for row in toc_assist_attempted[:10]:
                f.write(
                    f"- {Path(row.source_path).name}: "
                    f"applied={row.toc_llm_assist_applied}, "
                    f"groups={row.toc_llm_groups_applied}/{row.toc_llm_groups_considered}, "
                    f"toc_elements={row.elements_toc_captions + row.elements_toc_items}\n"
                )
        else:
            f.write("- None\n")
        f.write("\n## Top Heading Coverage Gaps\n\n")
        if heading_gaps:
            for row in heading_gaps[:10]:
                f.write(
                    f"- {Path(row.source_path).name}: "
                    f"{row.headings_tagged}/{row.elements_headings} ({row.heading_coverage:.3f})\n"
                )
        else:
            f.write("- None\n")
        f.write("\n## Top Remaining Rules\n\n")
        if rule_backlog:
            for entry in rule_backlog[:10]:
                top_docs = ", ".join(
                    f"{doc['filename']} ({doc['errors']})" for doc in entry["documents"][:3]
                )
                f.write(
                    f"- {entry['rule_id']}: {entry['total_errors']} errors across "
                    f"{entry['documents_affected']} document(s)"
                )
                if top_docs:
                    f.write(f" [{top_docs}]")
                f.write("\n")
        else:
            f.write("- None\n")
        f.write("\n## Top Manual Review Tasks\n\n")
        if review_backlog:
            for entry in review_backlog[:10]:
                top_docs = ", ".join(
                    f"{doc['filename']} ({doc['occurrences']})" for doc in entry["documents"][:3]
                )
                f.write(
                    f"- {entry['task_type']} [{entry['source']}] "
                    f"{'blocking' if entry['blocking'] else 'advisory'}: "
                    f"{entry['documents_affected']} document(s), {entry['occurrences']} occurrence(s)"
                )
                if top_docs:
                    f.write(f" [{top_docs}]")
                f.write("\n")
        else:
            f.write("- None\n")
        f.write("\n## Failed Files\n\n")
        if failed:
            for row in failed:
                f.write(f"- {row.source_path}: {row.error}\n")
        else:
            f.write("- None\n")


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--exclude-wac",
        action="store_true",
        help="Skip backend/test_wac.pdf from discovery.",
    )
    parser.add_argument(
        "--root",
        action="append",
        default=[],
        help=(
            "Additional PDF discovery root. May be passed multiple times. "
            "Use with --no-default-roots for a focused corpus."
        ),
    )
    parser.add_argument(
        "--no-default-roots",
        action="store_true",
        help="Do not scan the default Desktop/Documents/Downloads roots.",
    )
    args = parser.parse_args()

    scan_roots: list[Path] = []
    if not args.no_default_roots:
        scan_roots.extend(DEFAULT_SCAN_ROOTS)
    scan_roots.extend(Path(root).expanduser().resolve() for root in args.root)

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_dir = OUTPUT_ROOT / f"corpus_{ts}"
    run_dir = out_dir / "tagged_outputs"
    run_dir.mkdir(parents=True, exist_ok=True)

    pdfs = discover_pdfs(
        exclude_wac=args.exclude_wac,
        scan_roots=scan_roots,
    )
    print(f"Discovered {len(pdfs)} PDFs")
    if not pdfs:
        return

    rows: list[DocMetrics] = []
    settings = get_settings()
    workflow_db = out_dir / "workflow_benchmark.sqlite3"
    workflow_engine, workflow_session_maker = await _init_workflow_db(workflow_db)
    workflow_job_manager = NullProgress()

    for idx, pdf in enumerate(pdfs, start=1):
        print(f"[{idx}/{len(pdfs)}] {pdf}")
        doc_dir = run_dir / f"{idx:03d}"
        doc_dir.mkdir(parents=True, exist_ok=True)
        row = await benchmark_one_workflow(
            pdf,
            doc_dir,
            settings,
            workflow_session_maker,
            workflow_job_manager,
        )
        rows.append(row)
        status = "OK" if row.error == "" else "FAIL"
        print(
            f"  -> {status} | final={row.final_status} | compliant={row.compliant} "
            f"| fidelity={row.fidelity_passed} | "
            f"h={row.headings_tagged}/{row.elements_headings} "
            f"l={row.links_tagged}/{row.link_annots_in_source} "
            f"time={row.total_secs:.2f}s"
        )

    write_outputs(out_dir, rows)
    await workflow_engine.dispose()
    print(f"\nWrote benchmark outputs to: {out_dir}")


if __name__ == "__main__":
    asyncio.run(main())
