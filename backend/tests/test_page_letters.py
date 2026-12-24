"""The letters a file holds where some words are quoted."""

from pathlib import Path

import pikepdf

from app.services.page_letters import letters_at
from tests.pdf_fixtures import helvetica


def _pdf(path: Path, *lines: str, mode: int = 0) -> Path:
    """One page of lines in a text render mode (3 is invisible, as an OCR layer is)."""
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(612, 792))
    page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=helvetica(pdf)))
    drawn = (f"BT {mode} Tr /F1 12 Tf 72 {700 - 20 * i} Td ({line}) Tj ET" for i, line in enumerate(lines))
    page.Contents = pdf.make_stream("\n".join(drawn).encode())
    pdf.save(path)
    return path


def test_a_corrected_quote_finds_the_words_as_typed(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "typed.pdf", "The first week", "Repaso final and Presentationes", "The last week")
    found = letters_at(path, 0, "Presentaciones")
    assert found is not None
    assert (found.text, found.hidden) == ("Repaso final and Presentationes", False)
    # The box is around the quoted words, on the second line.
    assert found.box["l"] > 150 and 670 < found.box["b"] < found.box["t"] < 695


def test_letters_behind_a_picture_are_said_to_be_hidden(tmp_path: Path) -> None:
    found = letters_at(_pdf(tmp_path / "scan.pdf", "Repaso final", mode=3), 0, "Repaso final")
    assert found is not None and found.hidden


def test_words_the_page_does_not_have_are_not_found(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "other.pdf", "The first week of classes")
    assert letters_at(path, 0, "Quarterly budget") is None
    assert letters_at(path, 0, "") is None
