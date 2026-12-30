"""Signed and restricted uploads: what is changed is a copy without them, and
the person can learn what it lost."""

import json
from io import BytesIO
from pathlib import Path

import pikepdf
import pytest
from pikepdf import Array, Dictionary, Name, String
from PIL import Image
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import Settings
from app.models import Base, Job, JobStep
from app.pipeline import orchestrator
from app.pipeline.classify import ClassificationResult
from app.pipeline.editable_copy import is_signed, make_editable
from app.pipeline.pdfium_text import PdfiumText
from app.pipeline.structure import StructureResult
from app.pipeline.validator import ValidationResult
from app.services.html_report import render_html_report
from app.services.pdf_preview import render_page_png_bytes
from tests.pdf_fixtures import helvetica
from tests.test_author_structure import figure_author
from tests.test_orchestrator_failure_state import _RecordingJobManager

RESTRICTED = pikepdf.Encryption(owner="owner", allow=pikepdf.Permissions(modify_other=False))


def _sign(path: Path, *, turned: int = 0, **save) -> None:
    """Add a signature that shows on the page, and a field still to be signed."""
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        page = pdf.pages[0]
        page.obj.Rotate = turned
        shown = pdf.make_stream(
            b"BT /F1 10 Tf 4 14 Td (Digitally signed by Ada Park) Tj ET",
            Type=Name.XObject, Subtype=Name.Form, BBox=[0, 0, 200, 40],
            Resources=Dictionary(Font=Dictionary(F1=helvetica(pdf))),
        )
        signature = pdf.make_indirect(
            Dictionary(Type=Name.Sig, Filter=Name("/Adobe.PPKLite"), Contents=String(b"\0" * 8))
        )
        field = dict(Type=Name.Annot, Subtype=Name.Widget, FT=Name.Sig, F=4, P=page.obj)
        signed, empty = (
            pdf.make_indirect(Dictionary(**field, T=String("Dean"), V=signature, Rect=[72, 100, 272, 140],
                                         AP=Dictionary(N=shown))),
            pdf.make_indirect(Dictionary(**field, T=String("Provost"), Rect=[300, 100, 500, 140])),
        )
        page.obj.Annots = Array([signed, empty])
        pdf.Root.AcroForm = Dictionary(Fields=Array([signed, empty]), SigFlags=3)
        pdf.Root.Perms = Dictionary(DocMDP=signature)
        pdf.save(path, **save)


def _pixels(path: Path) -> bytes:
    """The first page as Poppler draws it, form fields included."""
    with Image.open(BytesIO(render_page_png_bytes(path, 1, dpi=72))) as image:
        return image.convert("L").tobytes()


def _plain(path: Path) -> None:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(612, 792))
    page.Resources = Dictionary(Font=Dictionary(F1=helvetica(pdf)))
    # Leaves the page's space scaled, as some writers do.
    page.Contents = pdf.make_stream(b".5 0 0 .5 0 0 cm BT /F1 24 Tf 144 1400 Td (Approved) Tj ET")
    pdf.save(path)


@pytest.mark.parametrize("turned", [0, 90])
def test_a_signature_leaves_the_form_but_stays_on_the_page(tmp_path: Path, turned: int) -> None:
    source, copy = tmp_path / "source.pdf", tmp_path / "copy.pdf"
    _plain(source)
    _sign(source, turned=turned, encryption=RESTRICTED)
    assert is_signed(source)

    assert make_editable(source, copy) == ["signature", "restrictions"]

    assert not is_signed(copy)
    with pikepdf.open(copy) as pdf:
        assert not pdf.is_encrypted
        assert "/Perms" not in pdf.Root
        assert [str(field.obj.T) for field in pdf.acroform.fields] == ["Provost"]
        (left,) = pdf.pages[0].Annots
        assert left.T == "Provost"
    with PdfiumText(copy) as text:
        words = {word for word, _ in text.words(0)}
        assert {"Approved", "Park"} <= words
    # Where it was, and as it was.
    before, after = (_pixels(path) for path in (source, copy))
    assert before == after
    assert len(set(before)) > 1


def test_a_deleted_annotation_is_dropped_and_a_plain_file_left_alone(tmp_path: Path) -> None:
    source, copy = tmp_path / "source.pdf", tmp_path / "copy.pdf"
    _plain(source)
    assert make_editable(source, copy) is None
    assert not copy.exists()

    with pikepdf.open(source, allow_overwriting_input=True) as pdf:
        link = Dictionary(Type=Name.Annot, Subtype=Name.Link, Rect=[0, 0, 9, 9])
        pdf.pages[0].Annots = Array([None, pdf.make_indirect(link)])
        pdf.save(source)
    assert make_editable(source, source) == []
    with pikepdf.open(source) as pdf:
        assert [str(annotation.Subtype) for annotation in pdf.pages[0].Annots] == ["/Link"]


async def _run(tmp_path: Path, monkeypatch, source: Path, *, passes: bool, kind: str = "digital"):
    """Run a job up to structure extraction. Returns the job, what its first
    step recorded, and the file each later step was given."""
    given: dict[str, Path] = {}

    async def classify(path: Path) -> ClassificationResult:
        return ClassificationResult(type=kind, total_pages=1, detected_language="en", confidence=1, pages_with_text=1)

    async def validate(**kwargs: object) -> ValidationResult:
        return ValidationResult(compliant=passes, raw_report={})

    async def recognize(path: Path, output: Path, *args: object, **kwargs: object):
        given["ocr"] = path
        raise RuntimeError("far enough")

    async def extract(path: Path, *args: object, **kwargs: object) -> StructureResult:
        given["structure"] = path
        raise RuntimeError("far enough")

    monkeypatch.setattr(orchestrator, "classify_pdf", classify)
    monkeypatch.setattr(orchestrator, "validate_pdf", validate)
    monkeypatch.setattr(orchestrator, "assess_fidelity", lambda **kwargs: ({"checks": []}, []))
    monkeypatch.setattr(orchestrator, "run_ocr", recognize)
    # Which file goes on, before its characters are repaired.
    async def as_it_is(path: Path, _output: Path) -> Path:
        return path

    monkeypatch.setattr(orchestrator, "with_readable_characters", as_it_is)
    monkeypatch.setattr(orchestrator, "extract_structure", extract)
    monkeypatch.setattr(orchestrator, "create_job_dir", lambda _: tmp_path)
    monkeypatch.setattr(orchestrator, "get_output_path", lambda _, name: tmp_path / name)
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as db:
        db.add(Job(id="job", input_path=str(source), filename="a.pdf", original_filename="a.pdf",
                   owner_session_hash="owner", status="queued"))
        db.add(JobStep(job_id="job", step_name="classify"))
        await db.commit()
    settings = Settings(llm_api_key="check-only", upload_dir=tmp_path / "uploads")
    settings.upload_dir.mkdir()
    await orchestrator._run_pipeline("job", maker, settings, _RecordingJobManager())
    async with maker() as db:
        job = await db.get(Job, "job")
        step = await db.scalar(select(JobStep).where(JobStep.step_name == "classify"))
    await engine.dispose()
    return job, json.loads(step.result_json), given


@pytest.mark.parametrize("passes", [True, False])
async def test_a_signed_file_is_changed_only_if_it_does_not_pass_as_it_is(tmp_path, monkeypatch, passes) -> None:
    source = tmp_path / "source.pdf"
    figure_author(source)
    _sign(source)
    original = source.read_bytes()

    job, classified, given = await _run(tmp_path, monkeypatch, source, passes=passes)

    assert source.read_bytes() == original
    if passes:
        assert job.status == "complete", job.error
        assert Path(job.output_path).read_bytes() == original
        assert classified["removed_protection"] == []
    else:
        assert classified["removed_protection"] == ["signature"]
        assert not is_signed(given["structure"])
        # Later steps and reviews compare with it, too.
        assert Path(job.input_path) == given["structure"]


async def test_a_restricted_file_is_changed_from_the_start(tmp_path, monkeypatch) -> None:
    source = tmp_path / "source.pdf"
    _plain(source)
    with pikepdf.open(source, allow_overwriting_input=True) as pdf:
        pdf.save(source, encryption=RESTRICTED)

    _, classified, given = await _run(tmp_path, monkeypatch, source, passes=False)

    assert classified["removed_protection"] == ["restrictions"]
    with pikepdf.open(given["structure"]) as pdf:
        assert not pdf.is_encrypted


@pytest.mark.parametrize("kind", ["scanned", "mixed"])
async def test_a_tagged_scan_is_read_even_if_its_tags_pass(tmp_path, monkeypatch, kind) -> None:
    source = tmp_path / "source.pdf"
    figure_author(source)

    job, _, given = await _run(tmp_path, monkeypatch, source, passes=True, kind=kind)

    assert job.status != "complete"
    assert given == {"ocr": source}


def test_the_report_says_which_protection_the_result_does_not_have() -> None:
    def report(recorded: dict[str, object]) -> str:
        job = Job(
            id="job", original_filename="a.pdf", status="complete",
            steps=[JobStep(step_name="classify", result_json=json.dumps(recorded))],
        )
        return render_html_report(job, {}, [], [])

    assert "signature" in report({"removed_protection": ["signature"]})
    # A job from before this was recorded, and one that lost nothing.
    assert report({}) == report({"removed_protection": []})
