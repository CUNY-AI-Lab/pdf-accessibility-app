"""Checking an element's glyph text against its structure text, and making
text readable.

The tagger gives each element its text as /ActualText so that it reads in
one piece wherever its glyphs fall in the content stream. Docling's text for
the element straightens curly quotes and runs words together where the PDF
spaces them by position, so the tagger prefers the text pdfium extracts from
the element's own glyphs (see pdfium_text) when it accounts for Docling's.
Either text gets ligatures read as letters.
"""

from __future__ import annotations

import re
import unicodedata

from rapidfuzz.distance import Levenshtein

# Accents some PDFs (TeX's especially) draw as glyphs of their own, over the
# letter before or after, and the combining marks they stand for.
SPACING_ACCENTS = {
    "´": "́",  # acute
    "`": "̀",
    "˜": "̃",  # small tilde
    "¨": "̈",  # diaeresis
    "ˆ": "̂",  # circumflex
    "¸": "̧",  # cedilla
    "˚": "̊",  # ring above
    "ˇ": "̌",  # caron
    "¯": "\u0304",  # macron
    "˘": "\u0306",  # breve
    "˙": "\u0307",  # dot above
    "˝": "\u030b",  # double acute
    # The slash TeX draws over a relation to negate it: "not equal", "not in".
    "/": "\u0338",
    "\u0338": "\u0338",
}
# Letters TeX draws without their dot, to put an accent there.
DOTLESS = {"ı": "i", "ȷ": "j"}
# Presentation-form ligatures (ﬀ ﬁ ﬂ ﬃ ﬄ ﬅ ﬆ) read as their letters.
LIGATURES = {chr(code): unicodedata.normalize("NFKC", chr(code)) for code in range(0xFB00, 0xFB07)}
# Letters-only comparison tolerates this much difference before the glyph
# text is judged not to account for the element.
MAX_DIFFERENCE_SHARE = 0.02
MAX_DIFFERENCE_FLOOR = 2


def readable(text: str) -> str:
    """Ligatures as their letters."""
    for ligature, letters in LIGATURES.items():
        text = text.replace(ligature, letters)
    return unicodedata.normalize("NFC", text)


def reads_right_to_left(text: str) -> bool:
    return any(unicodedata.bidirectional(character) in {"R", "AL"} for character in text)


def accented(letter: str, accent: str) -> str | None:
    """The letter with this accent on it, if there is such a letter."""
    composed = unicodedata.normalize("NFC", DOTLESS.get(letter, letter) + SPACING_ACCENTS[accent])
    is_base = letter.isalpha() or SPACING_ACCENTS[accent] == "\u0338"
    return composed if is_base and len(composed) == 1 else None


def accounts_for(glyph_text: str, reference: str) -> bool:
    """Whether the glyph text holds the reference text's letters and digits,
    in order, within a small tolerance: spacing, punctuation, quote style,
    and ligatures aside, the same text."""
    ours, theirs = _letters(glyph_text), _letters(reference)
    if not ours or not theirs:
        return False
    allowed = max(MAX_DIFFERENCE_FLOOR, MAX_DIFFERENCE_SHARE * len(theirs))
    return Levenshtein.distance(ours, theirs, score_cutoff=int(allowed) + 1) <= allowed


def _letters(text: str) -> str:
    return "".join(
        char
        for char in unicodedata.normalize("NFKD", readable(text).casefold())
        if char.isalnum() and char not in SPACING_ACCENTS
    )


# A row of one mark, as the dots that lead to a page number or a line to write on.
_LEADER = re.compile(r"([^\w\s]|_)\1{2,}")


# One in an entry of a table of contents, with or without space in it. Three
# dots are an ellipsis unless they lead to the last word there is.
_ENTRY_LEADER = re.compile(r"([^\w\s]|_)(?:(?:\s*\1){3,}|(?:\s*\1){2}(?=\s*\S*$))")


def in_leaders(words: list[list[str]]) -> list[bool]:
    """Which characters of a contents entry's words lead to a page number."""
    text, starts = "", []
    for word in words:
        for letter in word:
            starts.append(len(text))
            # An ellipsis is three dots.
            text += unicodedata.normalize("NFKD", letter)
        text += " "
    leaders = [leader.span() for leader in _ENTRY_LEADER.finditer(text.rstrip())]
    return [any(start <= at < end for start, end in leaders) for at in starts]


def beside_leaders(letters: list[str]) -> list[tuple[int, int]]:
    """Where to part characters drawn with no space between them so that a
    leader and what it leads to, or from, are apart."""
    edges = {edge for leader in _LEADER.finditer("".join(letters)) for edge in leader.span()}
    starts, at = [], 0
    for i, letter in enumerate(letters):
        if not i or at in edges:
            starts.append(i)
        at += len(letter)
    return list(zip(starts, [*starts[1:], len(letters)], strict=True))
