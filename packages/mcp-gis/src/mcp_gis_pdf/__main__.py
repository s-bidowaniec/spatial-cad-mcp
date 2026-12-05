"""Worker protocol. Read a bounded PDF from stdin and emit one layout slice on stdout."""

import json
import resource
import sys

# Set limits before importing native parsers. The parent enforces a wall-clock timeout.
resource.setrlimit(resource.RLIMIT_AS, (2 * 1024**3, 2 * 1024**3))
resource.setrlimit(resource.RLIMIT_CPU, (15, 16))

import pypdfium2 as pdfium  # noqa: E402
from pypdf.errors import PyPdfError  # noqa: E402

from .extract import extract_pdf  # noqa: E402
from .inspect import LimitExceeded  # noqa: E402
from .pdf_source import MAX_PDF_BYTES, MissingPage, inspect_pdf  # noqa: E402


def main() -> int:
    """Run paged PDF inspection and write its JSON response."""
    path, page_arg, limit_arg, offset_arg, *mode = sys.argv[1:]
    page_number, limit, offset = map(int, (page_arg, limit_arg, offset_arg))
    try:
        data = sys.stdin.buffer.read(MAX_PDF_BYTES + 1)
        window = range(offset, offset + limit)
        report = (
            extract_pdf(data, page_number, window)
            if mode == ["--extract-drawing"]
            else inspect_pdf(data, path, page_number, window)
        )
        sys.stdout.write(json.dumps(report, allow_nan=False, separators=(",", ":")) + "\n")
    except MissingPage:
        return 4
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
