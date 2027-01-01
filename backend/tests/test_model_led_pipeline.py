"""A model-led job through the pipeline, up to what a person can change after it."""

import json
from pathlib import Path

import pikepdf
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import Settings
from app.models import Base, Job, JobStep
from app.pipeline import orchestrator
from app.pipeline.alt_text import AltTextResult, FigureStatus
from app.pipeline.classify import ClassificationResult
from app.pipeline.structure import StructureResult
from app.pipeline.validator import ValidationResult
from app.services.applied_changes import list_figure_changes
from app.services.job_state import clear_terminal_artifacts, reset_rerun_steps
from app.services.llm_client import ModelAccessRefused, go_on_without_models, refuse_model_access
from app.services.model_led_remediation import HarnessRemediationResult
from app.services.review_actions import apply_review_action
from app.services.review_revisions import prepare_review, start_review
from tests.test_model_led_remediation import _element, _structure
from tests.test_orchestrator_failure_state import _RecordingJobManager

STEPS = ("classify", "ocr", "structure", "alt_text", "tagging", "validation", "fidelity")


def _page_with_two_squares(path: Path) -> list[dict[str, float]]:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(612, 792))
    font = pikepdf.Dictionary(Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1, BaseFont=pikepdf.Name.Helvetica)
    page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=pdf.make_indirect(font)))
    page.Contents = pdf.make_stream(
        b"BT /F1 12 Tf 72 700 Td (Two squares) Tj ET\n1 0 0 rg 80 500 90 90 re f\n0 0 1 rg 80 300 90 90 re f"
    )
    pdf.save(path)
    return [{"l": 78.0, "b": b, "r": 172.0, "t": b + 94.0} for b in (498.0, 298.0)]


CHANGED = [{"page": 1, "was": "Two", "now": "2", "before": "", "after": "squares", "times": 1}]


def _numbers_reported(job: Job) -> object:
    return json.loads(job.validation_json or "{}")["remediation"]["model_led_harness"]["changed_numbers"]


def _descriptions(path: Path) -> list[str]:
    with pikepdf.open(path) as pdf:
        return [
            str(obj.Alt)
            for obj in pdf.objects
            if isinstance(obj, pikepdf.Dictionary) and obj.get("/S") == "/Figure" and "/Alt" in obj
        ]


@pytest.mark.parametrize(
    "budget_ran_out,figure,action",
    [
        (False, 0, {"type": "edit", "text": "A red square, 90 points wide"}),
        (True, 0, {"type": "edit", "text": "A red square, 90 points wide"}),
        (False, 0, {"type": "mark_decorative"}),
        (False, 1, {"type": "mark_decorative"}),
    ],
)
async def test_a_person_can_settle_what_the_models_did_or_did_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, budget_ran_out: bool, figure: int, action: dict[str, str]
) -> None:
    source = tmp_path / "source.pdf"
    boxes = _page_with_two_squares(source)
    structure = _structure(
        [
            _element("paragraph", "Two squares", 700),
            *(
                {"type": "figure", "text": "", "page": 0, "bbox": box, "figure_index": index}
                for index, box in enumerate(boxes)
            ),
        ]
    ) | {"model_led_harness_audit": {"review": "passed", "changed_numbers": CHANGED}}

    async def classify(path: Path) -> ClassificationResult:
        return ClassificationResult(
            type="digital", total_pages=1, detected_language="en", confidence=1, pages_with_text=1,
        )

    async def extract(*args: object, **kwargs: object) -> StructureResult:
        return StructureResult(document_json=structure, page_count=1, headings_count=0,
                               tables_count=0, figures_count=2, figures=[])

    async def remediate(**kwargs: object) -> HarnessRemediationResult:
        if budget_ran_out:  # after some pages had passed
            refuse_model_access(ModelAccessRefused(429, "quota_exceeded", "budget"))
            go_on_without_models()
        return HarnessRemediationResult(
            structure_json=structure,
            alt_texts=[
                AltTextResult(0, "A red square", confidence="high"),
                AltTextResult(1, "", status=FigureStatus.NEEDS_DESCRIPTION, confidence="low", reviewable=True),
            ],
        )

    async def validate(**kwargs: object) -> ValidationResult:
        return ValidationResult(compliant=True, raw_report={})

    monkeypatch.setattr(orchestrator, "classify_pdf", classify)
    monkeypatch.setattr(orchestrator, "extract_structure", extract)
    monkeypatch.setattr(orchestrator, "remediate_with_harness", remediate)
    monkeypatch.setattr(orchestrator, "validate_pdf", validate)
    monkeypatch.setattr(orchestrator, "assess_fidelity", lambda **kwargs: ({"checks": []}, []))
    monkeypatch.setattr(orchestrator, "create_job_dir", lambda _: tmp_path)
    monkeypatch.setattr(orchestrator, "get_output_path", lambda _, name: tmp_path / name)
    settings = Settings(llm_api_key="check-only")
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as db:
        db.add(Job(id="job", input_path=str(source), filename="source.pdf", original_filename="source.pdf",
                   owner_session_hash="owner", status="queued"))
        for step in STEPS:
            db.add(JobStep(job_id="job", step_name=step))
        await db.commit()
    await orchestrator._run_pipeline("job", maker, settings, _RecordingJobManager())

    async with maker() as db:
        job = await db.get(Job, "job")
        assert job and job.output_path, job and job.error
        assert job.status != "failed"
        assert "A red square" in _descriptions(Path(job.output_path))
        assert _numbers_reported(job) == CHANGED
        by_figure = {
            json.loads(change.metadata_json)["figure_index"]: change
            for change in await list_figure_changes(db=db, job_id="job")
        }
        described, missing = by_figure[0], by_figure[1]
        # Only the one without a description asks for a person.
        assert (described.review_status, missing.review_status) == ("kept", "pending_review")

        # As the runner does it (runner/tasks.py).
        change = by_figure[figure]
        revision = await prepare_review(db, job, action | {"change_id": change.id})
        await apply_review_action(
            job=job, db=db, action=action["type"], change_id=change.id, text=action.get("text")
        )
        await start_review(db, job, revision)
        clear_terminal_artifacts(job)
        await reset_rerun_steps(db, "job")
        await db.commit()
        await orchestrator.run_tagging_and_validation("job", db, settings, _RecordingJobManager())
        job = await db.get(Job, "job")
        assert job and job.output_path
        heard = _descriptions(Path(job.output_path))
        if "text" in action:
            assert action["text"] in heard
        else:
            assert heard == [text for index, text in enumerate(["A red square", ""]) if text and index != figure]
        assert _numbers_reported(job) == CHANGED
        # The person decided this one, so it does not come back for their approval.
        settled = {
            json.loads(change.metadata_json)["figure_index"]: change
            for change in await list_figure_changes(db=db, job_id="job")
        }[figure]
        assert (settled.id != change.id, settled.review_status) == (True, "kept")
        assert json.loads(settled.after_json)["status"] == ("approved" if "text" in action else "rejected")
    await engine.dispose()
