"""Open a bounded PDF and inspect a selected page with its source metadata."""

from contextlib import closing
from hashlib import sha256
from io import BytesIO

import pypdfium2 as pdfium
from pypdf import PdfReader

from .inspect import InspectionOptions, LimitExceeded, inspect_page

MAX_PDF_BYTES = 32 * 1024 * 1024
MAX_PDF_PAGES = 32
DEFAULT_OPTIONS = InspectionOptions()


class MissingPage(Exception):
    """The requested page is absent."""


def inspect_pdf(
    data: bytes,
    path: str,
    number: int,
    window: range | None = None,
    *,
    options: InspectionOptions = DEFAULT_OPTIONS,
) -> dict:
    """Open and inspect one page of a bounded PDF input."""
    if len(data) > MAX_PDF_BYTES:
        raise LimitExceeded
    if b"%PDF-" not in data[:1024]:
        raise ValueError("Missing PDF header.")
    with pdfium.PdfDocument(data) as document:
        if len(document) > MAX_PDF_PAGES:
            raise LimitExceeded
        if not 1 <= number <= len(document):
            raise MissingPage
        metadata = PdfReader(BytesIO(data), strict=False)
        source = {
            "id": "pdf-1",
            "type": "pdf",
            "path": path,
            "sha256": sha256(data).hexdigest(),
            "adapter": {
                "name": "pypdfium2",
                "version": str(pdfium.PYPDFIUM_INFO),
                "engine_version": str(pdfium.PDFIUM_INFO),
            },
        }
        with closing(document[number - 1]) as page:
            return inspect_page(
                page, metadata.pages[number - 1], source, number, window, options=options
            )
