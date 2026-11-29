"""Share read-only native PDF handles for one synchronous fidelity assessment."""

from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from pathlib import Path

import pikepdf
import pypdfium2 as pdfium

_scope: ContextVar = ContextVar("pdf_inspection", default=None)


@contextmanager
def inspection_scope():
    with ExitStack() as stack:
        token = _scope.set((stack, {}))
        try:
            yield
        finally:
            _scope.reset(token)


def _read_only(path: Path, opener):
    scope = _scope.get()
    if scope is None:
        return opener(path)
    stack, documents = scope
    key = (opener, path)
    if key not in documents:
        documents[key] = stack.enter_context(opener(path))
    return nullcontext(documents[key])


def inspection_pdf(path: Path):
    return _read_only(path, pikepdf.Pdf.open)


def inspection_pdfium(path: Path):
    return _read_only(path, pdfium.PdfDocument)
