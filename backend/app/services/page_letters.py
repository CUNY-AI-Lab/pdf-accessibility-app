"""The letters a PDF holds where some words are quoted.

A model looking at a page reads past misspellings, so it can report a word
as spoken wrong when the screen reader says exactly what the author typed.
The file's own letters settle that, unless they are hidden behind a picture:
those can be a computer's reading of it, and only a close look will do.
"""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

import pypdfium2.raw as pdfium_c
from rapidfuzz import fuzz

from app.pdfium_guard import PDFIUM_LOCK
from app.pipeline.page_orientation import INVISIBLE_MODES
from app.pipeline.pdfium_text import LINE_END_HYPHEN
from app.services.pdf_inspection import inspection_pdfium

# How alike (0 to 100) a quote and the file's letters must be to be the same words.
SAME_WORDS = 75
SHORTEST_QUOTE = 3


@dataclass(frozen=True)
class Letters:
    """The lines some quoted words are on, as the file has them."""

    text: str
    hidden: bool  # drawn invisibly, as the text behind a scanned picture is
    box: dict[str, float]  # around the quoted words, in user space


def _folded(chars: list[str]) -> str:
    """Lower case, one character for each, so positions still match."""
    return "".join(low if len(low := char.lower()) == 1 else char for char in chars)


def letters_at(pdf_path: Path, page_index: int, quote: str) -> Letters | None:
    """The file's letters where the page comes closest to a quote, or None
    when nothing on the page is like it."""
    quote = " ".join(quote.split())
    with inspection_pdfium(pdf_path) as document, PDFIUM_LOCK, closing(document[page_index]) as page:
        with closing(page.get_textpage()) as text_page:
            chars = [
                chr(pdfium_c.FPDFText_GetUnicode(text_page.raw, index))
                for index in range(text_page.count_chars())
            ]
            chars = ["\n" if c == "\r" else "-" if c == LINE_END_HYPHEN else c for c in chars]
            if not SHORTEST_QUOTE <= len(quote) <= len(chars):
                return None
            found = fuzz.partial_ratio_alignment(
                _folded(list(quote)), _folded(chars), score_cutoff=SAME_WORDS
            )
            if found is None:
                return None
            drawn = [i for i in range(found.dest_start, found.dest_end) if not chars[i].isspace()]
            if not drawn:
                return None
            hidden = sum(
                bool(text_object := pdfium_c.FPDFText_GetTextObject(text_page.raw, index))
                and pdfium_c.FPDFTextObj_GetTextRenderMode(text_object) in INVISIBLE_MODES
                for index in drawn
            )
            boxes = [text_page.get_charbox(index) for index in drawn]
    page_text = "".join(chars)
    start = page_text.rfind("\n", 0, drawn[0]) + 1
    end = page_text.find("\n", drawn[-1])
    lines = page_text[start : end if end >= 0 else None].splitlines()
    text = "\n".join(line.strip() for line in lines if line.strip())
    return Letters(
        # pdfium gives UTF-16 code units; join surrogate pairs into characters.
        text=text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace"),
        hidden=hidden * 2 > len(drawn),
        box={
            "l": min(b[0] for b in boxes),
            "b": min(b[1] for b in boxes),
            "r": max(b[2] for b in boxes),
            "t": max(b[3] for b in boxes),
        },
    )
