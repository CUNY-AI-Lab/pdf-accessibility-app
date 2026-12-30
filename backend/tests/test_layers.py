"""Content on a layer stays on it, so a reader can still show or hide it."""

import pikepdf
import pytest

from app.pipeline.tagger import tag_pdf
from app.services.structure_text import screen_reader_text
from tests.pdf_fixtures import helvetica, rendered

QUESTION, ANSWER = "What causes the tides?", "The pull of the moon."


def _show_answers(path, shown: bool):
    turned = path.with_name(f"{path.stem}-{shown}.pdf")
    with pikepdf.open(path) as pdf:
        layer = pdf.Root.OCProperties.OCGs[0]
        pdf.Root.OCProperties.D["/ON" if shown else "/OFF"] = pikepdf.Array([layer])
        pdf.save(turned)
    return rendered(turned)


@pytest.mark.parametrize(
    "answer",
    [
        b"/OC /Answers BDC 0.9 g 60 660 200 20 re f 0 g BT /F1 10 Tf 72 666 Td (%s) Tj ET EMC",
        b"BT /F1 10 Tf 72 666 Td /OC /Answers BDC (%s) Tj EMC ET",
        # A layer within the marks of an earlier tagging.
        b"/P << /MCID 7 >> BDC /OC /Answers BDC BT /F1 10 Tf 72 666 Td (%s) Tj ET EMC EMC",
    ],
)
async def test_a_layer_can_still_be_shown_and_hidden(tmp_path, answer):
    source, tagged = tmp_path / "source.pdf", tmp_path / "tagged.pdf"
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(612, 792))
    layer = pdf.make_indirect(pikepdf.Dictionary(Type=pikepdf.Name.OCG, Name=pikepdf.String("Answers")))
    pdf.Root.OCProperties = pikepdf.Dictionary(OCGs=[layer], D=pikepdf.Dictionary(Order=[layer]))
    page.Resources = pikepdf.Dictionary(
        Font=pikepdf.Dictionary(F1=helvetica(pdf)), Properties=pikepdf.Dictionary(Answers=layer)
    )
    page.Contents = pdf.make_stream(
        b"BT /F1 10 Tf 72 700 Td (%s) Tj ET " % QUESTION.encode() + answer % ANSWER.encode()
    )
    pdf.save(source)

    await tag_pdf(source, tagged, {"elements": [
        {"type": "paragraph", "page": 0, "text": text, "bbox": {"l": 70, "b": y - 4, "r": 250, "t": y + 10}}
        for text, y in ((QUESTION, 700), (ANSWER, 666))
    ]})

    assert screen_reader_text(tagged).split("\n") == [QUESTION, ANSWER]
    shown, hidden = _show_answers(tagged, True), _show_answers(tagged, False)
    assert shown == _show_answers(source, True) and hidden == _show_answers(source, False)
    assert shown != hidden
