"""Worker protocol. Read a bounded PDF from stdin and emit one layout slice on stdout."""

import json
import resource
import sys
from contextlib import closing
from hashlib import sha256
from io import BytesIO

# Set limits before importing native parsers. The parent enforces a wall-clock timeout.
resource.setrlimit(resource.RLIMIT_AS, (2 * 1024**3, 2 * 1024**3))
resource.setrlimit(resource.RLIMIT_CPU, (15, 16))

import pypdfium2 as pdfium  # noqa: E402
from pypdf import PdfReader  # noqa: E402
from pypdf.errors import PyPdfError  # noqa: E402

from .inspect import LimitExceeded, inspect_page  # noqa: E402

MAX_BYTES = 32 * 1024 * 1024
MAX_PAGES = 32


def main() -> int:
    path, page_arg, limit_arg, offset_arg = sys.argv[1:]
    page_number, limit, offset = map(int, (page_arg, limit_arg, offset_arg))
    try:
        data = sys.stdin.buffer.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            return 3
        if b"%PDF-" not in data[:1024]:
            return 2
        with pdfium.PdfDocument(data) as document:
            if len(document) > MAX_PAGES:
                return 3
            if not 1 <= page_number <= len(document):
                return 4
            # PDFium models geometry in PDF user coordinates and ignores /UserUnit.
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
            with closing(document[page_number - 1]) as page:
                report = inspect_page(
                    page,
                    metadata.pages[page_number - 1],
                    source,
                    page_number,
                    range(offset, offset + limit),
                )
        print(json.dumps(report, allow_nan=False, separators=(",", ":")))
    except (LimitExceeded, MemoryError):
        return 3
    except (
        PyPdfError,
        pdfium.PdfiumError,
        ValueError,
        OverflowError,
        RecursionError,
        TypeError,
        IndexError,
    ):
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
