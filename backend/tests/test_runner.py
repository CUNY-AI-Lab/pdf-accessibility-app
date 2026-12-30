import asyncio
import io
import json
import os
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path

import httpx
import pytest

from app.config import Settings, get_settings
from app.models import AltTextEntry, AppliedChange, Job, JobStep, ReviewTask
from app.runner import tasks as runner_tasks
from app.runner import views as runner_views
from app.runner.client import (
    JOB_TOKEN_HEADER,
    RUNNER_TOKEN_HEADER,
    LeaseLost,
    Task,
    TransferPhase,
    WorkerClient,
)
from app.runner.state import (
    database_path,
    input_path,
    open_job_database,
    pack_state,
    remove_job_files,
    unpack_state,
)
from app.runner.views import preview_pages_for_task
from app.services.llm_client import current_model_endpoint, job_model_access, make_llm_client
from tests.pdf_fixtures import tagged_text_pages

WORKER = "https://tools.test/pdf-accessibility/runner"
JOB_ID = "0b3c9a52-6f0e-4b8e-9d1c-1f6a3c2b7e10"
PDF = b"%PDF-1.7\n%test\n"


def _settings(tmp_path) -> Settings:
    data = tmp_path / "data"
    return Settings(
        upload_dir=data / "uploads",
        processing_dir=data / "processing",
        output_dir=data / "output",
        runner_worker_url=WORKER,
        runner_token="host-token",
        llm_api_key="",
        runner_heartbeat_seconds=0.05,
    )


def _task(kind="process", **overrides) -> Task:
    data = {
        "job_id": JOB_ID,
        "kind": kind,
        "lease": "lease-token",
        "attempt": 1,
        "deadline": int((time.time() + 600) * 1000),
        "original_filename": "syllabus.pdf",
        **overrides,
    }
    return Task.from_json(data)


class FakeWorker:
    """The Worker's runner API, recorded."""

    def __init__(
        self,
        *,
        state: bytes | None = None,
        progress_status: int = 200,
        refuse_once: asyncio.Event | None = None,
        lease: str = "lease-token",
    ):
        self.state = state
        self.lease = lease
        self.progress_status = progress_status
        # When given, progress answers 200 until the event is set.
        self.refuse_once = refuse_once
        self.uploads: dict[str, tuple[str, bytes]] = {}
        self.progress: list[dict] = []
        self.completed: dict | None = None
        self.failed: str | None = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert request.headers[RUNNER_TOKEN_HEADER] == "host-token"
        assert request.headers[JOB_TOKEN_HEADER] == self.lease
        path = request.url.path.removeprefix("/pdf-accessibility/runner")
        prefix = f"/tasks/{JOB_ID}"
        assert path.startswith(prefix)
        action = path.removeprefix(prefix)
        if action in {"/input", "/repair"}:
            return httpx.Response(200, content=PDF)
        if action == "/state":
            return httpx.Response(200, content=self.state)
        if action == "/progress":
            self.progress.append(json.loads(request.content))
            if self.refuse_once is not None and not self.refuse_once.is_set():
                return httpx.Response(200, json={"ok": True})
            return httpx.Response(self.progress_status, json={"ok": True})
        if action.startswith("/files/"):
            self.uploads[action.removeprefix("/files/")] = (
                request.headers["content-type"],
                request.content,
            )
            return httpx.Response(204)
        if action == "/complete":
            self.completed = json.loads(request.content)
            return httpx.Response(204)
        if action == "/fail":
            sent = json.loads(request.content)
            self.failed, self.failure = sent["error"], sent.get("failure")
            return httpx.Response(204)
        raise AssertionError(f"unexpected request {request.method} {path}")

    def client(self) -> WorkerClient:
        return WorkerClient(WORKER, "host-token", transport=httpx.MockTransport(self.handler))


async def _finish_as_reviewed(session_maker, settings, job_id: str) -> None:
    """What a finished pipeline leaves: output, a figure, a change, and a task."""
    figure = settings.processing_dir / job_id / "figures" / "figure_0.png"
    figure.parent.mkdir(parents=True, exist_ok=True)
    figure.write_bytes(b"figure-png")
    output = settings.output_dir / job_id / "accessible_syllabus.pdf"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(PDF)
    async with session_maker() as db:
        job = await db.get(Job, job_id)
        if job.status == "queued":
            job.status = "processing"
            await db.flush()
        job.status = "manual_remediation"
        job.page_count = 4
        job.output_path = str(output)
        job.validation_json = json.dumps({"compliant": False, "remediation": {}})
        db.add(
            AltTextEntry(
                job_id=job_id,
                figure_index=0,
                image_path=str(figure),
                generated_text="A bar chart",
                status="approved",
            )
        )
        await db.flush()
        db.add(
            AppliedChange(
                job_id=job_id,
                change_type="figure_semantics",
                title="Described figure 1",
                detail="Generated alt text.",
                review_status="pending_review",
                reviewable=True,
                metadata_json=json.dumps({"figure_index": 0, "page": 2}),
                undo_payload_json=json.dumps(
                    {"kind": "alt_text_entry", "figure_index": 0, "status": "pending_review"}
                ),
            )
        )
        db.add(
            ReviewTask(
                job_id=job_id,
                task_type="alt_text",
                title="Check figure descriptions",
                detail="Confirm the generated alt text.",
                blocking=False,
                metadata_json=json.dumps({"pages_to_check": [2, 9]}),
            )
        )
        await db.commit()


@pytest.fixture
def quiet_previews(monkeypatch):
    rendered: list[int] = []

    def render(path, page, **_kwargs):
        rendered.append(page)
        return b"preview-png"

    monkeypatch.setattr(runner_views, "render_page_png_bytes", render)
    monkeypatch.setattr(runner_tasks, "preflight_pdf_upload", lambda path, settings: None)
    return rendered


@pytest.mark.asyncio
async def test_process_task_runs_through_the_relay_and_uploads_views(
    tmp_path, monkeypatch, quiet_previews
):
    settings = _settings(tmp_path)
    worker = FakeWorker()
    client = worker.client()
    seen = {}

    async def fake_pipeline(job_id, session_maker, settings_arg, sink):
        seen["endpoint"] = current_model_endpoint(settings_arg)
        sink.emit_progress(job_id, step="classify", status="running")
        await asyncio.sleep(0.12)
        await _finish_as_reviewed(session_maker, settings_arg, job_id)

    monkeypatch.setattr(runner_tasks, "run_pipeline", fake_pipeline)
    await runner_tasks.run_task(client, _task(), settings)
    await client.close()

    assert seen["endpoint"].base_url == f"{WORKER}/tasks/{JOB_ID}/v1"
    assert seen["endpoint"].headers == {
        RUNNER_TOKEN_HEADER: "host-token",
        JOB_TOKEN_HEADER: "lease-token",
    }
    assert {"step": "classify", "status": "running"} in worker.progress
    assert {} in worker.progress
    assert worker.failed is None
    assert set(worker.uploads) == {
        "views/review-tasks.json",
        "views/applied-changes.json",
        "views/figure-changes.json",
        "views/report.json",
        "views/batch-parts.json",
        "report.html",
        "output.pdf",
        "figures/0",
        "previews/2",
        "state.tar.gz",
    }
    assert quiet_previews == [2]
    assert worker.uploads["output.pdf"] == ("application/pdf", PDF)
    assert worker.completed["job"]["status"] == "manual_remediation"
    assert worker.completed["figures"] == [0]
    assert worker.completed["previews"] == [2]
    assert worker.completed["has_state"] is True
    assert not input_path(settings, JOB_ID).exists()
    assert not database_path(settings, JOB_ID).exists()


async def test_the_worker_hears_which_conversation_a_request_belongs_to(tmp_path):
    client = FakeWorker().client()
    with job_model_access(client.model_endpoint(_task())):
        model = make_llm_client(_settings(tmp_path))
    arrived = []

    def doorway(request: httpx.Request) -> httpx.Response:
        arrived.append({k: v for k, v in request.headers.items() if not k.startswith("x-cail-")})
        return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})

    model.client = httpx.AsyncClient(
        transport=httpx.MockTransport(doorway), base_url=model.base_url, headers=model.client.headers
    )
    await model.chat_completion([], conversation="page 3")
    await model.close()
    await client.close()
    assert arrived[0]["x-pdf-conversation"] == "page 3"
    assert arrived[0][JOB_TOKEN_HEADER] == "lease-token"


@pytest.mark.parametrize("asked", [None, "standard", "model_led"])
async def test_a_task_is_worked_on_the_way_its_upload_asked(tmp_path, monkeypatch, quiet_previews, asked):
    worker = FakeWorker()
    client = worker.client()
    seen = []

    async def fake_pipeline(job_id, session_maker, settings_arg, sink):
        seen.append((settings_arg.use_model_led_harness, get_settings().use_model_led_harness))
        await _finish_as_reviewed(session_maker, settings_arg, job_id)

    monkeypatch.setattr(runner_tasks, "run_pipeline", fake_pipeline)
    # A Worker from before there was a choice sends none.
    task = _task(**({"pipeline": asked} if asked else {}))
    await runner_tasks.run_task(client, task, _settings(tmp_path))
    await client.close()
    assert worker.failed is None and seen == [(asked == "model_led",) * 2]


def test_a_task_that_asks_for_an_unknown_pipeline_is_refused():
    with pytest.raises(ValueError, match="pipeline"):
        _task(pipeline="other")


@pytest.mark.asyncio
async def test_preflight_refusal_fails_the_task_with_its_reason(tmp_path, monkeypatch):
    from app.services.pdf_preflight import PdfUploadPreflightError

    settings = _settings(tmp_path)
    worker = FakeWorker()
    client = worker.client()

    def refuse(path, settings):
        raise PdfUploadPreflightError("This PDF has more than 300 pages.")

    monkeypatch.setattr(runner_tasks, "preflight_pdf_upload", refuse)
    await runner_tasks.run_task(client, _task(), settings)
    await client.close()

    assert worker.failed == "This PDF has more than 300 pages."
    assert worker.failure["reason"] == "PdfUploadPreflightError"
    assert worker.completed is None


@pytest.mark.parametrize("status", ["complete", "manual_remediation"])
async def test_process_uploads_accessible_html_from_final_pdf(
    tmp_path, monkeypatch, quiet_previews, status
):
    settings = _settings(tmp_path)
    worker = FakeWorker()
    client = worker.client()
    final_pdf = b""

    async def fake_pipeline(job_id, session_maker, settings_arg, sink):
        nonlocal final_pdf
        await _finish_as_reviewed(session_maker, settings_arg, job_id)
        async with session_maker() as db:
            job = await db.get(Job, job_id)
            tagged_text_pages(
                settings_arg.output_dir / job_id / "accessible_syllabus.pdf",
                actual_text="Final reviewed text & fixes",
                running_head=True,
            )
            final_pdf = (settings_arg.output_dir / job_id / "accessible_syllabus.pdf").read_bytes()
            if job.status != "processing":
                job.status = "processing"
                await db.flush()
            job.status = status
            await db.commit()

    monkeypatch.setattr(runner_tasks, "run_pipeline", fake_pipeline)
    await runner_tasks.run_task(client, _task(), settings)
    await client.close()

    assert worker.failed is None
    assert worker.completed["job"]["status"] == status
    assert "document.html" in worker.completed["files"]
    content_type, document = worker.uploads["document.html"]
    assert content_type == "text/html; charset=utf-8"
    assert b"Final reviewed text &amp; fixes" in document
    assert b"running head" not in document
    assert document.startswith(b"<!doctype html>")
    assert worker.uploads["output.pdf"] == ("application/pdf", final_pdf)


@pytest.mark.parametrize("status", ["complete", "manual_remediation"])
async def test_html_export_failure_still_completes_pdf_with_safe_diagnostic(
    tmp_path,
    monkeypatch,
    quiet_previews,
    caplog,
    status,
):
    settings = _settings(tmp_path)
    worker = FakeWorker()
    client = worker.client()

    async def fake_pipeline(job_id, session_maker, settings_arg, sink):
        await _finish_as_reviewed(session_maker, settings_arg, job_id)
        async with session_maker() as db:
            job = await db.get(Job, job_id)
            if job.status != "processing":
                job.status = "processing"
                await db.flush()
            job.status = status
            await db.commit()

    def failed_export(path):
        assert path.name == "accessible_syllabus.pdf"
        raise RuntimeError("DOCUMENT_SECRET /private/sensitive.pdf")

    monkeypatch.setattr(runner_tasks, "run_pipeline", fake_pipeline)
    monkeypatch.setattr(runner_views, "export_html", failed_export)
    await runner_tasks.run_task(client, _task(), settings)
    await client.close()

    assert worker.failed is None
    assert worker.completed["job"]["status"] == status
    assert worker.uploads["output.pdf"] == ("application/pdf", PDF)
    assert "document.html" not in worker.uploads
    assert "document.html" not in worker.completed["files"]
    records = [record for record in caplog.records if record.name == runner_views.__name__]
    assert len(records) == 1
    assert json.loads(records[0].getMessage()) == {
        "event": "html_export_failed",
        "job_id": JOB_ID,
        "error_type": "RuntimeError",
    }
    assert records[0].exc_info is None
    assert "DOCUMENT_SECRET" not in caplog.text
    assert "/private/sensitive.pdf" not in caplog.text


async def _saved_state(settings, *, actual_text=None) -> bytes:
    engine, session_maker = await open_job_database(settings, JOB_ID)
    pdf = input_path(settings, JOB_ID)
    pdf.parent.mkdir(parents=True, exist_ok=True)
    pdf.write_bytes(PDF)
    async with session_maker() as db:
        db.add(
            Job(
                id=JOB_ID,
                filename=pdf.name,
                original_filename="syllabus.pdf",
                owner_session_hash="runner",
                input_path=str(pdf),
            )
        )
        await db.commit()
    await _finish_as_reviewed(session_maker, settings, JOB_ID)
    if actual_text is not None:
        tagged_text_pages(
            settings.output_dir / JOB_ID / "accessible_syllabus.pdf",
            actual_text=actual_text,
        )
    await engine.dispose()
    archive = pack_state(settings, JOB_ID, settings.upload_dir.parent / "saved.tar.gz")
    body = archive.read_bytes()
    archive.unlink()
    remove_job_files(settings, JOB_ID)
    return body


@pytest.mark.parametrize("kind", ["review", "sync"])
async def test_later_tasks_regenerate_accessible_html(tmp_path, monkeypatch, quiet_previews, kind):
    settings = _settings(tmp_path)
    worker = FakeWorker(
        state=await _saved_state(settings, actual_text="Previously reviewed content")
    )
    client = worker.client()

    async def fake_rerun(job_id, db, settings_arg, sink):
        tagged_text_pages(
            settings_arg.output_dir / job_id / "accessible_syllabus.pdf",
            actual_text="New reviewer fix & reading",
        )
        job = await db.get(Job, job_id)
        job.status = "manual_remediation"
        job.output_path = str(settings_arg.output_dir / job_id / "accessible_syllabus.pdf")
        await db.commit()

    monkeypatch.setattr(runner_tasks, "run_tagging_and_validation", fake_rerun)
    task = _task(kind, action={"type": "edit", "change_id": 1, "text": "Revised description"})
    await runner_tasks.run_task(client, task, settings)
    await client.close()

    assert worker.failed is None
    assert "document.html" in worker.completed["files"]
    document = worker.uploads["document.html"][1]
    if kind == "review":
        assert b"New reviewer fix &amp; reading" in document
        assert b"Previously reviewed content" not in document
    else:
        assert b"Previously reviewed content" in document
    with tarfile.open(
        fileobj=io.BytesIO(worker.uploads["state.tar.gz"][1]), mode="r:gz"
    ) as archive:
        assert not any(member.name.endswith(".html") for member in archive.getmembers())


@pytest.mark.asyncio
@pytest.mark.parametrize("batch", [False, True])
async def test_review_edit_restores_state_and_reruns_tagging(tmp_path, monkeypatch, quiet_previews, batch):
    settings = _settings(tmp_path)
    worker = FakeWorker(state=await _saved_state(settings))
    client = worker.client()
    reruns: list[str] = []

    async def fake_rerun(job_id, db, settings_arg, sink):
        reruns.append(job_id)
        job = await db.get(Job, job_id)
        assert job.status == "processing"
        job.status = "manual_remediation"
        job.output_path = str(settings_arg.output_dir / job_id / "accessible_syllabus.pdf")
        job.validation_json = json.dumps({"compliant": False, "remediation": {}})
        await db.commit()

    monkeypatch.setattr(runner_tasks, "run_tagging_and_validation", fake_rerun)
    task = _task(
        "review",
        action=({"type": "batch_edit", "edits": [{"change_id": 1, "text": "Enrollment by year, 2019 to 2024"}]}
                if batch else {"type": "edit", "change_id": 1, "text": "Enrollment by year, 2019 to 2024"}),
        overrides={"tasks": {"1": "resolved"}},
        overrides_version=3,
    )
    await runner_tasks.run_task(client, task, settings)
    await client.close()

    assert reruns == [JOB_ID]
    assert worker.failed is None
    changes = json.loads(worker.uploads["views/figure-changes.json"][1])
    assert changes[-1]["after"]["edited_text"] == "Enrollment by year, 2019 to 2024"
    tasks = json.loads(worker.uploads["views/review-tasks.json"][1])
    assert tasks[0]["status"] == "resolved"
    assert worker.completed["overrides_version"] == 3
    assert worker.completed["job"]["status"] == "manual_remediation"


@pytest.mark.asyncio
async def test_refused_review_action_keeps_the_previous_result(
    tmp_path, monkeypatch, quiet_previews
):
    settings = _settings(tmp_path)
    worker = FakeWorker(state=await _saved_state(settings))
    client = worker.client()

    async def fake_rerun(*_args):
        raise AssertionError("a refused action must not re-run tagging")

    monkeypatch.setattr(runner_tasks, "run_tagging_and_validation", fake_rerun)
    task = _task(
        "review", action={"type": "undo", "change_id": 1}, overrides={"changes": {"1": "kept"}}
    )
    await runner_tasks.run_task(client, task, settings)
    await client.close()

    assert worker.uploads == {}
    assert worker.completed == {
        "review_refused": (
            "This figure decision is no longer pending review. Refresh to see the latest job state."
        ),
        "overrides_version": 0,
    }


@pytest.mark.asyncio
async def test_externally_checked_pdf_is_served_with_its_own_verdict(tmp_path, monkeypatch, quiet_previews):
    from types import SimpleNamespace

    from app.pipeline.validator import ValidationResult

    settings = _settings(tmp_path)
    worker = FakeWorker(state=await _saved_state(settings))
    client = worker.client()
    monkeypatch.setattr(runner_tasks, "preflight_pdf_upload", lambda *_a, **_k: SimpleNamespace(page_count=1))

    async def validate(path, *_):
        assert path.read_bytes() == PDF
        return ValidationResult(compliant=True)

    monkeypatch.setattr(runner_tasks, "validate_pdf", validate)
    await runner_tasks.run_task(client, _task("review", action={"type": "check_repair", "upload_id": "repair"}), settings)
    await client.close()
    assert worker.uploads["repair.pdf"][1] == PDF
    assert json.loads(worker.uploads["repair-check.json"][1])["compliant"]
    assert not worker.completed["job"]["validation_compliant"]
    assert worker.completed["job"]["status"] == "manual_remediation"


@pytest.mark.asyncio
async def test_batch_with_missing_second_figure_publishes_no_partial_edit(tmp_path, quiet_previews):
    settings = _settings(tmp_path)
    worker = FakeWorker(state=await _saved_state(settings))
    client = worker.client()
    task = _task("review", action={"type": "batch_edit", "edits": [
        {"change_id": 1, "text": "First edit"}, {"change_id": 999, "text": "Missing figure"},
    ]})
    await runner_tasks.run_task(client, task, settings)
    await client.close()
    assert worker.completed["review_refused"]
    assert not worker.uploads


@pytest.mark.asyncio
async def test_lost_lease_stops_the_pipeline(tmp_path, monkeypatch, quiet_previews):
    settings = _settings(tmp_path)
    started = asyncio.Event()
    # The lease is lost only once the pipeline is running, as it would be.
    worker = FakeWorker(progress_status=409, refuse_once=started)
    client = worker.client()
    cancelled = asyncio.Event()

    async def slow_pipeline(job_id, session_maker, settings_arg, sink):
        started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(runner_tasks, "run_pipeline", slow_pipeline)
    await asyncio.wait_for(runner_tasks.run_task(client, _task(), settings), timeout=5)
    await client.close()

    assert cancelled.is_set()
    assert worker.completed is None
    assert worker.failed is None


@pytest.mark.asyncio
async def test_deadline_stops_the_pipeline_and_fails_the_job(tmp_path, monkeypatch, quiet_previews):
    settings = _settings(tmp_path)
    settings.runner_heartbeat_seconds = 30
    worker = FakeWorker()
    client = worker.client()

    async def slow_pipeline(*_args):
        await asyncio.sleep(30)

    monkeypatch.setattr(runner_tasks, "run_pipeline", slow_pipeline)
    task = _task(deadline=int((time.time() + 0.2) * 1000))
    await asyncio.wait_for(runner_tasks.run_task(client, task, settings), timeout=5)
    await client.close()

    assert worker.failed == runner_tasks.DEADLINE_ERROR
    assert worker.failure["reason"] == "TimeoutError"


def test_unpack_refuses_paths_outside_the_job(tmp_path):
    settings = _settings(tmp_path)
    archive = tmp_path / "evil.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        info = tarfile.TarInfo("processing/another-job/secret.txt")
        info.size = 2
        tar.addfile(info, io.BytesIO(b"hi"))
    settings.upload_dir.parent.mkdir(parents=True)

    with pytest.raises(ValueError, match="unexpected path"):
        unpack_state(settings, JOB_ID, archive)


def test_preview_pages_match_the_review_screen():
    metadata = {
        "pages_to_check": [5, "2", 0, "x"],
        "targets": [{"page": 7}, {"page": True}, "bad"],
        "broken_links": [{"page": 1}],
    }
    assert preview_pages_for_task(metadata) == [1, 2, 5]


def _publication_outcome():
    return runner_tasks.Outcome(
        views=runner_views.RenderedViews(
            job={"status": "failed"},
            files=[runner_views.RenderedFile("report.html", b"report", "text/html")],
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked_path", ["/files/report.html", "/complete"])
async def test_lease_is_renewed_until_publication_is_acknowledged(
    tmp_path, monkeypatch, blocked_path
):
    worker = FakeWorker()
    publishing = asyncio.Event()
    renewed = asyncio.Event()

    async def handler(request):
        if request.url.path.endswith(blocked_path):
            publishing.set()
            await asyncio.wait_for(renewed.wait(), 1)
        if request.url.path.endswith("/progress") and publishing.is_set():
            renewed.set()
        return worker.handler(request)

    async def perform(*_args):
        return _publication_outcome()

    monkeypatch.setattr(runner_tasks, "_perform", perform)
    client = WorkerClient(WORKER, "host-token", transport=httpx.MockTransport(handler))
    execution = runner_tasks.ClaimedTaskExecution(client, _task(), _settings(tmp_path))
    await asyncio.wait_for(execution.run(), 2)
    await client.close()
    assert renewed.is_set()
    assert worker.completed == {
        "job": {"status": "failed"},
        "figures": [],
        "previews": [],
        "files": ["report.html"],
        "has_state": False,
        "overrides_version": 0,
    }
    assert execution.phase is runner_tasks.TaskPhase.DONE


@pytest.mark.asyncio
@pytest.mark.parametrize("loss_source", ["heartbeat", "upload"])
async def test_lease_loss_during_publication_stops_without_completion(
    tmp_path, monkeypatch, loss_source
):
    worker = FakeWorker()
    uploading = asyncio.Event()
    cancelled = asyncio.Event()

    async def handler(request):
        if "/files/" in request.url.path:
            uploading.set()
            if loss_source == "upload":
                return httpx.Response(409)
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        if request.url.path.endswith("/progress") and uploading.is_set():
            return httpx.Response(409)
        return worker.handler(request)

    async def perform(*_args):
        return _publication_outcome()

    monkeypatch.setattr(runner_tasks, "_perform", perform)
    client = WorkerClient(WORKER, "host-token", transport=httpx.MockTransport(handler))
    execution = runner_tasks.ClaimedTaskExecution(client, _task(), _settings(tmp_path))
    await asyncio.wait_for(execution.run(), 2)
    await client.close()
    assert execution.phase is runner_tasks.TaskPhase.FAILED
    assert worker.completed is None
    assert worker.failed is None
    assert worker.uploads == {}
    if loss_source == "heartbeat":
        assert cancelled.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_source", ["work", "publication", "outcome"])
async def test_failure_reporting_keeps_renewing_until_acknowledged(
    tmp_path, monkeypatch, failure_source
):
    worker = FakeWorker()
    reporting = asyncio.Event()
    renewed = asyncio.Event()

    async def handler(request):
        if "/files/" in request.url.path and failure_source == "publication":
            raise RuntimeError("upload failed")
        if request.url.path.endswith("/fail"):
            reporting.set()
            await asyncio.wait_for(renewed.wait(), 1)
        if request.url.path.endswith("/progress") and reporting.is_set():
            renewed.set()
        return worker.handler(request)

    async def perform(*_args):
        if failure_source == "work":
            raise RuntimeError("work failed")
        if failure_source == "outcome":
            return runner_tasks.Outcome(failed="Preflight refused", failure={"reason": "Refused", "where": ""})
        return _publication_outcome()

    monkeypatch.setattr(runner_tasks, "_perform", perform)
    client = WorkerClient(WORKER, "host-token", transport=httpx.MockTransport(handler))
    execution = runner_tasks.ClaimedTaskExecution(client, _task(), _settings(tmp_path))
    await asyncio.wait_for(execution.run(), 2)
    await client.close()
    assert renewed.is_set()
    assert worker.failed == (
        "Preflight refused" if failure_source == "outcome" else runner_tasks.INTERNAL_ERROR
    )
    assert worker.failure["reason"] == ("Refused" if failure_source == "outcome" else "RuntimeError")
    assert worker.completed is None
    assert execution.phase is runner_tasks.TaskPhase.FAILED


@pytest.mark.asyncio
async def test_deadline_applies_during_publication(tmp_path, monkeypatch):
    worker = FakeWorker()
    cancelled = asyncio.Event()

    async def handler(request):
        if "/files/" in request.url.path:
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        return worker.handler(request)

    async def perform(*_args):
        return _publication_outcome()

    monkeypatch.setattr(runner_tasks, "_perform", perform)
    client = WorkerClient(WORKER, "host-token", transport=httpx.MockTransport(handler))
    task = _task(deadline=int((time.time() + 0.15) * 1000))
    await asyncio.wait_for(runner_tasks.run_task(client, task, _settings(tmp_path)), 2)
    await client.close()
    assert cancelled.is_set()
    assert worker.failed == runner_tasks.DEADLINE_ERROR
    assert worker.completed is None


@pytest.mark.asyncio
async def test_unknown_completion_status_is_failed_before_upload(tmp_path, monkeypatch):
    worker = FakeWorker()
    client = worker.client()

    async def perform(*_args):
        outcome = _publication_outcome()
        outcome.views.job["status"] = "processing"
        return outcome

    monkeypatch.setattr(runner_tasks, "_perform", perform)
    await runner_tasks.run_task(client, _task(), _settings(tmp_path))
    await client.close()
    assert worker.failed == runner_tasks.INTERNAL_ERROR
    assert worker.uploads == {}
    assert worker.completed is None


def test_runner_rejects_illegal_lifecycle_transition(tmp_path):
    execution = runner_tasks.ClaimedTaskExecution(None, _task(), _settings(tmp_path))
    with pytest.raises(ValueError, match="claimed -> done"):
        execution.transition(runner_tasks.TaskPhase.DONE)


@pytest.mark.asyncio
async def test_lease_loss_while_packing_prevents_state_upload(tmp_path, monkeypatch):
    worker = FakeWorker()
    packing = asyncio.Event()
    release = threading.Event()
    pack_done = threading.Event()
    loop = asyncio.get_running_loop()

    def pack(*_args, **_kwargs):
        loop.call_soon_threadsafe(packing.set)
        try:
            assert release.wait(2)
        finally:
            pack_done.set()

    async def handler(request):
        if request.url.path.endswith("/progress") and packing.is_set():
            release.set()
            return httpx.Response(409)
        return worker.handler(request)

    async def perform(*_args):
        outcome = _publication_outcome()
        outcome.views.job["status"] = "complete"
        return outcome

    monkeypatch.setattr(runner_tasks, "_perform", perform)
    monkeypatch.setattr(runner_tasks, "pack_state", pack)
    client = WorkerClient(WORKER, "host-token", transport=httpx.MockTransport(handler))
    try:
        await asyncio.wait_for(runner_tasks.run_task(client, _task(), _settings(tmp_path)), 1)
    finally:
        release.set()
        assert await asyncio.to_thread(pack_done.wait, 2)
        await client.close()
    assert set(worker.uploads) == {"report.html"}
    assert worker.completed is None
    assert worker.failed is None


@pytest.mark.asyncio
async def test_lease_loss_during_failure_reporting_does_not_report_again(tmp_path, monkeypatch):
    worker = FakeWorker()
    failures = 0

    async def handler(request):
        nonlocal failures
        if request.url.path.endswith("/fail"):
            failures += 1
            return httpx.Response(409)
        return worker.handler(request)

    async def perform(*_args):
        raise RuntimeError("work failed")

    monkeypatch.setattr(runner_tasks, "_perform", perform)
    client = WorkerClient(WORKER, "host-token", transport=httpx.MockTransport(handler))
    await runner_tasks.run_task(client, _task(), _settings(tmp_path))
    await client.close()
    assert failures == 1
    assert worker.completed is None
    assert worker.uploads == {}


class FakeClock:
    """The runner client's wall clock, moved only by its own sleeps and by the test."""

    def __init__(self) -> None:
        self.now = time.time()
        self.sleeps: list[float] = []

    def time(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def clock(monkeypatch) -> FakeClock:
    from app.runner import client as runner_client

    fake = FakeClock()
    monkeypatch.setattr(runner_client, "time", fake)
    monkeypatch.setattr(runner_client.asyncio, "sleep", fake.sleep)
    return fake


@pytest.mark.parametrize("current", list(TransferPhase))
def test_transfer_guard_all_transitions(current):
    from app.runner.client import transfer_transition

    expected = {
        "sending": {"backoff", "acknowledged", "failed", "lease_lost"},
        "backoff": {"sending", "failed"},
        "acknowledged": set(),
        "failed": set(),
        "lease_lost": set(),
    }
    for target in TransferPhase:
        if target.value in expected[current.value]:
            assert transfer_transition(current, target) is target
        else:
            with pytest.raises(ValueError):
                transfer_transition(current, target)


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 410, 411, 413, 422])
async def test_upload_does_not_retry_permanent_errors(tmp_path, clock, status):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(status)

    client = WorkerClient(WORKER, "host-token", transport=httpx.MockTransport(handler))
    with pytest.raises(LeaseLost if status in {404, 409, 410} else httpx.HTTPStatusError):
        await client.upload(_task(), "output.pdf", b"pdf", "application/pdf")
    await client.close()
    assert len(requests) == 1
    assert clock.sleeps == []


@pytest.mark.parametrize("failure", [408, 425, 429, 500, 502, 503, 504, "transport"])
async def test_upload_retries_transient_errors_with_identical_bytes(tmp_path, monkeypatch, failure):
    from app.runner import client as runner_client

    requests = []
    sleeps = []
    source = tmp_path / "output.pdf"
    source.write_bytes(b"original")

    async def sleep(seconds):
        sleeps.append(seconds)

    def handler(request):
        requests.append(request.content)
        source.write_bytes(b"changed while retrying")
        if len(requests) == 3:
            return httpx.Response(204)
        if failure == "transport":
            raise httpx.ReadError("uncertain accepted PUT")
        return httpx.Response(failure)

    monkeypatch.setattr(runner_client.asyncio, "sleep", sleep)
    client = WorkerClient(WORKER, "host-token", transport=httpx.MockTransport(handler))
    await client.upload(_task(), "output.pdf", source, "application/pdf")
    await client.close()
    assert requests == [b"original"] * 3
    assert sleeps == [2, 4]


class BrokenBody(httpx.AsyncByteStream):
    """A response body whose connection drops after the runner wrote part of it."""

    async def __aiter__(self):
        yield bytes(1024 * 1024)  # one whole chunk, so the runner writes it to the file
        raise httpx.ReadError("Network connection lost")


class StalledBody(httpx.AsyncByteStream):
    def __init__(self, cancelled: asyncio.Event):
        self.cancelled = cancelled

    async def __aiter__(self):
        yield PDF[:5]
        try:
            await asyncio.Event().wait()
        finally:
            self.cancelled.set()


def _transient(failure, request: httpx.Request) -> httpx.Response:
    """One failed try during a storage blip."""
    if failure == "transport":
        raise httpx.ConnectError("Network connection lost", request=request)
    if failure == "midstream":
        return httpx.Response(200, stream=BrokenBody())
    return httpx.Response(failure)


COMPLETION = {"job": {"status": "complete"}, "files": ["report.html"], "has_state": False}


async def _transfer(client: WorkerClient, direction: str, task: Task, tmp_path: Path) -> None:
    if direction == "download":
        await client.download(task, "input", tmp_path / "input.pdf")
    elif direction == "upload":
        await client.upload(task, "state.tar.gz", b"state", "application/gzip")
    else:
        await client.complete(task, COMPLETION)


@pytest.mark.parametrize("failure", [408, 425, 429, 500, 502, 503, 504, "transport", "midstream"])
async def test_download_retries_transient_failures_from_the_first_byte(tmp_path, clock, failure):
    requests = []

    def handler(request):
        requests.append(request.url.path)
        if len(requests) < 3:
            return _transient(failure, request)
        return httpx.Response(200, content=PDF)

    dest = tmp_path / "uploads" / "input.pdf"
    client = WorkerClient(WORKER, "host-token", transport=httpx.MockTransport(handler))
    await client.download(_task(), "input", dest)
    await client.close()
    assert dest.read_bytes() == PDF
    assert requests == [f"/pdf-accessibility/runner/tasks/{JOB_ID}/input"] * 3
    assert clock.sleeps == [2, 4]


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 410, 422])
async def test_download_does_not_retry_a_lost_lease_or_refusal(tmp_path, clock, status):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(status, json={"detail": "refused"})

    dest = tmp_path / "state.tar.gz"
    client = WorkerClient(WORKER, "host-token", transport=httpx.MockTransport(handler))
    with pytest.raises(LeaseLost if status in {404, 409, 410} else httpx.HTTPStatusError):
        await client.download(_task(), "state", dest)
    await client.close()
    assert len(requests) == 1
    assert clock.sleeps == []
    assert not dest.exists()


async def test_upload_survives_a_half_minute_storage_outage(clock):
    """R2's internal error, then dropped connections, until the outage ends."""
    outage_ends = clock.now + 30
    tries = 0
    received = []

    def handler(request):
        nonlocal tries
        tries += 1
        clock.now += 1
        if clock.now < outage_ends:
            if tries == 1:
                return httpx.Response(500)
            raise httpx.ConnectError("Network connection lost", request=request)
        received.append(request.content)
        return httpx.Response(204)

    client = WorkerClient(WORKER, "host-token", transport=httpx.MockTransport(handler))
    await client.upload(_task(), "state.tar.gz", b"state", "application/gzip")
    await client.close()
    assert received == [b"state"]
    assert tries == 5
    assert clock.sleeps == [2, 4, 8, 16]


@pytest.mark.parametrize(
    "direction,failure",
    [
        ("download", 503),
        ("download", "transport"),
        ("download", "midstream"),
        ("upload", 503),
        ("upload", "transport"),
        ("complete", 503),
        ("complete", "transport"),
    ],
)
async def test_transfer_gives_up_after_five_tries(tmp_path, clock, direction, failure):
    requests = []

    def handler(request):
        requests.append(request)
        return _transient(failure, request)

    client = WorkerClient(WORKER, "host-token", transport=httpx.MockTransport(handler))
    with pytest.raises(httpx.HTTPStatusError if failure == 503 else httpx.TransportError):
        await _transfer(client, direction, _task(), tmp_path)
    await client.close()
    assert len(requests) == 5
    assert clock.sleeps == [2, 4, 8, 16]


@pytest.mark.parametrize("direction", ["download", "upload", "complete"])
async def test_transfer_retries_never_sleep_past_the_deadline(tmp_path, clock, direction):
    requests = []

    def handler(request):
        requests.append(request)
        clock.now += 1
        return httpx.Response(503)

    task = _task(deadline=int((clock.now + 10) * 1000))
    client = WorkerClient(WORKER, "host-token", transport=httpx.MockTransport(handler))
    with pytest.raises(TimeoutError):
        await _transfer(client, direction, task, tmp_path)
    await client.close()
    # Tries end at 1, 4 and 9 s; the next 8 s backoff would pass the 10 s deadline.
    assert len(requests) == 3
    assert clock.sleeps == [2, 4]
    assert clock.now <= task.deadline_ms / 1000


@pytest.mark.parametrize("direction", ["download", "upload", "complete"])
async def test_transfer_past_its_deadline_sends_nothing(tmp_path, clock, direction):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, content=PDF)

    client = WorkerClient(WORKER, "host-token", transport=httpx.MockTransport(handler))
    with pytest.raises(TimeoutError):
        await _transfer(client, direction, _task(deadline=int((clock.now - 1) * 1000)), tmp_path)
    await client.close()
    assert requests == []
    assert clock.sleeps == []


@pytest.mark.parametrize("stall", ["upload", "download-response", "download-body", "complete"])
async def test_transfer_deadline_cancels_a_stalled_try(tmp_path, clock, stall):
    cancelled = asyncio.Event()

    async def handler(_request):
        if stall == "download-body":
            return httpx.Response(200, stream=StalledBody(cancelled))
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    client = WorkerClient(WORKER, "host-token", transport=httpx.MockTransport(handler))
    task = _task(deadline=int((clock.now + 0.05) * 1000))
    direction = stall.removesuffix("-response").removesuffix("-body")
    transfer = asyncio.create_task(_transfer(client, direction, task, tmp_path))
    try:
        # Hang guard only: the deadline, 50 ms away, must end the try by itself.
        await asyncio.wait({transfer}, timeout=2)
        assert transfer.done()
        with pytest.raises(TimeoutError):
            transfer.result()
    finally:
        transfer.cancel()
        await asyncio.gather(transfer, return_exceptions=True)
        await client.close()
    assert cancelled.is_set()
    assert clock.sleeps == []


@pytest.mark.parametrize("first", ["bad_gateway", "response_lost"])
async def test_complete_retries_the_same_completion_until_acknowledged(clock, first):
    received = []

    def handler(request):
        received.append(json.loads(request.content))
        if len(received) > 1:
            return httpx.Response(204)
        if first == "bad_gateway":
            return httpx.Response(502)
        raise httpx.ReadError("Network connection lost", request=request)

    client = WorkerClient(WORKER, "host-token", transport=httpx.MockTransport(handler))
    await client.complete(_task(), COMPLETION)
    await client.close()
    assert received == [COMPLETION, COMPLETION]
    assert clock.sleeps == [2]


@pytest.mark.parametrize("status", [404, 409, 410, 422])
async def test_complete_stops_at_once_on_a_lost_lease_or_refusal(clock, status):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(status, json={"detail": "refused"})

    client = WorkerClient(WORKER, "host-token", transport=httpx.MockTransport(handler))
    with pytest.raises(LeaseLost if status in {404, 409, 410} else httpx.HTTPStatusError):
        await client.complete(_task(), COMPLETION)
    await client.close()
    assert len(requests) == 1
    assert clock.sleeps == []


async def test_storage_blip_on_the_input_still_processes_the_job(
    tmp_path, monkeypatch, quiet_previews, clock
):
    worker = FakeWorker()
    input_requests = 0

    def handler(request):
        nonlocal input_requests
        if request.url.path.endswith("/input"):
            input_requests += 1
            if input_requests == 1:
                return httpx.Response(500)
        return worker.handler(request)

    async def fake_pipeline(job_id, session_maker, settings_arg, _sink):
        await _finish_as_reviewed(session_maker, settings_arg, job_id)

    monkeypatch.setattr(runner_tasks, "run_pipeline", fake_pipeline)
    client = WorkerClient(WORKER, "host-token", transport=httpx.MockTransport(handler))
    await runner_tasks.run_task(client, _task(), _settings(tmp_path))
    await client.close()
    assert input_requests == 2
    assert worker.failed is None
    assert worker.completed["job"]["status"] == "manual_remediation"


async def test_storage_blip_on_saved_state_still_completes_the_job(tmp_path, monkeypatch, clock):
    worker = FakeWorker()
    state_puts = 0

    def handler(request):
        nonlocal state_puts
        if request.url.path.endswith("/files/state.tar.gz"):
            state_puts += 1
            if state_puts == 1:
                return httpx.Response(500)
            if state_puts <= 4:
                raise httpx.ConnectError("Network connection lost", request=request)
        return worker.handler(request)

    def pack(_settings, _job_id, archive, **_kwargs):
        archive.parent.mkdir(parents=True, exist_ok=True)
        archive.write_bytes(b"saved-state")

    async def perform(*_args):
        outcome = _publication_outcome()
        outcome.views.job["status"] = "complete"
        return outcome

    monkeypatch.setattr(runner_tasks, "_perform", perform)
    monkeypatch.setattr(runner_tasks, "pack_state", pack)
    client = WorkerClient(WORKER, "host-token", transport=httpx.MockTransport(handler))
    await runner_tasks.run_task(client, _task(), _settings(tmp_path))
    await client.close()
    assert state_puts == 5
    assert worker.failed is None
    assert worker.uploads["state.tar.gz"] == ("application/gzip", b"saved-state")
    assert worker.completed["has_state"] is True


async def test_storage_blip_on_completion_still_completes_the_job(tmp_path, monkeypatch, clock):
    worker = FakeWorker()
    completions = 0

    def handler(request):
        nonlocal completions
        if request.url.path.endswith("/complete"):
            completions += 1
            if completions == 1:
                return httpx.Response(502)
        return worker.handler(request)

    async def perform(*_args):
        return _publication_outcome()

    monkeypatch.setattr(runner_tasks, "_perform", perform)
    client = WorkerClient(WORKER, "host-token", transport=httpx.MockTransport(handler))
    await runner_tasks.run_task(client, _task(), _settings(tmp_path))
    await client.close()
    assert completions == 2
    assert worker.failed is None
    assert worker.completed["files"] == ["report.html"]


def test_outcome_rejects_empty_or_contradictory_results():
    with pytest.raises(ValueError):
        runner_tasks.Outcome()
    with pytest.raises(ValueError):
        runner_tasks.Outcome(failed="failed", review_refused="refused")


@pytest.mark.parametrize("current", ["accepting", "stopping", "stopped"])
def test_claim_loop_guard_all_transitions(current):
    from app.runner.__main__ import RunnerControl, RunnerMode

    for target in RunnerMode:
        control = RunnerControl()
        control.mode = RunnerMode(current)
        if (current, target.value) in {("accepting", "stopping"), ("stopping", "stopped")}:
            control.transition(target)
            assert control.mode is target
        else:
            with pytest.raises(ValueError):
                control.transition(target)


@pytest.mark.parametrize("slot_available", [True, False])
async def test_stop_while_waiting_for_slot_never_acquires_work(slot_available):
    from app.runner.__main__ import acquire_slot

    slots = asyncio.Semaphore(1 if slot_available else 0)
    stop = asyncio.Event()
    pending = asyncio.create_task(acquire_slot(slots, stop))
    stop.set()
    assert not await asyncio.wait_for(pending, 1)
    assert slots.locked() is not slot_available


async def test_claim_loop_recovers_malformed_claim_and_does_not_dispatch_after_stop(
    tmp_path, monkeypatch
):
    from app.runner import __main__ as runner_main

    signals = []
    dispatched = []
    settings = _settings(tmp_path)

    class Client:
        base_url = WORKER
        last_contact: float | None = None
        calls = 0
        closed = False

        async def claim(self, _runner):
            self.calls += 1
            if self.calls == 1:
                raise ValueError("malformed claim")
            signals[0]()
            return _task()

        async def release(self, task):
            assert task.job_id == _task().job_id
            self.released = True

        async def close(self):
            self.closed = True

    async def sleep(*_args):
        pass

    async def dispatch(*args):
        dispatched.append(args)

    client = Client()
    monkeypatch.setattr(runner_main, "get_settings", lambda: settings)
    monkeypatch.setattr(runner_main, "ensure_dirs", lambda: None)
    monkeypatch.setattr(runner_main, "WorkerClient", lambda *_args: client)
    monkeypatch.setattr(runner_main, "_sleep_unless", sleep)
    monkeypatch.setattr(runner_main, "run_task", dispatch)
    monkeypatch.setattr(
        asyncio.get_running_loop(),
        "add_signal_handler",
        lambda _signal, callback: signals.append(callback),
    )
    await asyncio.wait_for(runner_main.main(), 1)
    assert client.calls == 2
    assert client.released
    assert client.closed
    assert dispatched == []


@pytest.mark.parametrize(
    "field,value",
    [("lease", None), ("job_id", ""), ("attempt", 0), ("deadline", "123"), ("kind", "unknown")],
)
def test_claim_protocol_rejects_malformed_fields(field, value):
    data = {
        "job_id": JOB_ID,
        "kind": "process",
        "lease": "lease",
        "attempt": 1,
        "deadline": 1000,
        "original_filename": "x.pdf",
    }
    with pytest.raises(ValueError):
        Task.from_json({**data, field: value})


async def test_attempt_paths_and_archives_work_in_both_runner_layouts(tmp_path):
    import sqlite3

    from app.config import get_settings, task_settings
    from app.runner.state import attempt_settings, data_root

    base = _settings(tmp_path)
    legacy = await _saved_state(base)
    first = attempt_settings(base, "old-lease")
    second = attempt_settings(base, "new-lease")
    archive = tmp_path / "legacy.tar.gz"
    archive.write_bytes(legacy)
    unpack_state(first, JOB_ID, archive)
    unpack_state(second, JOB_ID, archive)
    with task_settings(first):
        assert get_settings().processing_dir == first.processing_dir
        assert (
            await asyncio.to_thread(lambda: get_settings().processing_dir) == first.processing_dir
        )
    assert database_path(first, JOB_ID) != database_path(second, JOB_ID)
    with sqlite3.connect(database_path(second, JOB_ID)) as db:
        row = db.execute("SELECT input_path, output_path FROM jobs").fetchone()
        assert all(str(data_root(second)) in path for path in row)
        assert all(Path(path).exists() for path in row)
    modern = pack_state(second, JOB_ID, tmp_path / "modern.tar.gz", canonical_root=data_root(base))
    # The deployed unpacker only checks member names and extracts; it does no rebasing.
    with tarfile.open(modern) as tar:
        tar.extractall(data_root(base), filter="data")
    with sqlite3.connect(database_path(base, JOB_ID)) as db:
        row = db.execute("SELECT input_path, output_path FROM jobs").fetchone()
        assert all(str(data_root(base)) in path for path in row)
        assert all(Path(path).exists() for path in row)
    remove_job_files(first, JOB_ID)
    assert input_path(second, JOB_ID).exists()


@pytest.mark.parametrize("cancel_again", [False, True])
async def test_cancelled_attempt_joins_thread_before_removing_its_files(
    tmp_path, monkeypatch, cancel_again
):
    from app.runner.state import attempt_settings
    from app.services.thread_work import to_thread

    settings = _settings(tmp_path)
    task = _task()
    scoped = attempt_settings(settings, task.lease)
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def work():
        path = input_path(scoped, JOB_ID)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"owned")
        started.set()
        assert release.wait(3)
        assert path.read_bytes() == b"owned"
        path.write_bytes(b"finished")
        finished.set()

    async def perform(*_args):
        await to_thread(work)
        raise AssertionError("cancelled work must not publish")

    monkeypatch.setattr(runner_tasks, "_perform", perform)
    client = FakeWorker().client()
    running = asyncio.create_task(runner_tasks.run_task(client, task, settings))
    try:
        assert await asyncio.to_thread(started.wait, 2)
        running.cancel()
        await asyncio.sleep(0.02)
        assert not running.done()
        assert input_path(scoped, JOB_ID).exists()
        if cancel_again:
            running.cancel()
            await asyncio.sleep(0.02)
            assert not running.done()
            assert input_path(scoped, JOB_ID).exists()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await running
        assert finished.is_set()
        assert not input_path(scoped, JOB_ID).exists()
    finally:
        release.set()
        await client.close()


@pytest.mark.parametrize("current", list(runner_tasks.TaskPhase))
def test_execution_phase_all_transitions(tmp_path, current):
    allowed = {
        "claimed": {"working", "failed"},
        "working": {"publishing", "failed"},
        "publishing": {"done", "failed"},
        "done": set(),
        "failed": set(),
    }
    for target in runner_tasks.TaskPhase:
        execution = runner_tasks.ClaimedTaskExecution(None, _task(), _settings(tmp_path))
        execution.phase = current
        if target.value in allowed[current.value]:
            execution.transition(target)
            assert execution.phase is target
        else:
            with pytest.raises(ValueError):
                execution.transition(target)


@pytest.mark.parametrize("body", [[], {"task": None}, {"task": []}, {"task": "bad"}, {}])
async def test_claim_rejects_malformed_envelopes_without_attribute_errors(body):
    client = WorkerClient(
        WORKER,
        "host-token",
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, json=body)),
    )
    try:
        with pytest.raises(ValueError):
            await client.claim("runner")
    finally:
        await client.close()


def test_startup_removes_crashed_attempts_but_preserves_a_live_file_owner(tmp_path):
    from app.runner.state import (
        attempt_settings,
        attempt_workspace,
        cleanup_abandoned_attempts,
        data_root,
    )

    settings = _settings(tmp_path)
    crashed = data_root(attempt_settings(settings, "crashed"))
    crashed.mkdir(parents=True)
    (crashed / "orphan.pdf").write_bytes(PDF)
    with attempt_workspace(settings, "live") as live:
        path = input_path(live, JOB_ID)
        path.parent.mkdir(parents=True)
        path.write_bytes(PDF)
        cleanup_abandoned_attempts(settings)
        assert not crashed.exists()
        assert path.exists()
        with pytest.raises(RuntimeError):
            with attempt_workspace(settings, "live"):
                raise AssertionError("duplicate file owner")
    assert not data_root(live).exists()


async def test_failed_review_rerun_publishes_prior_bytes_and_keeps_command_history(tmp_path, monkeypatch, quiet_previews):
    import sqlite3

    settings = _settings(tmp_path)
    worker = FakeWorker(state=await _saved_state(settings))
    client = worker.client()

    async def fail_after_edit(job_id, db, settings_arg, sink):
        output = settings_arg.output_dir / job_id / "accessible_syllabus.pdf"
        output.write_bytes(b"broken candidate")
        job = await db.get(Job, job_id)
        job.status = "failed"
        job.output_path = None
        job.error = "failed candidate"
        failure = {"failure": {"reason": "KeyError", "where": "tagger.x:1"}}
        db.add(JobStep(job_id=job_id, step_name="tagging", status="failed", result_json=json.dumps(failure)))
        await db.commit()

    monkeypatch.setattr(runner_tasks, "run_tagging_and_validation", fail_after_edit)
    await runner_tasks.run_task(client, _task("review", action={"type": "edit", "change_id": 1, "text": "New description"}), settings)
    await client.close()
    assert worker.completed["review_restored"] is True
    assert worker.failed is None
    assert worker.completed["job"]["status"] == "manual_remediation"
    # The result is the one from before; why the change failed goes with it.
    assert "failed" not in {step["status"] for step in worker.completed["job"]["steps"]}
    tagging = next(step for step in worker.completed["failed_steps"] if step["step_name"] == "tagging")
    assert (tagging["status"], tagging["result"]["failure"]["reason"]) == ("failed", "KeyError")
    assert worker.completed["failure"]["reason"] == "RuntimeError"
    assert worker.uploads["output.pdf"][1] == PDF
    changes = json.loads(worker.uploads["views/figure-changes.json"][1])
    assert len(changes) == 1 and changes[0]["review_status"] == "pending_review"
    with tarfile.open(fileobj=io.BytesIO(worker.uploads["state.tar.gz"][1]), mode="r:gz") as archive:
        member = next(item for item in archive.getmembers() if item.name.endswith(".db"))
        local = tmp_path / "published.db"
        local.write_bytes(archive.extractfile(member).read())
    with sqlite3.connect(local) as db:
        phase, edits = db.execute("SELECT phase, edits_json FROM review_revisions").fetchone()
        assert phase == "failed" and "New description" in edits


async def test_sync_acknowledgements_are_versioned_and_replay_is_idempotent(tmp_path, quiet_previews):
    import sqlite3

    settings = _settings(tmp_path)
    state = await _saved_state(settings)
    task = _task("sync", overrides={"changes": {"1": "kept"}, "tasks": {"1": "resolved"}}, overrides_version=7)
    for _ in range(2):
        worker = FakeWorker(state=state)
        client = worker.client()
        await runner_tasks.run_task(client, task, settings)
        await client.close()
        assert worker.failed is None
        state = worker.uploads["state.tar.gz"][1]
    with tarfile.open(fileobj=io.BytesIO(state), mode="r:gz") as archive:
        member = next(item for item in archive.getmembers() if item.name.endswith(".db"))
        local = tmp_path / "sync.db"
        local.write_bytes(archive.extractfile(member).read())
    with sqlite3.connect(local) as db:
        rows = db.execute("SELECT phase, before_json, edits_json FROM review_revisions").fetchall()
        assert len(rows) == 1
        phase, before, after = rows[0]
        assert phase == "published"
        assert json.loads(before)["applied_changes"][0]["review_status"] == "pending_review"
        assert json.loads(after)["applied_changes"][0]["review_status"] == "kept"
        assert json.loads(after)["review_tasks"][0]["status"] == "resolved"


async def test_a_resolved_issue_can_be_reopened(tmp_path, quiet_previews):
    settings = _settings(tmp_path)
    state = await _saved_state(settings)
    # An issue reopened before any runner saw it resolved is still just open.
    for version, status in enumerate(["pending_review", "resolved", "pending_review"], start=1):
        worker = FakeWorker(state=state)
        client = worker.client()
        task = _task("sync", overrides={"tasks": {"1": status}}, overrides_version=version)
        await runner_tasks.run_task(client, task, settings)
        await client.close()
        assert worker.failed is None
        assert json.loads(worker.uploads["views/review-tasks.json"][1])[0]["status"] == status
        state = worker.uploads["state.tar.gz"][1]


async def test_three_reviews_bound_archived_copies_and_failed_review_restores_latest_bytes(
    tmp_path, monkeypatch, quiet_previews,
):
    import sqlite3
    from pathlib import Path

    from app.runner.state import attempt_settings, data_root
    from app.services.review_revisions import preserve_output

    settings = _settings(tmp_path)
    state = await _saved_state(settings)
    reruns = 0

    async def rerun(job_id, db, settings_arg, sink):
        nonlocal reruns
        reruns += 1
        assert data_root(settings_arg) == data_root(attempt_settings(settings, f"review-{reruns}"))
        output = settings_arg.output_dir / job_id / "accessible_syllabus.pdf"
        output.write_bytes(PDF + f"candidate {reruns}".encode())
        job = await db.get(Job, job_id)
        job.output_path = preserve_output(output)
        assert len(list((output.parent / "published").glob("*/*.pdf"))) <= 2
        job.status = "failed" if reruns == 4 else "manual_remediation"
        await db.commit()

    monkeypatch.setattr(runner_tasks, "run_tagging_and_validation", rerun)
    for number in range(1, 5):
        lease = f"review-{number}"
        worker = FakeWorker(state=state, lease=lease)
        client = worker.client()
        await runner_tasks.run_task(client, _task("review", lease=lease, action={
            "type": "edit", "change_id": number, "text": f"Description revision {number}",
        }), settings)
        await client.close()
        assert worker.failed is None
        assert worker.completed["job"]["status"] == "manual_remediation"
        expected = PDF + f"candidate {min(number, 3)}".encode()
        assert worker.uploads["output.pdf"][1] == expected
        state = worker.uploads["state.tar.gz"][1]
        with tarfile.open(fileobj=io.BytesIO(state), mode="r:gz") as archive:
            files = {item.name for item in archive.getmembers() if item.isfile()}
            copies = [name for name in files if "/published/" in name]
            assert len(copies) == 1  # Terminal state needs only the selected PDF.
            member = next(item for item in archive.getmembers() if item.name.endswith(".db"))
            local = tmp_path / f"revision-{number}.db"
            local.write_bytes(archive.extractfile(member).read())
        with sqlite3.connect(local) as db:
            rows = db.execute("SELECT phase, before_json, edits_json, published_json FROM review_revisions ORDER BY revision").fetchall()
            assert len(rows) == number
            assert rows[-1][0] == ("failed" if number == 4 else "published")
            for _, *snapshots in rows:
                for raw in snapshots:
                    for saved_job in json.loads(raw or "{}").get("jobs", []):
                        if saved_job["output_path"]:
                            relative = Path(saved_job["output_path"]).relative_to(data_root(settings))
                            assert relative.parts[0] == "output"
                            assert str(relative) in files
            if number >= 2:
                assert any("retired_output_sha256" in raw for row in rows for raw in row[1:] if raw)
    assert reruns == 4


async def test_review_compensation_restores_prior_bytes_in_a_different_attempt(
    tmp_path, monkeypatch, quiet_previews,
):
    import hashlib
    import sqlite3
    from pathlib import Path

    from app.models import ReviewRevision
    from app.runner.state import attempt_settings, data_root
    from app.services.job_state import clear_terminal_artifacts
    from app.services.review_revisions import preserve_output

    settings = _settings(tmp_path)
    first = attempt_settings(settings, "review-attempt-A")
    second = attempt_settings(settings, "review-attempt-B")
    expected = PDF + b"review one selected bytes"
    literal_text = f"The document mentions {first.output_dir / JOB_ID / 'literal.pdf'}"
    calls = []
    written = []

    async def rerun(job_id, db, scoped, sink):
        calls.append(data_root(scoped))
        job = await db.get(Job, job_id)
        if data_root(scoped) == data_root(second):
            prior = await db.get(ReviewRevision, (job_id, 1))
            saved = json.loads(prior.published_json)
            prior_path = Path(saved["jobs"][0]["output_path"])
            assert prior_path.is_relative_to(data_root(second))
            assert prior_path.read_bytes() == expected
            assert saved["alt_texts"][0]["edited_text"] == literal_text
            assert Path(saved["alt_texts"][0]["image_path"]).is_file()
        output = scoped.output_dir / job_id / "accessible_syllabus.pdf"
        output.write_bytes(expected if len(calls) == 1 else b"broken second candidate")
        written.append(output.read_bytes())
        job.output_path = preserve_output(output)
        job.status = "manual_remediation" if len(calls) == 1 else "failed"
        if len(calls) == 2:
            clear_terminal_artifacts(job)
        await db.commit()

    monkeypatch.setattr(runner_tasks, "run_tagging_and_validation", rerun)
    original = await _saved_state(settings)
    worker_a = FakeWorker(state=original, lease="review-attempt-A")
    client_a = worker_a.client()
    await runner_tasks.run_task(client_a, _task("review", lease="review-attempt-A", action={
        "type": "edit", "change_id": 1, "text": literal_text,
    }), settings)
    await client_a.close()
    assert worker_a.failed is None
    assert worker_a.uploads["output.pdf"][1] == expected
    assert not data_root(first).exists()  # Compensation cannot fall back to A's files.

    worker_b = FakeWorker(state=worker_a.uploads["state.tar.gz"][1], lease="review-attempt-B")
    client_b = worker_b.client()
    await runner_tasks.run_task(client_b, _task("review", lease="review-attempt-B", action={
        "type": "edit", "change_id": 2, "text": "Second attempt's replacement",
    }), settings)
    await client_b.close()
    assert calls == [data_root(first), data_root(second)]
    assert written == [expected, b"broken second candidate"]
    assert worker_b.failed is None
    assert worker_b.completed["job"]["status"] == "manual_remediation"
    assert worker_b.uploads["output.pdf"][1] == expected
    assert worker_b.uploads["figures/0"][1] == b"figure-png"
    assert not data_root(second).exists()

    with tarfile.open(fileobj=io.BytesIO(worker_b.uploads["state.tar.gz"][1]), mode="r:gz") as archive:
        files = {item.name for item in archive.getmembers() if item.isfile()}
        assert len([name for name in files if "/published/" in name]) == 1
        member = next(item for item in archive.getmembers() if item.name.endswith(".db"))
        local = tmp_path / "after-compensation.db"
        local.write_bytes(archive.extractfile(member).read())
    with sqlite3.connect(local) as db:
        rows = db.execute("SELECT phase, before_json, edits_json, published_json FROM review_revisions ORDER BY revision").fetchall()
        assert [row[0] for row in rows] == ["published", "failed"]
        assert json.loads(rows[0][1])["jobs"][0]["retired_output_sha256"] == hashlib.sha256(PDF).hexdigest()
        for _, *snapshots in rows:
            for raw in snapshots:
                saved = json.loads(raw or "{}")
                for job in saved.get("jobs", []):
                    for field in ("input_path", "output_path"):
                        if job[field]:
                            assert str(Path(job[field]).relative_to(data_root(settings))) in files
                for figure in saved.get("alt_texts", []):
                    assert str(Path(figure["image_path"]).relative_to(data_root(settings))) in files
        # The failed command's attempted edit remains in history; compensation
        # restores the successful description including its literal old path.
        assert json.loads(rows[1][1])["alt_texts"][0]["edited_text"] == literal_text
        assert json.loads(rows[1][2])["alt_texts"][0]["edited_text"] == "Second attempt's replacement"


async def test_revision_relocation_handles_old_snapshot_roots_without_rewriting_history(tmp_path):
    import copy
    import sqlite3

    from app.runner.state import attempt_settings, data_root, relocate_database

    base = _settings(tmp_path)
    state = await _saved_state(base)
    archive = tmp_path / "original.tar.gz"
    archive.write_bytes(state)
    first = attempt_settings(base, "attempt-A")
    second = attempt_settings(base, "attempt-B")
    unpack_state(first, JOB_ID, archive)
    # Simulate the existing bug: the live job uses A while its three snapshots
    # still refer to different, older roots. Derive each snapshot's own origin.
    origins = [data_root(base), data_root(attempt_settings(base, "older-1")),
               data_root(attempt_settings(base, "older-2"))]
    snapshots = []
    for index, origin in enumerate(origins):
        literal = f"Keep this literal {origin / 'output' / JOB_ID / 'report.pdf'}"
        snapshots.append({
            "jobs": [{"id": JOB_ID, "input_path": str(origin / "uploads" / f"{JOB_ID}.pdf"),
                      "output_path": str(origin / "output" / JOB_ID / "accessible_syllabus.pdf") if index else None,
                      "retired_output_sha256": "a" * 64, "original_filename": literal,
                      "structure_json": json.dumps({"text": literal})}],
            "alt_texts": [{"job_id": JOB_ID, "image_path": str(origin / "processing" / JOB_ID / "figures" / "figure_0.png"),
                           "edited_text": literal}],
            "applied_changes": [{"job_id": JOB_ID, "metadata_json": json.dumps({"path": literal})}],
        })
    originals = copy.deepcopy(snapshots)
    command = json.dumps({"type": "edit", "text": str(origins[0] / "literal-user-text")})
    with sqlite3.connect(database_path(first, JOB_ID)) as db:
        db.execute("INSERT INTO review_revisions (job_id, revision, command_id, phase, command_json, before_json, edits_json, published_json) VALUES (?, 1, 'command', 'published', ?, ?, ?, ?)",
                   (JOB_ID, command, *(json.dumps(saved) for saved in snapshots)))
    modern = pack_state(first, JOB_ID, tmp_path / "canonical.tar.gz", canonical_root=data_root(base))
    # Packing canonicalizes the archived database copy, never the active attempt.
    with sqlite3.connect(database_path(first, JOB_ID)) as db:
        assert db.execute("SELECT before_json FROM review_revisions").fetchone()[0] == json.dumps(originals[0])
    unpack_state(second, JOB_ID, modern)
    with sqlite3.connect(database_path(second, JOB_ID)) as db:
        row = db.execute("SELECT command_json, before_json, edits_json, published_json FROM review_revisions").fetchone()
        assert row[0] == command
        for index, raw in enumerate(row[1:]):
            relocated = json.loads(raw)
            expected = copy.deepcopy(originals[index])
            expected["jobs"][0]["input_path"] = str(input_path(second, JOB_ID))
            if expected["jobs"][0]["output_path"]:
                expected["jobs"][0]["output_path"] = str(second.output_dir / JOB_ID / "accessible_syllabus.pdf")
                assert Path(expected["jobs"][0]["output_path"]).is_file()
            expected["alt_texts"][0]["image_path"] = str(second.processing_dir / JOB_ID / "figures" / "figure_0.png")
            assert Path(expected["alt_texts"][0]["image_path"]).is_file()
            assert relocated == expected  # Text, metadata, null pointers and digests unchanged.
    # The deployed runner's journal-less databases still restore normally.
    with sqlite3.connect(database_path(second, JOB_ID)) as db:
        db.execute("DROP TABLE review_revisions")
    relocate_database(database_path(second, JOB_ID), JOB_ID, data_root(base))


# --- Runner lifecycle: health, restart, drain, retries -------------------------


async def _no_sleep(_seconds):
    pass


@pytest.mark.parametrize(
    "status,counts",
    [(200, True), (204, True), (409, True), (401, False), (403, False), (502, False)],
)
async def test_worker_client_records_contact_only_for_real_answers(status, counts):
    def handler(_request):
        return httpx.Response(status, json={"task": None} if status == 200 else None)

    client = WorkerClient(WORKER, "host-token", transport=httpx.MockTransport(handler))
    assert client.last_contact is None
    try:
        await client.claim("runner")
    except (httpx.HTTPError, ValueError):
        pass
    assert (client.last_contact is not None) is counts
    await client.close()


async def test_worker_client_records_no_contact_when_unreachable():
    def handler(request):
        raise httpx.ConnectError("refused", request=request)

    client = WorkerClient(WORKER, "host-token", transport=httpx.MockTransport(handler))
    with pytest.raises(httpx.ConnectError):
        await client.claim("runner")
    assert client.last_contact is None
    await client.close()


async def test_runner_gives_up_after_a_long_silence_from_the_worker(monkeypatch):
    from app.runner import __main__ as runner_main

    clock = [100.0]
    control = runner_main.RunnerControl()

    class Client:
        last_contact: float | None = None

    client = Client()
    health = runner_main.RunnerHealth(
        client, started=clock[0], give_up_after=600.0, clock=lambda: clock[0]
    )
    checks = []

    async def sleep(_stopping):
        checks.append(control.stopping.is_set())
        if len(checks) == 1:
            client.last_contact = clock[0]  # the Worker answers
            clock[0] += 500.0  # quiet, but under the limit
        elif len(checks) == 2:
            clock[0] += 200.0  # 700 s since the last answer

    monkeypatch.setattr(runner_main, "_watch_pause", sleep)
    await asyncio.wait_for(runner_main._watch_contact(control, health), 1)
    assert checks == [False, False]
    assert control.stopping.is_set()
    assert health.failure is not None and "no answer from the Worker" in health.failure


def _lifecycle_main(monkeypatch, settings, client, signals=None):
    from app.runner import __main__ as runner_main

    signals = [] if signals is None else signals
    monkeypatch.setattr(runner_main, "get_settings", lambda: settings)
    monkeypatch.setattr(runner_main, "ensure_dirs", lambda: None)
    monkeypatch.setattr(runner_main, "WorkerClient", lambda *_args: client)
    monkeypatch.setattr(
        asyncio.get_running_loop(),
        "add_signal_handler",
        lambda _signal, callback: signals.append(callback),
    )
    return runner_main, signals


async def test_runner_exits_nonzero_after_repeated_token_refusals(tmp_path, monkeypatch):
    settings = _settings(tmp_path)

    class Client:
        base_url = WORKER
        alive_file = None
        last_contact: float | None = None
        calls = 0
        closed = False

        async def claim(self, _runner):
            self.calls += 1
            request = httpx.Request("POST", f"{WORKER}/claim")
            status = 503 if self.calls == 2 else 401
            response = httpx.Response(status, request=request)
            raise httpx.HTTPStatusError("refused", request=request, response=response)

        async def release(self, _task):
            pass

        async def close(self):
            self.closed = True

    client = Client()
    runner_main, _signals = _lifecycle_main(monkeypatch, settings, client)
    monkeypatch.setattr(runner_main, "_sleep_unless", lambda *_args: _no_sleep(0))
    with pytest.raises(SystemExit) as exited:
        await asyncio.wait_for(runner_main.main(), 1)
    assert exited.value.code != 0
    assert "RUNNER_TOKEN" in str(exited.value.code)
    # A 503 between refusals is not a refusal; three in a row are needed.
    assert client.calls == 1 + 1 + runner_main.AUTH_REFUSAL_LIMIT
    assert client.closed


def _one_task_then_stop(signals, started):
    class Client:
        base_url = WORKER
        alive_file = None
        last_contact: float | None = None
        calls = 0
        closed = False

        def __init__(self):
            self.released: list[str] = []

        async def claim(self, _runner):
            self.calls += 1
            if self.calls == 1:
                return _task()
            await started.wait()
            signals[0]()
            return None

        async def release(self, task):
            self.released.append(task.job_id)

        async def close(self):
            self.closed = True

    return Client()


async def test_shutdown_lets_a_finishing_task_publish_instead_of_releasing(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    settings.runner_drain_seconds = 2.0
    started = asyncio.Event()
    finished = asyncio.Event()
    signals: list = []
    client = _one_task_then_stop(signals, started)
    runner_main, _ = _lifecycle_main(monkeypatch, settings, client, signals)

    async def run(_client, _task, _settings):
        started.set()
        await asyncio.sleep(0.05)
        finished.set()

    monkeypatch.setattr(runner_main, "run_task", run)
    await asyncio.wait_for(runner_main.main(), 3)
    assert finished.is_set()
    assert client.released == []


async def test_shutdown_releases_tasks_that_do_not_finish_in_time(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    settings.runner_drain_seconds = 0.05
    started = asyncio.Event()
    cancelled = asyncio.Event()
    signals: list = []
    client = _one_task_then_stop(signals, started)
    runner_main, _ = _lifecycle_main(monkeypatch, settings, client, signals)

    async def run(_client, _task, _settings):
        started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(runner_main, "run_task", run)
    await asyncio.wait_for(runner_main.main(), 2)
    assert cancelled.is_set()
    assert client.released == [JOB_ID]
    assert client.closed


@pytest.mark.parametrize("call", ["progress", "fail"])
@pytest.mark.parametrize("failure", [502, 503, "transport"])
async def test_progress_and_failure_reports_retry_transient_errors(monkeypatch, call, failure):
    from app.runner import client as runner_client

    requests = []

    def handler(request):
        requests.append(request)
        if len(requests) == 3:
            if call == "fail":
                return httpx.Response(204)
            return httpx.Response(200, json={"ok": True})
        if failure == "transport":
            raise httpx.ReadError("connection reset")
        return httpx.Response(failure)

    monkeypatch.setattr(runner_client.asyncio, "sleep", _no_sleep)
    client = WorkerClient(WORKER, "host-token", transport=httpx.MockTransport(handler))
    if call == "progress":
        await client.progress(_task(), {"step": "classify", "status": "running"})
    else:
        await client.fail(_task(), "broken")
    await client.close()
    assert len(requests) == 3


async def test_failure_report_retries_after_the_deadline(monkeypatch):
    # A task that ran out of time still has to say so; its report is not bound
    # by the deadline that ended it.
    from app.runner import client as runner_client

    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(204) if len(requests) == 2 else httpx.Response(503)

    monkeypatch.setattr(runner_client.asyncio, "sleep", _no_sleep)
    client = WorkerClient(WORKER, "host-token", transport=httpx.MockTransport(handler))
    await client.fail(_task(deadline=int((time.time() - 5) * 1000)), "too slow")
    await client.close()
    assert len(requests) == 2


async def test_runner_stops_with_an_error_when_a_task_leaves_a_thread_running(
    tmp_path, monkeypatch
):
    # Python can't stop a thread, so a slot whose thread won't finish is only
    # recovered by restarting the process.
    from app.services.thread_work import ThreadsOverran

    settings = _settings(tmp_path)
    settings.runner_drain_seconds = 0.05
    started = asyncio.Event()
    signals: list = []
    client = _one_task_then_stop(signals, started)
    runner_main, _ = _lifecycle_main(monkeypatch, settings, client, signals)

    async def run(_client, _task, _settings):
        started.set()
        raise ThreadsOverran("1 thread(s) still running")

    monkeypatch.setattr(runner_main, "run_task", run)
    with pytest.raises(SystemExit) as exited:
        await asyncio.wait_for(runner_main.main(), 2)
    assert exited.value.code != 0
    assert "thread" in str(exited.value.code)
    assert client.closed


def test_a_runner_frozen_by_one_call_ends_itself_and_says_where():
    # The search holds Python's global lock, so nothing inside Python can stop it.
    script = """
import asyncio, re, sys
from types import SimpleNamespace
from app.runner import __main__ as runner_main

class Client:
    base_url = "http://worker"
    alive_file = last_contact = None
    task = SimpleNamespace(kind="process", job_id="job", attempt=1)
    async def claim(self, runner):
        task, self.task = self.task, None
        return task
    async def release(self, task): pass
    async def close(self): pass

def endless_search():
    re.match("(a+)+$", "a" * 60 + "b")

async def run_task(client, task, settings):
    if sys.argv[1] == "frozen":
        await asyncio.to_thread(endless_search)
    await asyncio.sleep(6)
    runner_main.os.kill(runner_main.os.getpid(), runner_main.signal.SIGTERM)

runner_main.get_settings = lambda: SimpleNamespace(
    runner_worker_url="http://worker", runner_token="token", runner_id="", runner_slots=1,
    runner_alive_file="", runner_contact_timeout_seconds=60, runner_poll_seconds=0.1,
    runner_drain_seconds=1,
)
runner_main.ensure_dirs = lambda: None
runner_main.cleanup_abandoned_attempts = lambda settings: None
runner_main.WorkerClient = lambda *args: Client()
runner_main.run_task = run_task
real = runner_main._end_if_frozen
runner_main._end_if_frozen = lambda seconds: real(float(sys.argv[2]))
asyncio.run(runner_main.main())
print("stopped when asked")
"""

    def run(kind, limit):
        return subprocess.run(
            [sys.executable, "-c", script, kind, limit],
            capture_output=True,
            text=True,
            timeout=60,
            env={**os.environ, "LLM_API_KEY": "none"},
        )

    frozen = run("frozen", "2")
    assert frozen.returncode == 1
    assert "endless_search" in frozen.stderr
    # A runner that is only slow is left alone.
    slow = run("slow", "4")
    assert (slow.returncode, slow.stdout.strip()) == (0, "stopped when asked"), slow.stderr


async def test_run_task_bounds_the_thread_join(tmp_path, monkeypatch):
    seen = {}
    real = runner_tasks.owned_thread_work

    def owned(**kwargs):
        seen.update(kwargs)
        return real(**kwargs)

    async def run(self):
        return None

    settings = _settings(tmp_path)
    settings.runner_thread_join_seconds = 7.0
    monkeypatch.setattr(runner_tasks, "owned_thread_work", owned)
    monkeypatch.setattr(runner_tasks.ClaimedTaskExecution, "run", run)
    await runner_tasks.run_task(FakeWorker().client(), _task(), settings)
    assert seen == {"join_timeout": 7.0}
