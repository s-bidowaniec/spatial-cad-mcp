"""Validate the interchange, normalize raster assets, and run the system QGIS worker."""

import json
import math
import os
import re
import resource
import subprocess
import sys
import xml.etree.ElementTree as ET
from contextlib import closing
from hashlib import sha256
from io import BytesIO
from itertools import islice
from pathlib import Path

import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_raw
from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import fromstring
from jsonschema import Draft202012Validator
from PIL import Image
from pypdf.errors import PyPdfError

from mcp_cad_core.sandbox import SandboxError, WorkspaceSandbox

from .inspect import MAX_ASSETS, MAX_IMAGE_BYTES, MAX_IMAGE_PIXELS, LimitExceeded
from .pdf_source import MAX_PDF_BYTES, MissingPage, inspect_pdf

MAX_LAYOUT_BYTES = 8 * 1024**2
MAX_SOURCE_BYTES = MAX_PDF_BYTES
MAX_LAYOUT_PAGES = 32
MAX_DRAWABLE_ITEMS = 4000
MAX_PAGE_MM = 5000
MAX_PATH_COMMANDS = 20_000
MAX_LAYOUT_STYLES = 100
MAX_STYLE_CLASSES = 2000
MAX_BUNDLE_IMAGE_PIXELS = 32_000_000
QGIS_IMPORT_FAILURE = 2


class ConversionError(Exception):
    """Stable tool error code."""

    def __init__(
        self, code: str, *, qgis_exit_status: int | None = None, detail: str | None = None
    ) -> None:
        super().__init__(code)
        self.qgis_exit_status = qgis_exit_status
        self.detail = detail


def read_limited(path: Path, limit: int) -> bytes:
    """Read a file up to the supplied byte limit."""
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ConversionError("layout_limit_exceeded")
    return data


def finite_number(value: str) -> float:
    """Parse a numeric field and reject non-finite values."""
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Non-finite layout coordinate")
    return number


def pdf_layout(request: dict, path: Path) -> dict:
    """Inspect the requested PDF pages for conversion."""
    try:
        relative = path.relative_to(request["root"]).as_posix()
        if "\\" in relative or re.match(r"[A-Za-z]:", relative):
            raise ConversionError("invalid_input")
        data = read_limited(path, MAX_PDF_BYTES)
        layout = inspect_pdf(data, relative, request["pdf_page"])["layout"]
        # Apply the same JSON size and schema limits as file input.
        encoded = json.dumps(layout, allow_nan=False, separators=(",", ":"))
        if len(encoded) > MAX_LAYOUT_BYTES:
            raise ConversionError("layout_limit_exceeded")
        return json.loads(encoded)
    except MissingPage as exc:
        raise ConversionError("invalid_input") from exc
    except LimitExceeded as exc:
        raise ConversionError("layout_limit_exceeded") from exc
    except (
        PyPdfError,
        pdfium.PdfiumError,
        ValueError,
        OverflowError,
        RecursionError,
        TypeError,
        IndexError,
        OSError,
    ) as exc:
        raise ConversionError("cannot_open_pdf") from exc


def load_layout(request: dict) -> dict:
    """Load the source layout from a PDF or serialized inventory."""
    path = Path(request["source"])
    try:
        layout = (
            pdf_layout(request, path)
            if request["pdf_page"] is not None
            else json.loads(
                read_limited(path, MAX_LAYOUT_BYTES),
                parse_constant=finite_number,
                parse_float=finite_number,
            )
        )
        _validate_layout(layout, request["schema"])
    except (ValueError, RecursionError, OSError) as exc:
        raise ConversionError("invalid_layout_template") from exc
    return layout


def _validate_layout(layout: dict, schema: dict) -> None:
    if not Draft202012Validator(schema).is_valid(layout):
        raise ValueError("Schema validation failed")
    pages = layout["pages"]
    if not pages:
        raise ValueError("No pages")
    items = [item for page in pages for item in page["items"]]
    for records in (pages, items, layout["sources"], layout["assets"], layout["styles"]):
        if len({record["id"] for record in records}) != len(records):
            raise ValueError("Duplicate IDs")
    if (
        len(pages) > MAX_LAYOUT_PAGES
        or len(items) > MAX_DRAWABLE_ITEMS
        or len(layout["assets"]) > MAX_ASSETS
        or len(layout["styles"]) > MAX_LAYOUT_STYLES
        or sum(len(style["renderer"].get("classes", [])) for style in layout["styles"])
        > MAX_STYLE_CLASSES
        or any(max(page["size_mm"]) > MAX_PAGE_MM for page in pages)
        or sum(len(item.get("path", ())) for item in items) > MAX_PATH_COMMANDS
    ):
        raise ConversionError("layout_limit_exceeded")


def file_bytes(sandbox: WorkspaceSandbox, record: dict, limit: int) -> bytes:
    """Read a workspace input that matches the recorded identity."""
    path = sandbox.resolve(record["path"], must_exist=True, expect=("file",))
    data = read_limited(path, limit)
    if sha256(data).hexdigest() != record["sha256"]:
        raise ValueError("Source hash mismatch")
    return data


def embedded_image(source: bytes, asset: dict) -> Image.Image:
    """Decode an image embedded at the recorded PDF object locator."""
    locator = asset["provenance"]["locator"]
    page_index = locator["page"] - 1
    indices = locator.get("object_path") or [locator["object_index"]]
    with pdfium.PdfDocument(source) as document, closing(document[page_index]) as page:
        obj = None
        for position in indices:
            if obj is not None and obj.type != pdfium_raw.FPDF_PAGEOBJ_FORM:
                raise ValueError("Image object missing or changed")
            obj = next(islice(page.get_objects(max_depth=1, form=obj), position - 1, None), None)
            if obj is None:
                raise ValueError("Image object missing or changed")
        if isinstance(obj, pdfium.PdfImage):
            width, height = obj.get_px_size()
            length = pdfium_raw.FPDFImageObj_GetImageDataRaw(obj, None, 0)
            if width * height > MAX_IMAGE_PIXELS or length > MAX_IMAGE_BYTES:
                raise ConversionError("layout_limit_exceeded")
            # Use the same raw-stream fingerprint as the inspector before decoding pixels.
            if sha256(obj.get_data()).hexdigest() == asset["sha256"]:
                obj.set_matrix(pdfium.PdfMatrix(width, 0, 0, height, 0, 0))
                with closing(obj.get_bitmap(render=True, scale_to_original=False)) as bitmap:
                    return bitmap.to_pil().convert("RGBA")
    raise ValueError("Image object missing or changed")


def raster_image(sandbox: WorkspaceSandbox, asset: dict) -> Image.Image:
    """Read and verify a linked raster before decoding it."""
    data = file_bytes(sandbox, asset, MAX_IMAGE_BYTES)
    with Image.open(BytesIO(data), formats=["PNG", "JPEG"]) as image:
        if image.width * image.height > MAX_IMAGE_PIXELS:
            raise ConversionError("layout_limit_exceeded")
        return image.convert("RGBA")


def write_assets(
    sandbox: WorkspaceSandbox, layout: dict, bundle: Path, diagnostics: list[dict]
) -> dict:
    """Write the referenced images into the staged asset bundle."""
    wanted = {
        item["asset_id"]
        for page in layout["pages"]
        for item in page["items"]
        if item["type"] == "picture"
    }
    sources = {source["id"]: source for source in layout["sources"]}
    assets = sorted(
        (asset for asset in layout["assets"] if asset["id"] in wanted),
        key=lambda asset: asset["provenance"]["source_id"],
    )
    files = {}
    last_source = None
    pdf = b""
    total_pixels = 0
    for asset in assets:
        asset_id = asset["id"]
        try:
            if asset["hash_basis"] == "pdf_raw_image_stream":
                source_id = asset["provenance"]["source_id"]
                if source_id != last_source:
                    pdf = _source_pdf(sandbox, sources[source_id])
                    last_source = source_id
                image = embedded_image(pdf, asset)
            else:
                image = raster_image(sandbox, asset)
        except SandboxError as exc:
            if exc.code in {"path_traversal", "path_outside_workspace"}:
                raise ConversionError(exc.code) from exc
        except (
            KeyError,
            IndexError,
            ValueError,
            OSError,
            Image.DecompressionBombError,
            pdfium.PdfiumError,
        ):
            pass
        else:
            total_pixels += image.width * image.height
            if total_pixels > MAX_BUNDLE_IMAGE_PIXELS:
                raise ConversionError("layout_limit_exceeded")
            # Generate names independently of source paths and keep PNGs free of source metadata.
            path = bundle / "assets" / f"image-{len(files) + 1}.png"
            path.parent.mkdir(exist_ok=True)
            image.info.clear()
            image.save(path)
            files[asset_id] = {
                "id": asset_id,
                "path": path.relative_to(bundle).as_posix(),
                "sha256": sha256(path.read_bytes()).hexdigest(),
                "source_sha256": asset["sha256"],
            }
            continue
        diagnostics.append(
            {
                "code": "asset_unavailable",
                "message": "The source image could not be verified or decoded.",
                "target_id": asset_id,
                "provenance": asset["provenance"],
            }
        )
    return files


def _source_pdf(sandbox: WorkspaceSandbox, source: dict) -> bytes:
    if source["type"] != "pdf":
        raise ValueError("Expected PDF source")
    return file_bytes(sandbox, source, MAX_SOURCE_BYTES)


def convert(request_path: Path) -> dict:
    """Convert the requested layout and stage its output and diagnostics."""
    request = json.loads(request_path.read_text(encoding="utf-8"))
    layout = load_layout(request)
    stage = request_path.parent
    bundle = stage / "bundle"
    bundle.mkdir()
    diagnostics = list(layout["diagnostics"])
    assets = write_assets(WorkspaceSandbox(request["root"]), layout, bundle, diagnostics)
    job = stage / "qgis.json"
    job.write_text(
        json.dumps(
            {
                "pages": layout["pages"],
                "assets": assets,
                "styles": layout["styles"],
                "font_substitutions": request["font_substitutions"],
            }
        ),
        encoding="utf-8",
    )
    run_qgis("qgis_layout/build.py", job, "qgis_conversion_failed", local_imports=True)
    try:
        fromstring(read_limited(bundle / "layout.qpt", MAX_LAYOUT_BYTES), forbid_dtd=True)
    except (ET.ParseError, DefusedXmlException) as exc:
        raise ConversionError("qgis_conversion_failed") from exc
    report = json.loads((stage / "qgis-result.json").read_text(encoding="utf-8"))
    diagnostics.extend(report["diagnostics"])
    styles = report["styles"]
    manifest = {"assets": list(assets.values()), "styles": styles, "diagnostics": diagnostics}
    (bundle / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return {
        "page_count": len(layout["pages"]),
        "item_count": report["item_count"],
        "asset_count": len(assets),
        "style_count": sum(style["status"] == "written" for style in styles),
        "unsupported_style_count": sum(style["status"] == "unsupported" for style in styles),
        "diagnostic_count": len(diagnostics),
    }


def run_qgis(worker: str, job: Path, failure: str, *, local_imports: bool = False) -> None:
    """Run the requested QGIS worker and translate a failed exit."""
    executable = os.environ.get("MCP_CAD_QGIS_PYTHON", "/usr/bin/python3")
    # Keep environment and user-site isolation. The layout worker's dedicated
    # script directory supplies its helper module without shadowing stdlib names.
    isolation = ["-E", "-s"] if local_imports else ["-I"]
    result = subprocess.run(  # noqa: S603 - operator-configured executable, fixed worker argv
        [executable, *isolation, "-B", str(Path(__file__).parent / worker), str(job)],
        env={
            **os.environ,
            "QT_QPA_PLATFORM": "offscreen",
            "QGIS_CUSTOM_CONFIG_PATH": str(job.parent),
        },
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=15,
        check=False,
    )
    if result.returncode:
        code = "qgis_worker_unavailable" if result.returncode == QGIS_IMPORT_FAILURE else failure
        raise ConversionError(code, qgis_exit_status=result.returncode)


def main() -> None:
    """Run layout conversion with worker resource limits."""
    resource.setrlimit(resource.RLIMIT_AS, (3 * 1024**3, 3 * 1024**3))
    resource.setrlimit(resource.RLIMIT_CPU, (12, 14))
    try:
        report = convert(Path(sys.argv[1]))
    except ConversionError as exc:
        report = {"error": str(exc)}
        if exc.qgis_exit_status is not None:
            report["qgis_exit_status"] = exc.qgis_exit_status
    except (MemoryError, subprocess.TimeoutExpired):
        report = {"error": "layout_limit_exceeded"}
    except FileNotFoundError:
        report = {"error": "qgis_worker_unavailable"}
    except (ValueError, OSError):
        report = {"error": "qgis_conversion_failed"}
    sys.stdout.write(json.dumps(report))


if __name__ == "__main__":
    main()
