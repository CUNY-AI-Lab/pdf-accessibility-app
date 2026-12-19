"""What the pipeline's structure step hands the tagger: the document language
when the text gives none, the model's title decision, and the outline review."""

from types import SimpleNamespace

import pikepdf
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import Settings
from app.models import Base, Job, JobStep
from app.pipeline import orchestrator
from app.pipeline.classify import ClassificationResult
from tests.pdf_fixtures import helvetica
from tests.test_orchestrator_release_decision import _RecordingJobManager


class _StopAfterStructureAssists(Exception):
    pass


def _source(path):
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(612, 792))
    page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=helvetica(pdf)))
    page.Contents = pdf.make_stream(b"BT /F1 24 Tf 72 700 Td (Rapport annuel) Tj ET")
    pdf.save(path)
    return path


async def _structure_after_assists(tmp_path, monkeypatch, extracted):
    """Run the pipeline through the structure step's model assists; return the
    structure they leave and the assists that were called."""
    source = _source(tmp_path / "source.pdf")
    called, seen = [], {}

    async def classify_source(path):
        return ClassificationResult(
            type="digital", confidence=1.0, pages_with_text=1, total_pages=1, detected_language="fr",
        )

    async def extract(path, *args, **kwargs):
        return SimpleNamespace(
            document_json=extracted, processed_pdf_path=None, page_count=1, figures=[], figures_count=0,
        )

    async def decide_title(*, structure_json, **kwargs):
        called.append("title")
        return {**structure_json, "title": "Rapport annuel 2025"}, {"attempted": True, "applied": True}

    async def review_outline(*, structure_json, **kwargs):
        called.append("outline")
        return {**structure_json, "author_outline_review": {"drop": [{"index": 0, "title": "Untitled"}]}}, {
            "attempted": True, "applied": True,
        }

    def stop(pdf_path, structure_json, *args, **kwargs):
        seen.update(structure_json)
        raise _StopAfterStructureAssists()

    monkeypatch.setattr(orchestrator, "classify_pdf", classify_source)
    monkeypatch.setattr(orchestrator, "extract_structure", extract)
    monkeypatch.setattr(orchestrator, "enhance_document_title_with_intelligence", decide_title)
    monkeypatch.setattr(orchestrator, "review_author_outline_with_intelligence", review_outline)
    monkeypatch.setattr(orchestrator, "ensure_figure_images", stop)
    monkeypatch.setattr(orchestrator, "create_job_dir", lambda _: tmp_path)
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as db:
        db.add(Job(
            id="job", input_path=str(source), filename="source.pdf", original_filename="source.pdf",
            owner_session_hash="owner", status="queued",
        ))
        for step in ("classify", "ocr", "structure", "alt_text", "tagging", "validation", "fidelity"):
            db.add(JobStep(job_id="job", step_name=step))
        await db.commit()
    await orchestrator._run_pipeline(
        "job", maker, Settings(llm_api_key="check-only", assist_toc_with_llm=False), _RecordingJobManager()
    )
    await engine.dispose()
    return seen, called


def _extracted(*, language=None, title_clear=False):
    structure = {
        "elements": [{"type": "paragraph", "page": 0, "text": "Rapport annuel",
                      "bbox": {"l": 72, "b": 690, "r": 300, "t": 720}}],
        "title": "Rapport annuel",
        "title_evidence": {"title": "Rapport annuel", "source": "first_page", "clear": title_clear},
    }
    if language:
        structure["language"] = language
    return structure


async def test_the_model_decides_an_unsettled_title_and_tagging_is_told_so(tmp_path, monkeypatch):
    structure, called = await _structure_after_assists(tmp_path, monkeypatch, _extracted())

    assert "title" in called
    assert structure["title"] == "Rapport annuel 2025"
    assert structure["title_evidence"]["source"] == "model" and structure["title_evidence"]["clear"]


async def test_a_settled_title_skips_the_model(tmp_path, monkeypatch):
    structure, called = await _structure_after_assists(tmp_path, monkeypatch, _extracted(title_clear=True))

    assert "title" not in called
    assert structure["title"] == "Rapport annuel"


@pytest.mark.parametrize(("extracted_language", "language"), [(None, "fr"), ("de", "de")])
async def test_the_classify_steps_language_fills_in_only_when_the_text_gives_none(
    tmp_path, monkeypatch, extracted_language, language
):
    structure, _ = await _structure_after_assists(tmp_path, monkeypatch, _extracted(language=extracted_language))

    assert structure["language"] == language


async def test_the_outline_review_reaches_the_structure_the_tagger_reads(tmp_path, monkeypatch):
    structure, called = await _structure_after_assists(tmp_path, monkeypatch, _extracted())

    assert "outline" in called
    assert structure["author_outline_review"] == {"drop": [{"index": 0, "title": "Untitled"}]}
