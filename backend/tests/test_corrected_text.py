"""Corrected words are where readers that skip a tag's /ActualText find them."""

import asyncio
from pathlib import Path

import pikepdf
import pypdfium2
import pytest

from app.pipeline import corrected_text
from app.pipeline.corrected_text import finish_corrections, put_corrected_words_in_text
from app.pipeline.fonts import invisible
from app.pipeline.tagger import TaggingResult
from app.services.structure_text import screen_reader_page_markdown
from tests.pdf_fixtures import helvetica, rendered

UNSEEN = "3 Tr "


def _tagged(path: Path, content: str, elements: list, form: str | None = None) -> Path:
    """A page with ``content`` and elements ``(role, kids, words that correct
    it)``. A kid is a marked-content ID, ``("form", ID)`` or an element."""
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(612, 792))
    page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=helvetica(pdf)))
    picture = pdf.make_stream(
        b"\x80", Type=pikepdf.Name.XObject, Subtype=pikepdf.Name.Image, Width=1, Height=1,
        ColorSpace=pikepdf.Name.DeviceGray, BitsPerComponent=8,
    )
    page.Resources.XObject = pikepdf.Dictionary(Im=picture)
    if form is not None:
        page.Resources.XObject.Fx = pdf.make_stream(
            form.encode("cp1252"), Type=pikepdf.Name.XObject, Subtype=pikepdf.Name.Form,
            BBox=[0, 0, 612, 792], Resources=pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=helvetica(pdf))),
        )
        page.Resources.XObject.Fx.StructParents = 1
    page.Contents = pdf.make_stream(content.encode("cp1252"))
    page.obj.StructParents = 0
    parents = [pdf.make_indirect(pikepdf.Array([None] * 9)) for _ in range(2)]

    def element(role, kids, words=None):
        node = pdf.make_indirect(pikepdf.Dictionary(
            Type=pikepdf.Name.StructElem, S=pikepdf.Name(f"/{role}"), Pg=page.obj,
            K=pikepdf.Array([
                kid if isinstance(kid, int) else element(*kid) if kid[0] != "form" else pikepdf.Dictionary(
                    Type=pikepdf.Name.MCR, MCID=kid[1], Stm=page.Resources.XObject.Fx,
                ) for kid in kids
            ]),
        ))
        for kid in kids:
            if isinstance(kid, int):
                parents[0][kid] = node
            elif kid[0] == "form":
                parents[1][kid[1]] = node
        if words is not None:
            node.ActualText = pikepdf.String(words)
        return node

    pdf.Root.StructTreeRoot = pdf.make_indirect(pikepdf.Dictionary(
        Type=pikepdf.Name.StructTreeRoot, K=pikepdf.Array([element(*each) for each in elements]),
        ParentTree=pdf.make_indirect(pikepdf.Dictionary(Nums=pikepdf.Array([0, parents[0], 1, parents[1]]))),
    ))
    pdf.save(path)
    return path


def _text(path: Path) -> str:
    """The page's text as Chrome has it, which knows nothing of the tags."""
    document = pypdfium2.PdfDocument(path)
    try:
        return document[0].get_textpage().get_text_range()
    finally:
        document.close()


def _begins(path: Path, word: str) -> tuple[float, float]:
    document = pypdfium2.PdfDocument(path)
    try:
        page = document[0].get_textpage()
        left, _, _, top = page.get_charbox(page.get_text_range().index(word), loose=True)
        return left, top
    finally:
        document.close()


def _on_tags(path: Path) -> list[str]:
    with pikepdf.open(path) as pdf:
        return [
            str(each.ActualText) for each in pdf.objects
            if isinstance(each, pikepdf.Dictionary) and each.get("/Type") == "/StructElem" and "/ActualText" in each
        ]


def test_corrected_words_take_the_place_of_a_scans_unseen_ones(tmp_path):
    path = _tagged(
        tmp_path / "scan.pdf",
        f"q 612 0 0 792 0 0 cm /Im Do Q /P <</MCID 0>> BDC BT {UNSEEN}/F1 12 Tf 72 700 Td 14 TL "
        "(Tbe qnick brown) Tj T* (f0x jumps) Tj ET EMC "
        f"/P <</MCID 1>> BDC BT {UNSEEN}/F1 12 Tf 72 600 Td (Another line) Tj ET EMC",
        [("P", [0], "The quick brown fox jumps"), ("P", [1])],
    )
    before, brown = rendered(path), _begins(path, "brown")

    assert put_corrected_words_in_text(path) == 1

    assert _text(path).split() == "The quick brown fox jumps Another line".split()
    assert _on_tags(path) == []
    assert rendered(path) == before
    assert _begins(path, "brown") == pytest.approx(brown, abs=6)
    assert _begins(path, "fox")[1] < _begins(path, "brown")[1]


def test_text_in_a_form_is_corrected_there(tmp_path):
    path = _tagged(
        tmp_path / "form.pdf", "/Fx Do", [("P", [("form", 0)], "The quick fox")],
        form=f"/P <</MCID 0>> BDC BT {UNSEEN}/F1 12 Tf 72 700 Td (Tbe qnick f0x) Tj ET EMC",
    )
    assert put_corrected_words_in_text(path) == 1
    assert _text(path).split() == ["The", "quick", "fox"]
    assert _on_tags(path) == []


def test_what_is_drawn_after_a_corrected_string_does_not_move(tmp_path):
    path = _tagged(
        tmp_path / "same_line.pdf",
        f"BT {UNSEEN}/F1 12 Tf 1 Tc 72 700 Td /Span <</MCID 0>> BDC (a very 1ong beginning ) Tj EMC "
        "/Span <</MCID 1>> BDC (printed) Tj EMC 0 Tr ( seen) Tj ET",
        [("P", [("Span", [0], "a"), ("Span", [1])])],
    )
    before, printed = rendered(path), _begins(path, "printed")
    assert put_corrected_words_in_text(path) == 1
    assert _text(path).split() == ["a", "printed", "seen"]
    assert _begins(path, "printed") == pytest.approx(printed, abs=0.1)
    assert rendered(path) == before


def test_strings_that_lie_over_each_other_keep_their_order_and_spaces(tmp_path):
    path = _tagged(
        tmp_path / "over.pdf",
        f"/P <</MCID 0>> BDC BT {UNSEEN}/F1 12 Tf 72 700 Td (poulsonl in ) Tj 48 0 Td (tbe sequence) Tj ET EMC",
        [("P", [0], "poulsoni in the sequence")],
    )
    assert put_corrected_words_in_text(path) == 1
    assert _text(path).split() == ["poulsoni", "in", "the", "sequence"]


def test_words_of_any_script_can_be_written(tmp_path):
    words = "Łódź 東京 Αθήνα 𝑘𝑔"
    path = _tagged(
        tmp_path / "scripts.pdf",
        f"/P <</MCID 0>> BDC BT {UNSEEN}/F1 12 Tf 72 700 Td (Lodz ?? A0hva kg) Tj ET EMC",
        [("P", [0], words)],
    )
    assert put_corrected_words_in_text(path) == 1
    assert _text(path).split() == words.split()


def test_printed_words_stay_and_are_corrected_on_their_marked_content(tmp_path):
    path = _tagged(
        tmp_path / "printed.pdf",
        "/Span <</MCID 0>> BDC BT /F1 12 Tf 72 700 Td (x2) Tj ET EMC "
        "/Span <</MCID 1>> BDC BT /F1 12 Tf 90 700 Td (+ 1) Tj ET EMC",
        [("P", [0, 1], "x squared plus 1")],
    )
    before = rendered(path)
    assert put_corrected_words_in_text(path) == 1
    assert _text(path).split() == ["x", "squared", "plus", "1"]
    assert _on_tags(path) == ["x squared plus 1"]
    assert rendered(path) == before


def test_one_word_drawn_in_pieces_stays_one_word(tmp_path):
    path = _tagged(
        tmp_path / "pieces.pdf",
        "/Span <</MCID 0>> BDC BT /F1 12 Tf 72 700 Td (1l) Tj ET EMC "
        "/Span <</MCID 1>> BDC BT /F1 8 Tf 81.4 704 Td (tb) Tj ET EMC",
        [("P", [0, 1], "11th")],
    )
    assert put_corrected_words_in_text(path) == 1
    assert "".join(_text(path).split()) == "11th"


def test_words_are_written_over_a_picture_of_them(tmp_path):
    path = _tagged(
        tmp_path / "picture.pdf",
        "/P <</MCID 0>> BDC q 200 0 0 20 72 600 cm /Im Do Q EMC",
        [("P", [0], "Faculty Spotlight")],
    )
    before = rendered(path)
    assert put_corrected_words_in_text(path) == 1
    assert _text(path).split() == ["Faculty", "Spotlight"]
    left, top = _begins(path, "Faculty")
    assert left == pytest.approx(72, abs=2) and 600 < top < 625
    assert _on_tags(path) == []
    assert rendered(path) == before


def test_words_inside_corrected_ones_are_not_said_again(tmp_path):
    path = _tagged(
        tmp_path / "inside.pdf",
        f"BT {UNSEEN}/F1 12 Tf 72 700 Td /Span <</MCID 0>> BDC (Tbe ) Tj EMC "
        "/Span <</MCID 1>> BDC (f0x) Tj EMC ET",
        [("P", [0, ("Span", [1], "fix")], "The fox")],
    )
    assert put_corrected_words_in_text(path) == 1
    assert _text(path).split() == ["The", "fox"]
    assert _on_tags(path) == []


def _cell(path: Path) -> Path:
    """A table cell whose correction also stands for a paragraph in it, drawn
    in a form, that is left without words."""
    return _tagged(
        path,
        f"/Fx Do /TD <</MCID 0>> BDC BT {UNSEEN}/F1 12 Tf 72 700 Td (9-1O) Tj ET EMC",
        [("Table", [("TR", [("TD", [("P", [("form", 0)], "9-10"), 0], "9-10"), ("TD", [1])])])],
        form="/P <</MCID 0>> BDC 0 0 m EMC",
    )


def test_a_corrected_cell_is_heard_as_before(tmp_path):
    path = _cell(tmp_path / "cell.pdf")
    heard = screen_reader_page_markdown(path)[0]
    assert put_corrected_words_in_text(path) == 1
    assert _on_tags(path) == []
    assert screen_reader_page_markdown(path)[0] == heard
    with pikepdf.open(path) as pdf:
        tree = pdf.Root.StructTreeRoot
        cell = tree.K[0].K[0].K[0]
        parents = pikepdf.NumberTree(tree.ParentTree)
        assert [int(kid if isinstance(kid, int) else kid.MCID) for kid in cell.K] == [0, 0]
        assert parents[0][0].objgen == parents[1][0].objgen == cell.objgen


def test_a_correction_that_would_be_heard_in_other_elements_stays_on_its_tag(tmp_path, monkeypatch):
    path = _cell(tmp_path / "cell.pdf")
    monkeypatch.setattr(corrected_text, "_take_in", lambda pdf, node: None)
    before = path.read_bytes()
    assert put_corrected_words_in_text(path) == 0
    assert path.read_bytes() == before


def _columns(path: Path) -> Path:
    """A corrected line over two narrow columns, which has them read across.
    In the columns, one string is a letter of a word."""
    rows = " ".join(
        f"1 0 0 1 {x} {690 - 11 * row} Tm (Miln) Tj 21 0 Td (e) Tj" for x in (72, 500) for row in range(40)
    )
    return _tagged(
        path,
        f"BT {UNSEEN}/F1 12 Tf /H1 <</MCID 0>> BDC 1 0 0 1 72 710 Tm "
        f"(Tbe names of everyone who has g1ven to the library this year and in the years before) Tj EMC "
        f"/P <</MCID 1>> BDC {rows} EMC ET",
        [("H1", [0], "The names of everyone who has given to the library this year and in the years before"), ("P", [1])],
    )


def test_a_correction_leaves_the_words_near_it_whole(tmp_path):
    path = _columns(tmp_path / "columns.pdf")
    assert _text(path).count("Milne") == 80
    assert put_corrected_words_in_text(path) == 1
    assert _text(path).count("Milne") == 80


def test_a_correction_that_would_change_the_words_near_it_stays_on_its_tag(tmp_path, monkeypatch):
    path = _columns(tmp_path / "columns.pdf")
    # PDFium leaves text without a height out when it decides how a page is read.
    monkeypatch.setattr(invisible, "BLANK_HEIGHT", 0)
    before = path.read_bytes()
    assert put_corrected_words_in_text(path) == 0
    assert path.read_bytes() == before


def test_a_picture_keeps_what_it_is_said_to_show(tmp_path):
    path = _tagged(
        tmp_path / "figure.pdf",
        f"/Figure <</MCID 0>> BDC BT {UNSEEN}/F1 12 Tf 72 700 Td (1O 2O) Tj ET EMC",
        [("Figure", [0], "Growth by year")],
    )
    before = path.read_bytes()
    assert put_corrected_words_in_text(path) == 0
    assert path.read_bytes() == before


def test_a_correction_that_would_read_differently_stays_on_its_tag(tmp_path, monkeypatch):
    path = _tagged(
        tmp_path / "two.pdf",
        f"/P <</MCID 0>> BDC BT {UNSEEN}/F1 12 Tf 72 700 Td (0ne) Tj ET EMC "
        f"/P <</MCID 1>> BDC BT {UNSEEN}/F1 12 Tf 72 600 Td (Tw0) Tj ET EMC",
        [("P", [0], "One"), ("P", [1], "Two")],
    )
    coded = corrected_text._coded
    # A string that loses a letter on the way.
    monkeypatch.setattr(corrected_text, "_coded", lambda text, letters: coded(text.replace("One", "On"), letters))
    assert put_corrected_words_in_text(path) == 1
    assert _on_tags(path) == ["One"]
    assert _text(path).split() == ["0ne", "Two"]


def test_only_files_made_from_a_plan_are_changed(tmp_path):
    path = _tagged(
        tmp_path / "scan.pdf",
        f"/P <</MCID 0>> BDC BT {UNSEEN}/F1 12 Tf 72 700 Td (Tbe f0x) Tj ET EMC",
        [("P", [0], "The fox")],
    )
    before = path.read_bytes()
    tagging = TaggingResult(output_path=path, tags_added=1)
    asyncio.run(finish_corrections(tagging, {"elements": []}))
    assert path.read_bytes() == before and tagging.text_as_tagged is None

    asyncio.run(finish_corrections(tagging, {"elements": [], "plan_decided": True}))
    assert _text(path).split() == ["The", "fox"]
    # What the text comparison is told the tagger kept of the source's words.
    assert tagging.text_as_tagged.split() == ["tbe", "f0x"]


def test_a_file_that_cannot_be_rewritten_is_given_out_as_tagged(tmp_path, monkeypatch):
    path = _tagged(
        tmp_path / "scan.pdf",
        f"/P <</MCID 0>> BDC BT {UNSEEN}/F1 12 Tf 72 700 Td (Tbe f0x) Tj ET EMC",
        [("P", [0], "The fox")],
    )
    before = path.read_bytes()

    def fail(*_):
        raise RuntimeError("broken")

    monkeypatch.setattr(corrected_text, "_changed", fail)
    asyncio.run(finish_corrections(TaggingResult(output_path=path, tags_added=1), {"plan_decided": True}))
    assert path.read_bytes() == before
    assert [each.name for each in tmp_path.iterdir()] == ["scan.pdf"]
