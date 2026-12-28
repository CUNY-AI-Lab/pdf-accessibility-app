"""Once the models have finished a document's plan, what follows may repair the
file but not change what is heard in it, nor lose the problems left open."""

import copy
import json
from pathlib import Path
from typing import Any

import pikepdf
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import Settings
from app.models import AltTextEntry, Base, Job, JobStep, ReviewTask
from app.pipeline import orchestrator
from app.pipeline.validator import ValidationResult, Violation
from app.services import file_storage
from app.services.job_state import clear_terminal_artifacts, reset_rerun_steps
from app.services.llm_client import LlmClient
from app.services.structure_text import screen_reader_page_markdown, screen_reader_text
from tests.test_model_led_remediation import _element, _pdf, _structure
from tests.test_orchestrator_failure_state import _RecordingJobManager
from tests.test_tagger_tables import _fixture

NO_CHARACTER = Violation(
    rule_id="ISO 14289-1:2014-7.21.7-1", description="A glyph has no Unicode value",
    severity="error", count=1, category="fonts",
)
OPEN_PROBLEM = {
    "page": 1, "kind": "words", "problem": "The day is wrong.", "quote": "Tuesday", "fix": "Read it again.",
}


def _reviewed(structure: dict[str, Any], unresolved: tuple[dict[str, Any], ...] = ()) -> dict[str, Any]:
    return {
        **structure,
        "plan_decided": True,
        "model_led_harness_audit": {
            "review": "unresolved" if unresolved else "passed",
            "unresolved": list(unresolved),
            "unreviewed_pages": [],
        },
    }


class _Finished:
    """A document after the steps that follow the models' work."""

    def __init__(self, folder: Path, maker: async_sessionmaker[AsyncSession], settings: Settings) -> None:
        self.folder, self.maker, self.settings = folder, maker, settings

    async def run(self, working_pdf: Path | None = None, plan: dict[str, Any] | None = None) -> Job:
        async with self.maker() as db:
            if working_pdf is None:  # after a person's change, as the runner does it (runner/tasks.py)
                job = await db.get(Job, "job")
                assert job
                clear_terminal_artifacts(job)
                await reset_rerun_steps(db, "job")
                await db.commit()
            await orchestrator.run_tagging_and_validation(
                "job", db, self.settings, _RecordingJobManager(), working_pdf, copy.deepcopy(plan)
            )
        async with self.maker() as db:
            job = await db.get(Job, "job")
            assert job and job.output_path, job and job.error
            return job

    async def problems(self) -> list[str]:
        async with self.maker() as db:
            return [task.detail for task in (await db.execute(select(ReviewTask))).scalars() if task.blocking]


@pytest.fixture
async def finished(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    async def passes(**_: Any) -> ValidationResult:
        return ValidationResult(compliant=True, violations=[], raw_report={})

    monkeypatch.setattr(orchestrator, "validate_pdf", passes)
    settings = Settings(
        llm_api_key="check-only",
        upload_dir=tmp_path / "uploads", processing_dir=tmp_path / "processing", output_dir=tmp_path / "output",
    )
    monkeypatch.setattr(file_storage, "get_settings", lambda: settings)
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    settings.upload_dir.mkdir()
    async with maker() as db:
        db.add(Job(
            id="job", input_path=str(settings.upload_dir / "job.pdf"), filename="job.pdf",
            original_filename="sample.pdf", owner_session_hash="owner", status="processing", classification="mixed",
        ))
        for step in ("tagging", "validation", "fidelity"):
            db.add(JobStep(job_id="job", step_name=step))
        await db.commit()
    yield _Finished(tmp_path, maker, settings)
    await engine.dispose()


async def test_no_model_is_asked_to_change_a_reviewed_table(
    finished: _Finished, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = finished.settings.upload_dir / "job.pdf"
    structure = _fixture(source, [["Ann", "Room 4", "Monday"], ["Bo", "Room 7", "Tuesday"], ["Cy", "Room 9", "Friday"]])
    structure["elements"][0].update(review_id="review-0", table_decided=True)
    asked = []

    async def answer(self: LlmClient, *_: Any, **__: Any) -> dict[str, Any]:
        asked.append("asked")
        headers = {
            "task_type": "semantic_unit_adjudication", "unit_id": "review-0", "unit_type": "table",
            "suggested_action": "set_table_headers", "header_rows": [0], "row_header_columns": [0],
            "confidence": "high", "summary": "", "reason": "",
        }
        return {"choices": [{"message": {"content": json.dumps(headers)}, "finish_reason": "stop"}], "usage": {}}

    monkeypatch.setattr(LlmClient, "chat_completion", answer)
    job = await finished.run(source, _reviewed({**structure, "title": "Desks", "language": "en"}))

    assert job.status == "complete", job.fidelity_json
    assert not asked
    with pikepdf.open(job.output_path) as pdf:
        kinds = [str(obj.S) for obj in pdf.objects if isinstance(obj, pikepdf.Dictionary) and "/S" in obj]
    assert kinds.count("/TD") == 9 and "/TH" not in kinds


@pytest.mark.parametrize(("repaired", "kept"), [("The office opens on Tuesday.", True), ("The orifice opens on Tuesday.", False)])
async def test_a_font_repair_is_kept_only_if_the_document_sounds_as_reviewed(
    finished: _Finished, monkeypatch: pytest.MonkeyPatch, repaired: str, kept: bool
) -> None:
    source = _pdf(finished.settings.upload_dir / "job.pdf", [[("The office opens on Tuesday.", 12, 700)]])
    plan = _reviewed(_structure([_element("paragraph", "The office opens on Tuesday.", 700)]), (OPEN_PROBLEM,))
    tried = []

    async def validate(*, pdf_path: Path, **_: Any) -> ValidationResult:
        broken = "repaired" not in Path(pdf_path).name
        return ValidationResult(compliant=not broken, violations=[NO_CHARACTER] if broken else [], raw_report={})

    async def repair(*, lane: str, **given: Any) -> dict[str, Any]:
        tried.append(lane)
        output = finished.folder / "repaired.pdf"
        words = _pdf(finished.folder / "words.pdf", [[(repaired, 12, 700)]])
        tagged = await orchestrator.tag_pdf(
            input_path=words, output_path=output,
            structure_json=_structure([_element("paragraph", repaired, 700)]),
        )
        return {
            "success": True, "validation": await validate(pdf_path=output), "tagging_result": tagged,
            "preprocessed_path": str(words), "requires_retag": False, "output_path": output,
            "structure_json": given["structure_json"],
        }

    async def no_guess(**_: Any) -> tuple[dict[str, Any], None, None, dict[Any, Any]]:
        return {"enabled": True, "attempted": False, "applied": False}, None, None, {}

    monkeypatch.setattr(orchestrator, "validate_pdf", validate)
    monkeypatch.setattr(orchestrator, "_attempt_font_lane", repair)
    monkeypatch.setattr(orchestrator, "_attempt_auto_llm_font_map", no_guess)
    job = await finished.run(source, plan)

    assert tried
    # Reading the pages' text again would replace the words the models checked.
    assert not {"ocr_redo", "ocr_force"} & set(tried)
    assert screen_reader_text(Path(job.output_path)).strip() == "The office opens on Tuesday."
    assert json.loads(job.validation_json)["compliant"] is kept
    # Either way it is held for the problem the models left open.
    assert job.status == "manual_remediation"
    assert any("The day is wrong." in problem for problem in await finished.problems())


async def test_a_guessed_character_is_kept_only_if_the_document_sounds_as_reviewed(
    finished: _Finished, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _pdf(finished.settings.upload_dir / "job.pdf", [[("Room 4 is open.", 12, 700)]])

    async def guess(*, output_pdf: Path, **_: Any) -> tuple[Any, ...]:
        words = _pdf(finished.folder / "words.pdf", [[("Room 9 is open.", 12, 700)]])
        guessed = finished.folder / "guessed.pdf"
        await orchestrator.tag_pdf(
            input_path=words, output_path=guessed,
            structure_json=_structure([_element("paragraph", "Room 9 is open.", 700)]),
        )
        return {"enabled": True, "attempted": True, "applied": True}, ValidationResult(True, [], {}), guessed, {}

    monkeypatch.setattr(orchestrator, "_attempt_auto_llm_font_map", guess)
    job = await finished.run(source, _reviewed(_structure([_element("paragraph", "Room 4 is open.", 700)])))

    assert screen_reader_text(Path(job.output_path)).strip() == "Room 4 is open."


async def test_a_change_by_a_person_starts_from_the_file_that_was_reviewed(finished: _Finished) -> None:
    # The upload's font says "f" for its "fi"; the models worked on a repaired copy.
    _pdf(finished.settings.upload_dir / "job.pdf", [[("The frst offce", 12, 700)]])
    job_dir = file_storage.create_job_dir("job")
    repaired = _pdf(job_dir / "readable.pdf", [[("The first office", 12, 700)]])
    box = {"l": 78.0, "b": 298.0, "r": 172.0, "t": 392.0}
    with pikepdf.open(repaired, allow_overwriting_input=True) as pdf:
        pdf.pages[0].contents_add(b"q 1 0 0 rg 80 300 90 90 re f Q")
        pdf.save(repaired)
    async with finished.maker() as db:
        db.add(AltTextEntry(job_id="job", figure_index=0, image_path="", generated_text="A square", status="approved"))
        await db.commit()
    plan = _reviewed(_structure([
        _element("paragraph", "The first office", 700),
        {"type": "figure", "text": "", "page": 0, "bbox": box, "figure_index": 0},
    ]))
    before = await finished.run(repaired, plan)
    assert "The first office" in screen_reader_text(Path(before.output_path))

    async with finished.maker() as db:
        entry = (await db.execute(select(AltTextEntry))).scalar_one()
        entry.edited_text = "A red square"
        await db.commit()
    after = await finished.run()

    heard = screen_reader_page_markdown(Path(after.output_path))[0][0]
    assert "The first office" in heard and "A red square" in heard
