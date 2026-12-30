"""One task from the Worker, start to finish.

A ``process`` task runs the whole pipeline on an uploaded PDF. A ``review``
task restores the job's saved state, applies one review action (undo,
revise, or edit), and re-runs tagging, using the shared review operations. A ``sync``
task restores the state, records the statuses a person changed with keep or
resolve, and re-renders the views and report. Every task ends by uploading
what the Worker serves and calling ``complete`` (or ``fail``); nothing stays
on the host.
"""

import asyncio
import json
import logging
import time
from collections.abc import Coroutine
from dataclasses import asdict, dataclass
from enum import Enum
from typing import Any

import httpx
from sqlalchemy import select

from app.config import Settings, task_settings
from app.models import AppliedChange, Job, JobStep, ReviewTask
from app.pipeline.orchestrator import run_pipeline, run_tagging_and_validation
from app.pipeline.step_work import describe_failure
from app.pipeline.steps import PIPELINE_STEPS
from app.pipeline.validator import validate_pdf
from app.runner.client import MODEL_LED, LeaseLost, Task, WorkerClient
from app.runner.state import (
    attempt_workspace,
    data_root,
    input_path,
    open_job_database,
    pack_state,
    unpack_state,
)
from app.runner.views import OUTPUT_READY_STATUSES, RenderedViews, render_steps, render_views
from app.services.job_state import clear_terminal_artifacts, reset_rerun_steps
from app.services.llm_client import job_model_access
from app.services.pdf_preflight import PdfUploadPreflightError, preflight_pdf_upload
from app.services.pdf_preview import cached_page_previews
from app.services.review_actions import apply_review_action
from app.services.review_errors import ReviewRefusal
from app.services.review_revisions import (
    RevisionPhase,
    advance_revision,
    fail_review,
    finish_review,
    prepare_review,
    snapshot,
    start_review,
)
from app.services.review_state import transition_review
from app.services.thread_work import owned_thread_work, to_thread

logger = logging.getLogger(__name__)

RUNNER_OWNER = "runner"
DEADLINE_ERROR = "Processing took longer than the time limit, so it was stopped."
INTERNAL_ERROR = "The PDF could not be processed because of an internal error."


class ProgressSink:
    """Queues pipeline step events for forwarding to the Worker."""

    def __init__(self) -> None:
        self.events: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    def emit_progress(self, job_id: str, **event: Any) -> None:
        self.events.put_nowait(
            json.loads(json.dumps({k: v for k, v in event.items() if v is not None}, default=str))
        )


@dataclass(frozen=True)
class Outcome:
    views: RenderedViews | None = None
    failed: str | None = None
    review_refused: str | None = None
    review_restored: bool = False
    # Why the task, or the change a person asked for, failed (describe_failure).
    failure: dict[str, str] | None = None
    # The steps of a change that failed. The views have the result it left alone.
    failed_steps: list[dict[str, Any]] | None = None

    def __post_init__(self) -> None:
        if sum(value is not None for value in (self.views, self.failed, self.review_refused)) != 1:
            raise ValueError("Task outcome requires exactly one of views, failed, review_refused")


class TaskPhase(Enum):
    CLAIMED = "claimed"
    WORKING = "working"
    PUBLISHING = "publishing"
    DONE = "done"
    FAILED = "failed"


_PHASE_TRANSITIONS = {
    TaskPhase.CLAIMED: {TaskPhase.WORKING, TaskPhase.FAILED},
    TaskPhase.WORKING: {TaskPhase.PUBLISHING, TaskPhase.FAILED},
    TaskPhase.PUBLISHING: {TaskPhase.DONE, TaskPhase.FAILED},
    TaskPhase.DONE: set(),
    TaskPhase.FAILED: set(),
}


class ClaimedTaskExecution:
    """Own work and publication under one lease supervisor and deadline."""

    def __init__(self, client: WorkerClient, task: Task, settings: Settings):
        self.client = client
        self.task = task
        self.settings = settings
        self.phase = TaskPhase.CLAIMED
        self.archive_root = data_root(settings)

    def transition(self, phase: TaskPhase) -> None:
        if phase not in _PHASE_TRANSITIONS[self.phase]:
            raise ValueError(f"Illegal runner transition: {self.phase.value} -> {phase.value}")
        self.phase = phase

    async def run(self) -> None:
        sink = ProgressSink()
        forward = asyncio.create_task(
            _forward_progress(self.client, self.task, sink, self.settings.runner_heartbeat_seconds)
        )
        try:
            self.transition(TaskPhase.WORKING)
            try:
                outcome = await self.while_held(
                    _perform(self.client, self.task, self.settings, sink), forward
                )
                self.transition(TaskPhase.PUBLISHING)
                await self.while_held(
                    _finish(self.client, self.task, self.settings, outcome, self.archive_root),
                    forward,
                )
                self.transition(TaskPhase.FAILED if outcome.failed is not None else TaskPhase.DONE)
                return
            except LeaseLost:
                raise
            except TimeoutError as exc:
                error, failure = DEADLINE_ERROR, describe_failure(exc)
            except Exception as exc:
                logger.exception("Task %s for job %s failed", self.task.kind, self.task.job_id)
                error, failure = INTERNAL_ERROR, describe_failure(exc)
            # Failure reporting is also publication: keep renewing until its acknowledgement.
            if self.phase is TaskPhase.WORKING:
                self.transition(TaskPhase.PUBLISHING)
            try:
                await self.while_held(self.client.fail(self.task, error, failure), forward, deadline=False)
            except httpx.HTTPError:
                logger.exception("Could not report the failure of job %s", self.task.job_id)
            self.transition(TaskPhase.FAILED)
        except LeaseLost as exc:
            self.transition(TaskPhase.FAILED)
            logger.warning("Job %s is no longer this runner's: %s", self.task.job_id, exc)
        except asyncio.CancelledError:
            self.transition(TaskPhase.FAILED)
            raise
        finally:
            forward.cancel()
            await asyncio.gather(forward, return_exceptions=True)

    async def while_held[T](
        self, operation: Coroutine[Any, Any, T], forward: asyncio.Task, *, deadline: bool = True
    ) -> T:
        remaining = max(self.task.deadline_ms / 1000 - time.time(), 0) if deadline else None
        if forward.done() or remaining == 0:
            operation.close()
            if forward.done():
                forward.result()
                raise LeaseLost("Lease renewal stopped")
            raise TimeoutError
        pending = asyncio.create_task(operation)
        try:
            done, _ = await asyncio.wait(
                {pending, forward}, timeout=remaining, return_when=asyncio.FIRST_COMPLETED
            )
            # A terminal acknowledgement wins over a heartbeat rejected after that commit.
            if pending in done and self.phase is TaskPhase.PUBLISHING:
                return pending.result()
            if forward in done:
                forward.result()
                raise LeaseLost("Lease renewal stopped")
            if pending in done:
                return pending.result()
            raise TimeoutError
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


async def run_task(client: WorkerClient, task: Task, settings: Settings) -> None:
    if task.pipeline == MODEL_LED:
        settings = settings.model_copy(update={"use_model_led_harness": True})
    # The OS lock lets startup distinguish crashed attempts from another live
    # runner using the same volume. Hold it until all owned work has joined.
    with attempt_workspace(settings, task.lease) as isolated, task_settings(isolated), cached_page_previews():
        execution = ClaimedTaskExecution(client, task, isolated)
        execution.archive_root = data_root(settings)
        async with owned_thread_work(join_timeout=settings.runner_thread_join_seconds):
            await execution.run()


async def _forward_progress(
    client: WorkerClient, task: Task, sink: ProgressSink, heartbeat_seconds: float
) -> None:
    """Send step events as they come, and an empty one to renew the lease."""
    while True:
        try:
            event = await asyncio.wait_for(sink.events.get(), timeout=heartbeat_seconds)
        except TimeoutError:
            event = {}
        try:
            await client.progress(task, event)
            if (alive_file := client.alive_file) is not None:
                alive_file.touch()
        except LeaseLost:
            raise
        except httpx.HTTPError as exc:
            logger.warning("Progress for job %s not delivered: %s", task.job_id, exc)


async def _perform(
    client: WorkerClient, task: Task, settings: Settings, sink: ProgressSink
) -> Outcome:
    with job_model_access(client.model_endpoint(task)):
        if task.kind == "process":
            return await _process(client, task, settings, sink)
        return await _revisit(client, task, settings, sink)


async def _process(
    client: WorkerClient, task: Task, settings: Settings, sink: ProgressSink
) -> Outcome:
    path = input_path(settings, task.job_id)
    await client.download(task, "input", path)
    try:
        await to_thread(preflight_pdf_upload, path, settings=settings)
    except PdfUploadPreflightError as exc:
        return Outcome(failed=exc.detail, failure=describe_failure(exc))

    engine, session_maker = await open_job_database(settings, task.job_id)
    try:
        async with session_maker() as db:
            db.add(
                Job(
                    id=task.job_id,
                    filename=path.name,
                    original_filename=task.original_filename,
                    owner_session_hash=RUNNER_OWNER,
                    input_path=str(path),
                    file_size_bytes=path.stat().st_size,
                )
            )
            for step_name in PIPELINE_STEPS:
                db.add(JobStep(job_id=task.job_id, step_name=step_name))
            await db.commit()
        await run_pipeline(task.job_id, session_maker, settings, sink)
        async with session_maker() as db:
            return Outcome(views=await render_views(db, task.job_id))
    finally:
        await engine.dispose()


async def _revisit(
    client: WorkerClient, task: Task, settings: Settings, sink: ProgressSink
) -> Outcome:
    archive = input_path(settings, task.job_id).with_suffix(".state.tar.gz")
    await client.download(task, "state", archive)
    restored: dict[str, Any] = {}
    unpack_state(settings, task.job_id, archive)
    archive.unlink()

    engine, session_maker = await open_job_database(settings, task.job_id)
    try:
        async with session_maker() as db:
            job = await db.get(Job, task.job_id)
            if task.kind == "review" and task.action and task.action.get("type") == "check_repair":
                directory = settings.processing_dir / task.job_id / "external-repair"
                path = directory / "repair.pdf"
                await client.download(task, "repair", path)
                try:
                    checked = await to_thread(preflight_pdf_upload, path, settings=settings)
                except PdfUploadPreflightError as exc:
                    return Outcome(review_refused=exc.detail)
                result = await validate_pdf(path, settings.verapdf_path, settings.verapdf_flavour,
                                            settings.subprocess_timeout_validation)
                if result.error:
                    return Outcome(review_refused="The validator could not check the repaired file. Try again.")
                report = {"validator": "veraPDF", "profile": settings.verapdf_flavour,
                          "compliant": result.compliant, "page_count": checked.page_count,
                          "violations": [asdict(item) for item in result.violations]}
                (directory / "repair-check.json").write_text(json.dumps(report))
                await apply_overrides(db, task.job_id, task.overrides)
                await db.commit()
            elif task.kind == "review":
                await apply_overrides(db, task.job_id, task.overrides)
                action = task.action or {}
                revision = None
                try:
                    revision = await prepare_review(db, job, action)
                    actions = ([{"type": "edit", **edit} for edit in action["edits"]]
                               if action.get("type") == "batch_edit" else [action])
                    for item in actions:
                        await apply_review_action(
                            job=job, db=db, action=str(item.get("type")),
                            change_id=int(item.get("change_id", 0)),
                            feedback=item.get("feedback"), text=item.get("text"),
                        )
                except ReviewRefusal as exc:
                    await db.rollback()
                    return Outcome(review_refused=str(exc.detail))
                await start_review(db, job, revision)
                revision_number = revision.revision
                job.error = None
                clear_terminal_artifacts(job)
                await reset_rerun_steps(db, task.job_id)
                await db.commit()
                try:
                    await run_tagging_and_validation(task.job_id, db, settings, sink)
                    await finish_review(db, job, revision)
                except Exception as exc:
                    await db.rollback()
                    restored = {
                        "review_restored": True,
                        "failure": describe_failure(exc),
                        "failed_steps": await render_steps(db, task.job_id),
                    }
                    await fail_review(db, task.job_id, revision_number, str(exc))
            else:
                revision = await prepare_review(db, job, {
                    "type": "sync", "overrides": task.overrides,
                    "overrides_version": task.overrides_version,
                }, replay=True)
                if revision.phase != RevisionPhase.PUBLISHED:
                    await apply_overrides(db, task.job_id, task.overrides)
                    revision.edits_json = await snapshot(db, task.job_id)
                    advance_revision(revision, RevisionPhase.RUNNING)
                    await db.commit()
                    await finish_review(db, job, revision)
        async with session_maker() as db:
            return Outcome(views=await render_views(db, task.job_id), **restored)
    finally:
        await engine.dispose()


async def apply_overrides(db, job_id: str, overrides: dict[str, dict[str, str]]) -> None:
    """Record the review statuses a person set in the Worker since the last task."""
    for model, key in ((AppliedChange, "changes"), (ReviewTask, "tasks")):
        for row_id, status in (overrides.get(key) or {}).items():
            row = await db.scalar(select(model).where(model.job_id == job_id, model.id == int(row_id)))
            if row is not None:
                await transition_review(db, row, status, replay=True)


async def _finish(
    client: WorkerClient, task: Task, settings: Settings, outcome: Outcome, archive_root=None
) -> None:
    if outcome.failed is not None:
        await client.fail(task, outcome.failed, outcome.failure)
        return
    if outcome.review_refused is not None:
        await client.complete(
            task,
            {"review_refused": outcome.review_refused, "overrides_version": task.overrides_version},
        )
        return

    views = outcome.views
    assert views is not None
    if views.job["status"] not in OUTPUT_READY_STATUSES | {"failed"}:
        raise ValueError(f"Completion requires a terminal job status: {views.job['status']}")
    for rendered in views.files:
        await client.upload(task, rendered.name, rendered.body, rendered.content_type)
    has_state = views.job["status"] in OUTPUT_READY_STATUSES
    if has_state:
        archive = input_path(settings, task.job_id).with_suffix(".state.tar.gz")
        await to_thread(pack_state, settings, task.job_id, archive, canonical_root=archive_root)
        has_state = archive.stat().st_size <= 500 * 1024 * 1024
        if has_state:
            await client.upload(task, "state.tar.gz", archive, "application/gzip")
    await client.complete(
        task,
        {
            "job": views.job,
            "figures": views.figures,
            "previews": views.previews,
            "files": [rendered.name for rendered in views.files],
            "has_state": has_state,
            **(
                {
                    "review_restored": True,
                    "failure": outcome.failure,
                    "failed_steps": outcome.failed_steps,
                }
                if outcome.review_restored
                else {}
            ),
            "overrides_version": task.overrides_version,
        },
    )
