"""Drawings that several pages use are kept once in the finished file."""

from pathlib import Path

import pikepdf
import pytest

from app.pipeline.tagger import tag_pdf
from app.services.pdf_preview import render_page_png_bytes
from app.services.structure_text import screen_reader_text
from tests.pdf_fixtures import helvetica


def _slides(path: Path, *, words_in_background: bool) -> dict:
    pdf = pikepdf.new()
    font = helvetica(pdf)
    line = pdf.make_stream(b"0 0 m 500 0 l S", Type=pikepdf.Name.XObject, Subtype=pikepdf.Name.Form, BBox=[0, 0, 612, 9])
    words = b"BT /F1 14 Tf 72 100 Td (Spring 2027) Tj ET" if words_in_background else b""
    background = pdf.make_stream(
        b"/Line Do " + words,
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Form,
        BBox=[0, 0, 612, 792],
        Resources=pikepdf.Dictionary(XObject=pikepdf.Dictionary(Line=line), Font=pikepdf.Dictionary(F1=font)),
    )
    elements = []
    for index in range(3):
        page = pdf.add_blank_page(page_size=(612, 792))
        page.Resources = pikepdf.Dictionary(
            XObject=pikepdf.Dictionary(Bg=background), Font=pikepdf.Dictionary(F1=font)
        )
        page.Contents = pdf.make_stream(b"q /Bg Do Q BT /F1 14 Tf 72 700 Td (Slide %d) Tj ET" % (index + 1))
        elements.append({"type": "paragraph", "page": index, "text": f"Slide {index + 1}",
                         "bbox": {"l": 70, "b": 695, "r": 300, "t": 715}})
        if words_in_background:
            elements.append({"type": "paragraph", "page": index, "text": "Spring 2027",
                             "bbox": {"l": 70, "b": 95, "r": 300, "t": 115}})
    pdf.save(path)
    return {"title": "Slides", "language": "en", "elements": elements}


@pytest.mark.asyncio
@pytest.mark.parametrize("words_in_background", [False, True])
async def test_a_background_is_shared_unless_it_holds_text_to_read(tmp_path, words_in_background):
    source, output = tmp_path / "slides.pdf", tmp_path / "tagged.pdf"
    await tag_pdf(source, output, _slides(source, words_in_background=words_in_background))

    with pikepdf.open(output) as pdf:
        backgrounds = [page.Resources.XObject.Bg for page in pdf.pages]
        lines = {form.Resources.XObject.Line.objgen for form in backgrounds}
    # Content that is tagged belongs to one page only (PDF/UA-1, 7.20).
    assert len({form.objgen for form in backgrounds}) == (3 if words_in_background else 1)
    assert len(lines) == 1
    assert screen_reader_text(output).count("Spring 2027") == (3 if words_in_background else 0)
    for page in range(1, 4):
        assert render_page_png_bytes(output, page) == render_page_png_bytes(source, page)
