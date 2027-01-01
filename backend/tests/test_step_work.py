"""What is kept when a step fails: why, how far it had come and what it had used."""

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

import httpx
import pikepdf
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import Settings
from app.models import Base, Job, JobStep
from app.pipeline import orchestrator
from app.pipeline.classify import ClassificationResult
from app.pipeline.ocr import OcrResult
from app.pipeline.step_work import StepWork, describe_failure
from app.pipeline.steps import PIPELINE_STEPS
from app.pipeline.structure import StructureResult
from app.pipeline.validator import ValidationResult
from app.services.llm_client import (
    ModelAccessRefused,
    _record_response_usage,
    refuse_model_access,
    track_llm_usage,
)
from app.services.model_led_remediation import HarnessRemediationResult
from app.services.pdf_preflight import PdfUploadPreflightError, preflight_pdf_upload
from tests.test_model_led_remediation import _element, _structure
from tests.test_orchestrator_failure_state import _RecordingJobManager

QUOTED = "Grades for Ada Lovelace"
BUDGET = ModelAccessRefused(429, "quota_exceeded", "budget")


def _answered(cost: float) -> None:
    """A model's answer, as the client counts it."""
    _record_response_usage({"usage": {"prompt_tokens": 100, "completion_tokens": 10, "cost": cost}})


def _caught(error: Exception) -> Exception:
    try:
        raise error
    except Exception as caught:
        return caught


def test_a_failure_is_described_without_its_message(tmp_path: Path) -> None:
    path = tmp_path / f"{QUOTED}.pdf"
    path.write_text(QUOTED)
    with pytest.raises(PdfUploadPreflightError) as caught:
        preflight_pdf_upload(path, settings=Settings(llm_api_key="check-only"))
    described = describe_failure(caught.value)
    assert described["reason"].startswith("PdfUploadPreflightError<")
    assert described["where"].startswith("pdf_preflight.preflight_pdf_upload:")
    assert QUOTED not in json.dumps(described)


def test_a_failure_with_a_code_says_which_one_it_was() -> None:
    assert describe_failure(_caught(BUDGET))["reason"] == "ModelAccessRefused:quota_exceeded"
    # A code comes from the service that refused, and could be a sentence.
    refusal = ModelAccessRefused(429, f"{QUOTED} is over", "")
    assert describe_failure(_caught(refusal))["reason"] == "ModelAccessRefused"


def test_a_failure_names_what_caused_it() -> None:
    request = httpx.Request("POST", "http://layout.test")
    try:
        try:
            httpx.Response(503, request=request).raise_for_status()
        except httpx.HTTPStatusError as error:
            raise RuntimeError(QUOTED) from error
    except RuntimeError as error:
        assert describe_failure(error)["reason"] == "RuntimeError<HTTPStatusError:503"


async def test_what_a_failed_piece_of_work_used_is_still_counted() -> None:
    async def part(cost: float) -> None:
        with track_llm_usage() as own:
            _answered(cost)
            assert own.cost_usd == cost
            if cost > 1:
                raise RuntimeError("stopped")

    with track_llm_usage():
        work = StepWork()
        work.begin("alt_text")
        await asyncio.gather(part(0.25), part(2.0), part(0.5), return_exceptions=True)
        used = work.so_far()["llm_usage"]
        assert (used["request_count"], used["cost_usd"]) == (3, 2.75)
        work.begin("tagging")
        assert work.so_far() == {}


def test_what_a_step_had_already_saved_is_not_counted_twice() -> None:
    with track_llm_usage():
        work = StepWork()
        work.begin("structure")
        _answered(0.25)
        _answered(0.5)
        saved = {"headings": 3, "llm_usage": {"request_count": 1, "cost_usd": 0.25}}
        result = work.so_far(saved)
    assert result["headings"] == 3
    assert result["llm_usage"]["request_count"] == 2
    assert result["llm_usage"]["cost_usd"] == 0.75


class _Run:
    """A pipeline over one small PDF, with stand-ins for the slow parts."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str = "digital",
                 uploaded_as: str = "source.pdf"):
        self.uploaded_as = uploaded_as
        self.source = tmp_path / "source.pdf"
        pdf = pikepdf.new()
        pdf.add_blank_page()
        pdf.save(self.source)
        self.progress = _RecordingJobManager()

        async def classify(path: Path) -> ClassificationResult:
            return ClassificationResult(
                type=kind, total_pages=1, detected_language="en", confidence=1, pages_with_text=1,
            )

        async def extract(*args: object, **kwargs: object) -> StructureResult:
            return StructureResult(
                document_json=_structure([_element("paragraph", QUOTED, 700)]),
                page_count=1, headings_count=0, tables_count=0, figures_count=0, figures=[],
            )

        async def validate(**kwargs: object) -> ValidationResult:
            return ValidationResult(compliant=True, raw_report={})

        monkeypatch.setattr(orchestrator, "classify_pdf", classify)
        monkeypatch.setattr(orchestrator, "extract_structure", extract)
        monkeypatch.setattr(orchestrator, "validate_pdf", validate)
        monkeypatch.setattr(orchestrator, "create_job_dir", lambda _: tmp_path)
        monkeypatch.setattr(orchestrator, "get_output_path", lambda _, name: tmp_path / name)

    async def __call__(self) -> tuple[Job, dict[str, dict[str, Any]]]:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker() as db:
            db.add(Job(id="job", input_path=str(self.source), filename="source.pdf",
                       original_filename=self.uploaded_as,
                       owner_session_hash="owner", status="queued"))
            for step in PIPELINE_STEPS:
                db.add(JobStep(job_id="job", step_name=step))
            await db.commit()
        settings = Settings(llm_api_key="check-only")
        await orchestrator.run_pipeline("job", maker, settings, self.progress)
        async with maker() as db:
            job = await db.get(Job, "job")
            assert job
            results = {
                step.step_name: json.loads(step.result_json) if step.result_json else {}
                for step in await db.scalars(select(JobStep))
            }
        await engine.dispose()
        return job, results


async def test_a_budget_that_runs_out_leaves_the_reason_the_cost_and_how_far_it_came(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def remediate(**kwargs: Any) -> HarnessRemediationResult:
        _answered(0.75)
        kwargs["found"].update(pages=1, problems=2)
        kwargs["on_progress"]({"phase": "fixing", "message": "Fixing and checking 1 page"})
        _answered(0.5)
        kwargs["found"].update(problems=3)
        raise refuse_model_access(BUDGET)

    monkeypatch.setattr(orchestrator, "remediate_with_harness", remediate)
    run = _Run(tmp_path, monkeypatch)
    job, results = await run()

    assert (job.status, job.error) == ("failed", BUDGET.user_message)
    kept = results["alt_text"]
    assert kept["failure"]["reason"] == "ModelAccessRefused:quota_exceeded"
    assert kept["found"] == {"pages": 1, "problems": 3}
    assert (kept["llm_usage"]["request_count"], kept["llm_usage"]["cost_usd"]) == (2, 1.25)
    # What the steps before it had to say is still there.
    assert results["structure"]["page_count"] == 1
    # If the runner had been lost instead, the Worker would have had this much.
    [told] = [event["result"] for event in run.progress.events if event["step"] == "alt_text" and "result" in event]
    assert told["found"] == {"pages": 1, "problems": 2}  # type: ignore[index]
    assert told["llm_usage"]["cost_usd"] == 0.75  # type: ignore[index]


async def test_an_unexpected_error_is_kept_apart_from_what_it_quotes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def remediate(**kwargs: Any) -> HarnessRemediationResult:
        raise KeyError(QUOTED)

    monkeypatch.setattr(orchestrator, "remediate_with_harness", remediate)
    job, results = await _Run(tmp_path, monkeypatch)()

    assert job.status == "failed"
    assert results["alt_text"]["failure"]["reason"] == "KeyError"
    assert QUOTED not in json.dumps(results["alt_text"])


async def test_a_failure_while_tagging_keeps_what_was_used_before_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def remediate(**kwargs: Any) -> HarnessRemediationResult:
        _answered(0.75)
        return HarnessRemediationResult(structure_json=kwargs["structure_json"], alt_texts=[])

    async def tag(**kwargs: Any) -> None:
        _answered(0.5)
        raise RuntimeError("tagger exploded")

    monkeypatch.setattr(orchestrator, "remediate_with_harness", remediate)
    monkeypatch.setattr(orchestrator, "tag_pdf", tag)
    job, results = await _Run(tmp_path, monkeypatch)()

    assert (job.status, job.error) == ("failed", "tagger exploded")
    assert results["alt_text"]["llm_usage"]["cost_usd"] == 0.75
    assert results["tagging"]["llm_usage"]["cost_usd"] == 0.5
    assert results["tagging"]["failure"]["reason"] == "RuntimeError"
    assert "orchestrator.evaluate_candidate" in results["tagging"]["failure"]["where"]


@pytest.mark.parametrize("code", ["timed_out", "exit_7"])
async def test_failed_text_recognition_says_how_it_ended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    async def recognize(source: Path, *args: object, **kwargs: object) -> OcrResult:
        return OcrResult(success=False, output_path=source, message=f"could not read {QUOTED}", code=code)

    monkeypatch.setattr(orchestrator, "run_ocr", recognize)
    job, results = await _Run(tmp_path, monkeypatch, kind="scanned")()

    assert job.status == "failed"
    assert results["ocr"]["failure"]["reason"] == f"OcrFailed:{code}"


async def test_the_log_has_no_uploaded_file_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def remediate(**kwargs: Any) -> HarnessRemediationResult:
        return HarnessRemediationResult(
            structure_json={**kwargs["structure_json"], "plan_decided": True}, alt_texts=[],
        )

    monkeypatch.setattr(orchestrator, "remediate_with_harness", remediate)
    caplog.set_level(logging.INFO)  # as the runner logs
    job, _ = await _Run(tmp_path, monkeypatch, uploaded_as=f"{QUOTED}.pdf")()

    assert job.status != "failed", job.error
    assert "app.pipeline.tagger" in {record.name for record in caplog.records}
    assert QUOTED not in caplog.text
