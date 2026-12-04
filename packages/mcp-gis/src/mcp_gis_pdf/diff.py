"""Compare selected PDF pages on a physical grid after optionally reloading a QPT."""

import json
import math
import resource
import subprocess
import sys
from contextlib import ExitStack, closing
from hashlib import sha256
from io import BytesIO
from pathlib import Path

import pypdfium2 as pdfium
from PIL import Image, ImageChops, ImageOps
from pypdf import PdfReader
from pypdf.errors import PyPdfError
from pypdfium2 import raw

from .convert import MAX_LAYOUT_PAGES, MAX_PAGE_MM, MAX_SOURCE_BYTES, ConversionError, read_limited
from .geometry import MM_PER_PT
from .inspect import MAX_CELLS, MAX_OBJECTS, InspectionOptions, LimitExceeded, inspect_page
from .render import MAX_PIXELS, render_qpt
from .vector_diff import compare_vectors

INK_THRESHOLD = 235


def open_page(stack: ExitStack, path: Path, number: int) -> tuple:
    """Open a numbered page and retain its resources on the exit stack."""
    data = read_limited(path, MAX_SOURCE_BYTES)
    if b"%PDF-" not in data[:1024]:
        raise ConversionError("cannot_open_pdf")
    pdf = stack.enter_context(pdfium.PdfDocument(data))
    if len(pdf) > MAX_LAYOUT_PAGES:
        raise LimitExceeded
    if number > len(pdf):
        raise ConversionError("invalid_input")
    page = pdf[number - 1]
    stack.callback(page.close)
    metadata = PdfReader(BytesIO(data), strict=False).pages[number - 1]
    unit = float(metadata.user_unit)
    size = [coordinate * MM_PER_PT * unit for coordinate in page.get_size()]
    if not all(0 < bound <= MAX_PAGE_MM for bound in size):
        raise LimitExceeded
    return page, metadata, size, sha256(data).hexdigest()


def raster(page, metadata, dpi: int, size_px: tuple[int, int]) -> Image.Image:
    """Rasterize a PDF page on the comparison grid."""
    scale = dpi / 72 * float(metadata.user_unit)
    width, height = size_px
    # PDFium composes this scale with its display matrix for the CropBox and page rotation.
    matrix = raw.FS_MATRIX(scale, 0, 0, scale, 0, 0)
    clip = raw.FS_RECTF(0, 0, width, height)
    with closing(pdfium.PdfBitmap.new_native(width, height, raw.FPDFBitmap_BGRx)) as bitmap:
        bitmap.fill_rect((255, 255, 255, 255), 0, 0, width, height)
        raw.FPDF_RenderPageBitmapWithMatrix(
            bitmap, page, matrix, clip, raw.FPDF_RENDER_LIMITEDIMAGECACHE
        )
        return bitmap.to_pil().convert("RGB")


def pixel_box(box, dpi: int, size: tuple[int, int]) -> tuple[int, int, int, int]:
    """Convert a millimetre rectangle to pixel bounds on the page."""
    x, y, w, h = box
    return tuple(
        max(0, min(limit, math.ceil(mm * dpi / 25.4 - 0.5)))
        for mm, limit in zip((x, y, x + w, y + h), size * 2, strict=True)
    )


def pixel_stats(delta, ink, mask, threshold: int) -> dict:
    """Summarize pixel differences inside the supplied mask."""
    hist = delta.histogram(mask=mask)
    count = sum(hist)
    ink_hist = delta.histogram(mask=ImageChops.multiply(ink, mask))
    ink_count = sum(ink_hist)
    changed = sum(hist[threshold + 1 :])
    ink_changed = sum(ink_hist[threshold + 1 :])
    return {
        "compared_pixels": count,
        "changed_pixels": changed,
        "changed_fraction": changed / count if count else None,
        "ink_pixels": ink_count,
        "ink_changed_pixels": ink_changed,
        "ink_changed_fraction": ink_changed / ink_count if ink_count else None,
        "mean_channel_delta": sum(index * n for index, n in enumerate(hist)) / count
        if count
        else None,
    }


def channel_extreme(image, combine):
    """Combine the RGB channels using the supplied channel operation."""
    red, green, blue = image.split()
    return combine(combine(red, green), blue)


def compare_pixels(reference, candidate, job: dict, bundle: Path | None) -> dict:
    """Compare page pixels for the included regions and write an overlay."""
    dpi, threshold = job["dpi"], job["threshold"]
    delta = channel_extreme(ImageChops.difference(reference, candidate), ImageChops.lighter)
    ink = channel_extreme(ImageChops.darker(reference, candidate), ImageChops.darker)
    ink = ink.point([255 if value < INK_THRESHOLD else 0 for value in range(256)])
    mask = Image.new("L", reference.size, 255)
    for box in job["exclude_mm"]:
        mask.paste(0, pixel_box(box, dpi, reference.size))
    page = pixel_stats(delta, ink, mask, threshold)
    results = []
    for region in job["regions"]:
        box = pixel_box(region["box_mm"], dpi, reference.size)
        stats = pixel_stats(delta.crop(box), ink.crop(box), mask.crop(box), threshold)
        results.append({"id": region["id"], **stats})
    if bundle is not None:
        overlay = Image.blend(reference, candidate, 0.5)
        overlay.paste((225, 225, 225), mask=ImageOps.invert(mask))
        overlay.save(bundle / "overlay.png")
        heat = ImageOps.colorize(delta, "white", "#c00000")
        heat.paste((225, 225, 225), mask=ImageOps.invert(mask))
        heat.save(bundle / "heatmap.png")
    return {"size_px": reference.size, "page": page, "regions": results}


def inventory(page, metadata, number, digest) -> tuple[dict, list[dict]]:
    """Collect a page inventory and its vector items."""
    layout = inspect_page(
        page,
        metadata,
        {"sha256": digest},
        number,
        range(MAX_OBJECTS + MAX_CELLS),
        options=InspectionOptions(measure_ink=False, include_text_quads=True),
    )["layout"]
    (result,) = layout["pages"]
    return result, layout["diagnostics"]


def diff(request_path: Path) -> dict:
    """Compare the reference and candidate layout pages."""
    job = json.loads(request_path.read_text(encoding="utf-8"))
    dpi = job["dpi"]
    source = Path(job["candidate"])
    stage = request_path.parent
    bundle = stage / "bundle" if job["artifacts"] else None
    if bundle is not None:
        bundle.mkdir()
    qpt_info = None
    if job["is_qpt"]:
        candidate_path, qpt_info = render_qpt(source, stage, dpi)
    else:
        candidate_path = source
    with ExitStack() as stack:
        ref = open_page(stack, Path(job["reference"]), job["reference_page"])
        cand = open_page(stack, candidate_path, job["candidate_page"])
        common = [min(a, b) for a, b in zip(ref[2], cand[2], strict=True)]
        size_px = tuple(
            max(
                1,
                math.floor(
                    min(
                        page.get_size()[axis] * float(metadata.user_unit) * dpi / 72
                        for page, metadata, _, _ in (ref, cand)
                    )
                ),
            )
            for axis in (0, 1)
        )
        if math.prod(size_px) > MAX_PIXELS:
            raise LimitExceeded
        ref_page, ref_diagnostics = inventory(*ref[:2], job["reference_page"], ref[3])
        cand_page, cand_diagnostics = inventory(*cand[:2], job["candidate_page"], cand[3])
        pixel = compare_pixels(
            raster(*ref[:2], dpi, size_px),
            raster(*cand[:2], dpi, size_px),
            job,
            bundle,
        )

    def clipped(diagnostics):
        return {
            entry["target_id"] for entry in diagnostics if entry["code"] == "crop_clipped_object"
        }

    vector, details = compare_vectors(
        ref_page["items"],
        cand_page["items"],
        job["regions"],
        job["exclude_mm"],
        common,
        (clipped(ref_diagnostics), clipped(cand_diagnostics)),
    )
    vector["reference_diagnostic_count"] = len(ref_diagnostics)
    vector["candidate_diagnostic_count"] = len(cand_diagnostics)
    summary = {
        "page": {
            "reference_size_mm": ref[2],
            "candidate_size_mm": cand[2],
            "size_delta_mm": [b - a for a, b in zip(ref[2], cand[2], strict=True)],
            "common_size_mm": common,
            "reference_box": ref_page["source_box"],
            "candidate_box": cand_page["source_box"],
        },
        "dpi": dpi,
        "pixel_threshold": job["threshold"],
        "pixel": pixel,
        "vector": vector,
    }
    if bundle is not None:
        report = {
            **summary,
            "reference_sha256": ref[3],
            "candidate_sha256": cand[3],
            "qpt_render": qpt_info,
            "versions": {"pypdfium2": str(pdfium.PYPDFIUM_INFO), "pdfium": str(pdfium.PDFIUM_INFO)},
            "regions": job["regions"],
            "exclude_mm": job["exclude_mm"],
            "vector": {
                **vector,
                **details,
                "reference_diagnostics": ref_diagnostics,
                "candidate_diagnostics": cand_diagnostics,
            },
        }
        (bundle / "diff.json").write_text(json.dumps(report, allow_nan=False, indent=2) + "\n")
    return summary


def main() -> None:
    """Run page comparison with worker resource limits."""
    resource.setrlimit(resource.RLIMIT_AS, (3 * 1024**3, 3 * 1024**3))
    resource.setrlimit(resource.RLIMIT_CPU, (12, 14))
    try:
        report = diff(Path(sys.argv[1]))
    except ConversionError as exc:
        report = {"error": str(exc), "qgis_exit_status": exc.qgis_exit_status, "detail": exc.detail}
    except (LimitExceeded, MemoryError, subprocess.TimeoutExpired):
        report = {"error": "layout_limit_exceeded"}
    except FileNotFoundError:
        report = {"error": "qgis_worker_unavailable"}
    except (PyPdfError, pdfium.PdfiumError, ValueError, OverflowError, RecursionError, OSError):
        report = {"error": "cannot_open_pdf"}
    sys.stdout.write(json.dumps(report, allow_nan=False, separators=(",", ":")) + "\n")


if __name__ == "__main__":
    main()
