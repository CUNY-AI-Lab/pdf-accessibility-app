"""Document information the remediated PDF keeps, and the language it declares."""

from types import SimpleNamespace

import pikepdf
import pytest

from app.config import Settings
from app.pipeline import orchestrator
from app.pipeline.tagger import tag_pdf
from app.pipeline.tagger_normalization import APP_PRODUCER, _resolve_document_language
from app.services.candidate_state import CandidatePhase
from tests.pdf_fixtures import helvetica

DC = "http://purl.org/dc/elements/1.1/"


def _source(path, *, lang=None, xmp_packet=None):
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(612, 792))
    page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=helvetica(pdf)))
    page.Contents = pdf.make_stream(b"BT /F1 24 Tf 72 700 Td (Water Quality Report) Tj ET")
    pdf.docinfo["/Title"] = "Water Quality Report"
    pdf.docinfo["/Author"] = "Office of Sustainability\x00"  # Word leaves a NUL
    pdf.docinfo["/Subject"] = "Results of the 2025 survey"
    pdf.docinfo["/Keywords"] = "water; survey"
    pdf.docinfo["/CreationDate"] = "D:20250301090000-05'00'"
    pdf.docinfo["/Creator"] = "Microsoft Word"
    pdf.docinfo["/Producer"] = "macOS Quartz PDFContext"
    if lang:
        pdf.Root.Lang = lang
    if xmp_packet is not None:
        pdf.Root.Metadata = pdf.make_stream(xmp_packet)
    pdf.save(path)
    return path


def _metadata(path):
    with pikepdf.open(path) as pdf:
        with pdf.open_metadata(set_pikepdf_as_editor=False, update_docinfo=False) as meta:
            xmp = dict(meta)
        info = {str(k): str(v) for k, v in pdf.docinfo.items()}
        return xmp, info, str(pdf.Root.Lang)


async def test_the_authors_metadata_survives_tagging_in_xmp_and_info(tmp_path):
    output = tmp_path / "tagged.pdf"
    await tag_pdf(_source(tmp_path / "source.pdf"), output, {"elements": [], "language": "en-US"})
    xmp, info, lang = _metadata(output)

    assert xmp[f"{{{DC}}}creator"] == ["Office of Sustainability"]
    assert xmp[f"{{{DC}}}description"] == "Results of the 2025 survey"
    assert xmp["{http://ns.adobe.com/pdf/1.3/}Keywords"] == "water; survey"
    assert xmp["{http://ns.adobe.com/xap/1.0/}CreateDate"] == "2025-03-01T09:00:00-05:00"
    assert xmp["{http://ns.adobe.com/xap/1.0/}CreatorTool"] == "Microsoft Word"
    assert xmp[f"{{{DC}}}title"] == info["/Title"] == "Water Quality Report"
    assert xmp[f"{{{DC}}}language"] == {lang} == {"en-US"}
    assert xmp["{http://www.aiim.org/pdfua/ns/id/}part"] == "1"
    assert info["/Author"] == "Office of Sustainability"
    assert info["/Subject"] == "Results of the 2025 survey"
    assert info["/Keywords"] == "water; survey"
    assert info["/Creator"] == "Microsoft Word"
    assert info["/Producer"] == f"macOS Quartz PDFContext; {APP_PRODUCER}"


async def test_a_malformed_metadata_packet_is_repaired_not_dropped(tmp_path):
    packet = (
        b"<?xpacket begin='' id='W5M0MpCehiHzreSzNTczkc9d'?>"
        b"<x:xmpmeta xmlns:x='adobe:ns:meta/'><rdf:RDF xmlns:rdf='http://www.w3.org/1999/02/22-rdf-syntax-ns#'>"
        b"<rdf:Description rdf:about='' xmlns:dc='http://purl.org/dc/elements/1.1/'"
        b" xmlns:pdfaid='http://www.aiim.org/pdfa/ns/id/' pdfaid:part='2'>"
        b"<dc:rights><rdf:Alt><rdf:li xml:lang='x-default'>CC BY 4.0</rdf:li></rdf:Alt></dc:rights>"
        b"<dc:creator><rdf:Seq><rdf:li>Jane Doe"
    )
    output = tmp_path / "tagged.pdf"
    await tag_pdf(_source(tmp_path / "source.pdf", xmp_packet=packet), output, {"elements": []})
    xmp, info, _ = _metadata(output)

    assert xmp[f"{{{DC}}}rights"] == "CC BY 4.0"
    assert xmp[f"{{{DC}}}title"] == "Water Quality Report"
    assert xmp["{http://www.aiim.org/pdfua/ns/id/}part"] == "1"
    # The remediated file was not checked against PDF/A, so it does not claim it.
    assert not any(key.startswith("{http://www.aiim.org/pdfa/ns/id/}") for key in xmp)
    assert info["/Subject"] == "Results of the 2025 survey"


@pytest.mark.parametrize(
    ("structure", "source", "explicit", "expected"),
    [
        ({"language": "fr-CA", "language_evidence": {"classify_language": "en"}}, "de", None, ("fr-CA", "structure")),
        ({"language": "", "language_evidence": {"classify_language": "spa"}}, "de", None, ("es", "classify")),
        ({"language_evidence": {"ocr_languages": ["ar"]}}, "de", None, ("ar", "ocr")),
        ({"language": None}, "DA", "en", ("da", "source")),
        ({}, "", "eng", ("en", "explicit")),
        ({}, "not a tag!", None, ("en", "default")),
    ],
)
def test_language_falls_back_through_detection_ocr_and_the_source_before_english(
    structure, source, explicit, expected
):
    assert _resolve_document_language(structure, explicit, source) == expected


async def test_tagging_uses_the_sources_language_when_no_step_found_one(tmp_path):
    output = tmp_path / "tagged.pdf"
    result = await tag_pdf(_source(tmp_path / "source.pdf", lang="es-MX"), output, {"elements": []})

    assert (result.language_source, _metadata(output)[2]) == ("source", "es-MX")

    result = await tag_pdf(_source(tmp_path / "plain.pdf"), output, {"elements": []})
    assert (result.language_source, _metadata(output)[2]) == ("default", "en")


@pytest.mark.parametrize(("language_source", "advised"), [("default", True), ("structure", False)])
async def test_an_english_guess_is_an_advisory_review_task(monkeypatch, tmp_path, language_source, advised):
    monkeypatch.setattr(orchestrator, "assess_fidelity", lambda **kwargs: ({"checks": []}, []))
    candidate = SimpleNamespace(
        phase=CandidatePhase.VALIDATED,
        output_path=tmp_path / "out.pdf",
        fidelity_source_pdf=tmp_path / "in.pdf",
        structure_json={"elements": []},
        alt_entries=[],
        validation_report={"tagging": {"language_source": language_source}},
        validation=SimpleNamespace(compliant=True, raw_report={}),
    )

    await orchestrator._assess_candidate_fidelity(
        candidate,
        job=SimpleNamespace(input_path=str(tmp_path / "in.pdf"), classification="digital", ocr_language="eng"),
        settings=Settings(llm_api_key="check-only"),
        adjudicate=False,
    )

    tasks = [t for t in candidate.review_tasks if t["metadata"].get("check") == "document_language"]
    assert len(tasks) == int(advised)
    assert all(not t["blocking"] for t in tasks)
    assert candidate.fidelity_report["passed"] is True


async def test_metadata_that_cannot_be_kept_still_gets_the_title_pdf_ua_requires(tmp_path, monkeypatch):
    def unreadable(self, *args, **kwargs):
        raise RuntimeError("unconvertible metadata")

    monkeypatch.setattr(pikepdf.models.metadata.PdfMetadata, "load_from_docinfo", unreadable)
    output = tmp_path / "tagged.pdf"
    await tag_pdf(_source(tmp_path / "source.pdf"), output, {"elements": [], "language": "en"})
    xmp, info, _ = _metadata(output)

    assert xmp[f"{{{DC}}}title"] == info["/Title"] == "Water Quality Report"
    assert xmp["{http://www.aiim.org/pdfua/ns/id/}part"] == "1"


def test_author_repairs_keep_the_authors_producer(tmp_path):
    from app.pipeline.author_repairs import repair_author_pdf

    source = _source(tmp_path / "source.pdf")
    repair_author_pdf(source, tmp_path / "repaired.pdf", {"title": "Water Quality Report 2025"})

    with pikepdf.open(tmp_path / "repaired.pdf") as pdf:
        assert str(pdf.docinfo["/Producer"]) == "macOS Quartz PDFContext"
        assert str(pdf.docinfo["/Author"]).rstrip("\x00") == "Office of Sustainability"
        assert str(pdf.docinfo["/Title"]) == "Water Quality Report 2025"
        with pdf.open_metadata(set_pikepdf_as_editor=False, update_docinfo=False) as meta:
            assert meta["dc:title"] == "Water Quality Report 2025"
            assert "pikepdf" not in str(meta.get("pdf:Producer", ""))
