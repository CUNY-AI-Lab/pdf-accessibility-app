"""Hebrew drawn as Chrome draws it, a word at a time from the left end of the
line, each word's letters from the left too and marked /ReversedChars."""

import pikepdf
import pytest

from app.pipeline.tagger import tag_pdf
from app.services.html_export import export_html
from app.services.structure_text import screen_reader_text
from tests.pdf_fixtures import helvetica, rendered

LINES = ["הישיבה נפתחה בשעה תשע", "בנוכחות כל החברים היום"]


def _shown(text: str) -> bytes:
    """The codes that show it from left to right."""
    return bytes(0x20 if letter == " " else 0x61 + ord(letter) - 0x5D0 for letter in reversed(text))


def _hebrew(path, *, whole_lines: bool, link: list[int] | None = None):
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(612, 792))
    font = helvetica(pdf)
    font.ToUnicode = pdf.make_stream(
        b"1 begincodespacerange\n<00> <FF>\nendcodespacerange\n"
        b"2 beginbfrange\n<20> <20> <0020>\n<61> <7B> <05D0>\nendbfrange"
    )
    page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))
    drawn = []
    for number, line in enumerate(LINES):
        for place, piece in enumerate([line] if whole_lines else line.split()[::-1]):
            drawn.append(
                b"BT /ReversedChars BMC /F1 10 Tf %d %d Td (%s) Tj EMC ET"
                % (72 + 60 * place, 700 - 14 * number, _shown(piece))
            )
    page.Contents = pdf.make_stream(b"\n".join(drawn))
    if link:
        page.Annots = pikepdf.Array([pdf.make_indirect(pikepdf.Dictionary(
            Type=pikepdf.Name.Annot, Subtype=pikepdf.Name.Link, Rect=link,
            A=pikepdf.Dictionary(S=pikepdf.Name.URI, URI=pikepdf.String("https://example.org")),
        ))])
    pdf.save(path)
    return {"elements": [{
        "type": "paragraph", "page": 0, "text": " ".join(LINES), "bbox": {"l": 70, "b": 680, "r": 320, "t": 712},
    }]}


@pytest.mark.parametrize("whole_lines", [False, True])
@pytest.mark.parametrize("link", [None, [130, 697, 160, 710]])
async def test_a_line_is_read_from_its_right_end(tmp_path, whole_lines, link):
    source, tagged = tmp_path / "source.pdf", tmp_path / "tagged.pdf"
    structure = _hebrew(source, whole_lines=whole_lines, link=link)

    await tag_pdf(source, tagged, structure, language="he")

    assert screen_reader_text(tagged) == " ".join(LINES)
    assert rendered(tagged) == rendered(source)
    within: list[str] = []
    with pikepdf.open(tagged) as pdf:
        for instruction in pikepdf.parse_content_stream(pdf.pages[0]):
            operator = str(instruction.operator)
            if operator in {"BMC", "BDC"}:
                within.append(str(instruction.operands[0]))
            elif operator == "EMC":
                within.pop()
            elif operator in {"Tj", "TJ"}:
                assert within[-1] == "/ReversedChars" and len(within) == 2
    assert not within


async def test_the_web_page_is_laid_out_from_the_right(tmp_path):
    source, tagged = tmp_path / "source.pdf", tmp_path / "tagged.pdf"
    await tag_pdf(source, tagged, _hebrew(source, whole_lines=False), language="he")

    page = export_html(tagged)

    assert page.startswith('<!doctype html>\n<html lang="he" dir="rtl">')
    assert " ".join(LINES) in page
