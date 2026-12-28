"""Open a PDF in docling-parse to read its words, links and outline."""

from pathlib import Path

from docling_parse.pdf_parser import (
    ContentConfig,
    ContentLevel,
    DecodeConfig,
    DoclingPdfParser,
    PdfDocument,
)


def open_pages(path: Path) -> PdfDocument:
    """Open ``path`` so that each page is read for its words and links.

    docling-parse's default also decodes every image on the page, re-encodes it
    as PNG and keeps it in the page cache for the life of the document, so
    tagging a scan held all of its image data at once. Nothing here reads
    images, shapes, lines or single characters; words are made from characters,
    so those are still computed.
    """
    return DoclingPdfParser(loglevel="fatal").load(
        str(path),
        lazy=True,
        decode_config=DecodeConfig(do_sanitization=False),
        content_config=ContentConfig(
            char_cells_content_level=ContentLevel.COMPUTE,
            line_cells_content_level=ContentLevel.SKIP,
            shapes_content_level=ContentLevel.SKIP,
            bitmaps_content_level=ContentLevel.SKIP,
            include_bitmap_bytes=False,
        ),
    )
