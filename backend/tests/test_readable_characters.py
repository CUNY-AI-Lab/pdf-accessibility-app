"""Characters a voice can say, for glyphs the file names none for, before the
models read it. What the file can already say stays as it is."""

from pathlib import Path
from typing import Any

import pikepdf
import pypdfium2 as pdfium
import pytest

from app.pipeline.fonts.encoding import _parse_tounicode_map
from app.pipeline.fonts.resources import _iter_pdf_fonts
from app.pipeline.fonts.symbols import symbols_from_private_codes
from app.pipeline.fonts.tounicode import with_readable_characters
from app.services.model_led_plan import EVERY, RemediationPlan
from tests.test_model_led_remediation import _compiled, _element, _structure

SENTENCE = "for x > y when z > y, take x."


def _pdf(path: Path, text: str, told: dict[int, str], glyphs: dict[int, str]) -> Path:
    """One line whose font names its glyphs, and says what some of them stand for."""
    pdf = pikepdf.Pdf.new()
    page = pdf.add_blank_page(page_size=(612, 792))
    entries = "".join(f"<{code:02X}> <{char.encode('utf-16-be').hex()}>\n" for code, char in told.items())
    page.Resources = pikepdf.Dictionary(
        Font=pikepdf.Dictionary(
            F1=pdf.make_indirect(
                pikepdf.Dictionary(
                    Type=pikepdf.Name.Font,
                    Subtype=pikepdf.Name.Type1,
                    BaseFont=pikepdf.Name.Invented,
                    FirstChar=0,
                    LastChar=255,
                    Widths=pikepdf.Array([550] * 256),
                    FontDescriptor=pikepdf.Dictionary(
                        Type=pikepdf.Name.FontDescriptor,
                        FontName=pikepdf.Name.Invented,
                        Flags=32,
                        FontBBox=pikepdf.Array([0, -200, 1000, 800]),
                        ItalicAngle=0,
                        Ascent=800,
                        Descent=-200,
                        CapHeight=700,
                        StemV=80,
                    ),
                    Encoding=pikepdf.Dictionary(
                        BaseEncoding=pikepdf.Name.WinAnsiEncoding,
                        Differences=pikepdf.Array(
                            [part for code, name in glyphs.items() for part in (code, pikepdf.Name(f"/{name}"))]
                        ),
                    ),
                    ToUnicode=pdf.make_stream(
                        b"1 begincodespacerange <00> <FF> endcodespacerange\n"
                        + f"{len(told)} beginbfchar\n{entries}endbfchar".encode()
                    ),
                )
            )
        )
    )
    page.Contents = pdf.make_stream(f"BT /F1 12 Tf 72 600 Td <{text.encode('latin-1').hex()}> Tj ET".encode())
    pdf.save(path)
    return path


def _told(path: Path) -> dict[int, str]:
    with pikepdf.open(path) as pdf:
        return _parse_tounicode_map(pdf.pages[0].Resources.Font.F1.ToUnicode)


async def test_a_letter_of_mathematics_said_twice_is_said_once(tmp_path: Path) -> None:
    """As Word's equations come out of Acrobat. Two letters drawn as one stay two."""
    told = {1: "\U0001d466\U0001d466", 2: "ff", 3: "\U0001d465", 4: "="}
    pdf = pikepdf.Pdf.new()
    page = pdf.add_blank_page(page_size=(612, 792))
    entries = "".join(f"<{code:04X}> <{char.encode('utf-16-be').hex()}>\n" for code, char in told.items())
    letters = pikepdf.Dictionary(
        Type=pikepdf.Name.Font, Subtype=pikepdf.Name.CIDFontType2, BaseFont=pikepdf.Name.CambriaMath, DW=600,
        CIDSystemInfo=pikepdf.Dictionary(Registry=b"Adobe", Ordering=b"Identity", Supplement=0),
        FontDescriptor=pikepdf.Dictionary(Type=pikepdf.Name.FontDescriptor, FontName=pikepdf.Name.CambriaMath, Flags=4),
    )
    page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=pdf.make_indirect(pikepdf.Dictionary(
        Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type0, BaseFont=pikepdf.Name.CambriaMath,
        Encoding=pikepdf.Name("/Identity-H"), DescendantFonts=pikepdf.Array([pdf.make_indirect(letters)]),
        ToUnicode=pdf.make_stream(
            f"1 begincodespacerange <0000> <FFFF> endcodespacerange\n4 beginbfchar\n{entries}endbfchar".encode()
        ),
    ))))
    page.Contents = pdf.make_stream(b"BT /F1 12 Tf 72 600 Td <0001000400030002> Tj ET")
    pdf.save(tmp_path / "in.pdf")
    made = await with_readable_characters(tmp_path / "in.pdf", tmp_path / "out.pdf")
    assert _told(made) == told | {1: "\U0001d466"}


async def test_only_what_cannot_be_said_is_filled_in(tmp_path: Path) -> None:
    letters = {ord(char): char for char in "forxyzandtke ,.>"}
    # The font calls the apostrophe something else than the file does, and the file is right.
    told = letters | {0x0F: "\x0f", 0x27: "’"}
    source = _pdf(tmp_path / "in.pdf", "for \x0f > y'", told, {0x0F: "epsilon1", 0x27: "quotesingle"})

    readable = await with_readable_characters(source, tmp_path / "out.pdf")

    assert _told(readable) == told | {0x0F: "ϵ"}
    assert _told(source) == told


async def test_letters_drawn_as_one_are_all_said(tmp_path: Path) -> None:
    told = {0x1E: "f", 0x1F: "f", **{ord(char): char for char in "rst ta"}}
    source = _pdf(tmp_path / "in.pdf", "\x1erst sta\x1f", told, {0x1E: "fi", 0x1F: "f_f"})
    repaired = await with_readable_characters(source, tmp_path / "out.pdf")
    with pdfium.PdfDocument(str(repaired)) as pdf:
        assert pdf[0].get_textpage().get_text_range() == "first staff"


async def test_a_file_whose_characters_can_all_be_said_is_used_as_it_is(tmp_path: Path) -> None:
    source = _pdf(tmp_path / "in.pdf", "xy", {ord("x"): "x", ord("y"): "y"}, {})
    assert await with_readable_characters(source, tmp_path / "out.pdf") == source


def test_a_two_byte_symbol_font_says_the_sign_and_not_the_letter_under_it() -> None:
    font = pikepdf.Dictionary(BaseFont=pikepdf.Name("/ABCDEF+Wingdings-Regular"))
    found = symbols_from_private_codes(font, {3: "\uf0a8", 4: "a"})
    assert set(found) == {3} and found[3] not in {"¨", "\uf0a8"}
    assert symbols_from_private_codes(pikepdf.Dictionary(BaseFont=pikepdf.Name.Arial), {3: "\uf0a8"}) == {}


def test_a_form_listed_among_its_own_resources_is_walked_once() -> None:
    with pikepdf.new() as pdf:
        page = pdf.add_blank_page()
        form = pdf.make_stream(b"")
        form.Subtype = pikepdf.Name.Form
        font = pdf.make_indirect(pikepdf.Dictionary(BaseFont=pikepdf.Name.Inside))
        form.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font), XObject=pikepdf.Dictionary(Again=form))
        page.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Fm=form))
        assert {str(found.BaseFont) for found in _iter_pdf_fonts(pdf)} == {"/Inside"}


def test_a_character_map_may_break_its_lines_anywhere() -> None:
    with pikepdf.new() as pdf:
        stream = pdf.make_stream(
            b"2 beginbfrange <1a> <1c>\n[<0066 0066>\n<010D> % a letter\n<00A0>]\n<41> <42>\n<0041> endbfrange"
            b" 1 beginbfchar <61>\n<0061> endbfchar"
        )
        assert _parse_tounicode_map(stream) == {26: "ff", 27: "č", 28: "\xa0", 65: "A", 66: "B", 97: "a"}


async def _with_a_character_of_no_meaning(tmp_path: Path) -> RemediationPlan:
    told = {ord(char): char for char in SENTENCE} | {0x01: "\ue001"}
    text = SENTENCE.replace("y", "\x01")
    path = _pdf(tmp_path / "in.pdf", text, told, {0x01: "g117"})
    return await _compiled(path, _structure([_element("paragraph", text.replace("\x01", "\ue001"), 600)]))


async def test_what_no_font_explains_is_a_problem_until_it_is_given_words(tmp_path: Path) -> None:
    plan = await _with_a_character_of_no_meaning(tmp_path)
    [problem] = plan.found_by_checks()
    assert (problem.page, problem.kind) == (0, "wrong_words")
    assert plan.reading(0).count("▯") == 2

    assert (await plan.handle_replace_words(0, "▯", "y", occurrence=EVERY))["ok"]
    await plan.handle_compile_and_verify()
    assert plan.reading(0).strip() == SENTENCE and not plan.found_by_checks()


@pytest.mark.parametrize(("occurrence", "says"), [(None, "is in its text 2 times"), (3, "is in its text 2 times")])
async def test_a_sign_joined_to_a_word_is_counted_too(tmp_path: Path, occurrence: int | None, says: str) -> None:
    """The second stands before a comma. Neither is changed without being named."""
    plan = await _with_a_character_of_no_meaning(tmp_path)
    answer: dict[str, Any] = await plan.handle_replace_words(0, "▯", "y", occurrence=occurrence)
    assert not answer["ok"] and says in answer["error"]


async def test_replacing_a_word_of_its_own_says_which_longer_words_it_left(tmp_path: Path) -> None:
    text = "o the cat sat on top of it"
    path = _pdf(tmp_path / "in.pdf", text, {ord(char): char for char in text}, {})
    plan = await _compiled(path, _structure([_element("paragraph", text, 600)]))
    answer = await plan.handle_replace_words(0, "o", "")
    assert answer["ok"] and "3 longer words" in answer["left"]


async def test_a_drawn_glyph_nothing_explains_is_seen_to_need_words(tmp_path: Path) -> None:
    """Not read as the letter "A" because its code is 65."""
    glyph = b"600 0 0 0 600 700 d1 0 0 400 650 re f"
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(612, 792))
    page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=pdf.make_indirect(pikepdf.Dictionary(
        Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type3, FontBBox=[0, 0, 600, 700],
        FontMatrix=[0.001, 0, 0, 0.001, 0, 0], FirstChar=65, LastChar=66, Widths=[600, 600],
        CharProcs=pikepdf.Dictionary({"/0": pdf.make_stream(glyph), "/b": pdf.make_stream(glyph)}),
        Encoding=pikepdf.Dictionary(Differences=[65, pikepdf.Name("/0"), pikepdf.Name("/b")]),
    ))))
    page.Contents = pdf.make_stream(b"BT /F1 12 Tf 72 720 Td (AB) Tj ET")
    pdf.save(tmp_path / "in.pdf")

    readable = await with_readable_characters(tmp_path / "in.pdf", tmp_path / "out.pdf")

    assert _told(readable) == {65: "\ufffd", 66: "b"}
