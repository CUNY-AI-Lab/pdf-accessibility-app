"""What happens to a PDF while the service that reads page layout is away."""

import asyncio
import time
from pathlib import Path

import httpx
import pytest

from app.pipeline import docling_io, structure
from app.runner import tasks as runner_tasks
from tests.test_runner import FakeWorker, _finish_as_reviewed, _settings, _task, quiet_previews

__all__ = ["quiet_previews"]
LIMIT = 0.1  # seconds for one conversion, in place of five minutes


class LayoutService:
    def __init__(self) -> None:
        self.away_until = 0.0
        self.away_once_it_has_the_file = False
        self.cannot_read = False
        self.forgotten = False
        self.submitted = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if time.monotonic() < self.away_until:
            self.forgotten = True
            raise httpx.ConnectError("refused")
        if request.method == "POST":
            self.submitted += 1
            self.forgotten = False
            if self.away_once_it_has_the_file and self.submitted == 1:
                self.away_until = time.monotonic() + 3 * LIMIT
                raise httpx.ReadError("reset")
            return httpx.Response(200, json={"task_id": f"task-{self.submitted}"})
        if "/status/" in request.url.path:
            if self.forgotten:
                return httpx.Response(404)
            return httpx.Response(
                200,
                json={"task_status": "failure", "error_message": "page 3 is broken"}
                if self.cannot_read
                else {"task_status": "success"},
            )
        if "/result/" in request.url.path:
            return httpx.Response(200, json={"document": {"json_content": {"texts": []}}})
        return httpx.Response(200, json={})


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch) -> LayoutService:
    service, client, sleep = LayoutService(), httpx.AsyncClient, asyncio.sleep
    monkeypatch.setattr(
        httpx, "AsyncClient",
        lambda **kwargs: client(**{"transport": httpx.MockTransport(service), **kwargs}),
    )
    monkeypatch.setattr(docling_io.asyncio, "sleep", lambda delay: sleep(min(delay, 0.01)))
    return service


async def _run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeWorker:
    """One task, with a pipeline that only reads the layout."""

    async def pipeline(job_id, session_maker, settings, sink) -> None:
        pdf = settings.upload_dir / f"{job_id}.pdf"
        await structure._convert_via_docling_serve(pdf, tmp_path, "http://layout.test", LIMIT)
        await _finish_as_reviewed(session_maker, settings, job_id)

    monkeypatch.setattr(runner_tasks, "run_pipeline", pipeline)
    worker = FakeWorker()
    client = worker.client()
    await runner_tasks.run_task(client, _task(), _settings(tmp_path))
    await client.close()
    return worker


@pytest.mark.parametrize("has_the_file", [False, True])
async def test_a_pdf_waits_for_the_service_and_is_then_finished(
    tmp_path, monkeypatch, quiet_previews, service, has_the_file
):
    if has_the_file:
        service.away_once_it_has_the_file = True
    else:
        service.away_until = time.monotonic() + 3 * LIMIT
    worker = await _run(tmp_path, monkeypatch)
    assert worker.failed is None
    assert worker.completed is not None
    assert service.submitted == (2 if has_the_file else 1)


async def test_the_wait_ends_with_the_jobs_time(tmp_path, service):
    pdf = tmp_path / "in.pdf"
    pdf.write_bytes(b"%PDF")
    service.away_until = float("inf")
    ends = docling_io.job_ends.set(time.time() + 5 * LIMIT)
    with pytest.raises(docling_io.LayoutServiceDown):
        await structure._convert_via_docling_serve(pdf, tmp_path, "http://layout.test", LIMIT)
    docling_io.job_ends.reset(ends)
    assert service.submitted == 0


async def test_a_pdf_the_service_cannot_read_is_not_sent_again(tmp_path, service):
    pdf = tmp_path / "in.pdf"
    pdf.write_bytes(b"%PDF")
    service.cannot_read = True
    with pytest.raises(docling_io.LayoutNotRead) as failed:
        await structure._convert_via_docling_serve(pdf, tmp_path, "http://layout.test", LIMIT)
    assert service.submitted == 1
    assert "task-1" not in str(failed.value)
