"""Identify used Type3 text that cannot be decoded without recognizing its ink."""

import logging
from pathlib import Path

import pikepdf

from app.pipeline.fonts.encoding import (
    _parse_tounicode_map_details,
    _raw_text_bytes,
    _simple_font_unicode_map,
)

logger = logging.getLogger(__name__)

# Forced OCR rasterizes the page and replaces all of its text, and OCR of clean
# drawn letters gets about 2% of characters wrong (issue #92). A page with a
# smaller share of undecodable characters than that loses more than it gains.
# The models are told of each one left (see tounicode.with_readable_characters).
_FORCED_OCR_MIN_UNDECODABLE_SHARE = 0.02


def unmapped_type3_pages(pdf_path: Path) -> list[int]:
    """Numeric glyph names are identifiers, never evidence of Unicode digits.

    Force OCR pages where undecodable Type3 codes or forbidden ToUnicode
    values in any supported font are at least 2% of the characters shown; an
    ornament or two on a page of readable text stays for font repair. Redo
    OCR keeps these visible fonts and their spurious extraction alongside the
    new text layer. Known glyph names and existing Unicode maps remain native.
    """
    with pikepdf.open(pdf_path) as pdf:
        mappings = {}

        def shown_codes(content, resources, seen, current_font=None):
            """How many shown codes are undecodable, and how many are readable."""
            if content.objgen in seen:
                return 0, 0
            undecodable = readable = 0
            seen = seen | {content.objgen}
            fonts = resources.get("/Font", {})
            xobjects = resources.get("/XObject", {})
            stack = []
            try:
                instructions = pikepdf.parse_content_stream(content)
            except (pikepdf.PdfError, ValueError, TypeError):
                logger.debug("Could not inspect content for Type3 OCR", exc_info=True)
                return 0, 0
            for instruction in instructions:
                op, args = str(instruction.operator), instruction.operands
                if op == "q":
                    stack.append(current_font)
                elif op == "Q":
                    current_font = stack.pop() if stack else None
                elif op == "Tf" and args:
                    current_font = fonts.get(str(args[0]))
                elif op in {"Tj", "TJ", "'", '"'} and current_font is not None:
                    key = (
                        current_font.objgen if current_font.is_indirect else current_font.unparse()
                    )
                    if key not in mappings:
                        invalid_codes: set[int] = set()
                        author, _ = _parse_tounicode_map_details(
                            current_font.get("/ToUnicode"),
                            invalid_codes=invalid_codes,
                        )
                        mappings[key] = {
                            **_simple_font_unicode_map(current_font, None),
                            **author,
                        }
                        # Invalid author values are undecodable even when a
                        # base encoding or glyph name could supply a guess.
                        for code in invalid_codes:
                            mappings[key].pop(code, None)
                        mappings[key] = (mappings[key], invalid_codes)
                    decoded, invalid = mappings[key]
                    raw = _raw_text_bytes(op, args)
                    composite = current_font.get("/Subtype") == pikepdf.Name.Type0
                    if composite and str(current_font.get("/Encoding")) not in {
                        "/Identity-H",
                        "/Identity-V",
                    }:
                        continue
                    width = 2 if composite else 1
                    codes = [
                        int.from_bytes(raw[i : i + width], "big") for i in range(0, len(raw), width)
                    ]
                    type3 = current_font.get("/Subtype") == pikepdf.Name.Type3
                    for code in codes:
                        if code in invalid or (type3 and code not in decoded):
                            undecodable += 1
                        elif code in decoded:
                            readable += 1
                elif op == "Do" and args:
                    child = xobjects.get(str(args[0]))
                    if child is not None and child.get("/Subtype") == pikepdf.Name.Form:
                        bad, good = shown_codes(
                            child, child.get("/Resources", resources), seen, current_font
                        )
                        undecodable += bad
                        readable += good
            return undecodable, readable

        found = []
        for index, page in enumerate(pdf.pages):
            undecodable, readable = shown_codes(page, page.get("/Resources", {}), set())
            share = undecodable / max(undecodable + readable, 1)
            if undecodable and share >= _FORCED_OCR_MIN_UNDECODABLE_SHARE:
                found.append(index)
        return found
