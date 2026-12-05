"""Extract printed PDF primitives and report ambiguities with source locators."""

import re
from contextlib import closing, suppress
from ctypes import byref, c_float, c_int, c_uint, create_string_buffer
from dataclasses import dataclass
from hashlib import sha256
from math import hypot, isfinite
from typing import NotRequired, TypeAlias, TypedDict

import pypdfium2 as pdfium
from pypdf import PageObject
from pypdfium2 import raw

from .forms import UnsupportedClip, optional_layers, rectangular_clip
from .geometry import (
    MAX_PATH_SEGMENTS,
    MM_PER_PT,
    Box,
    PageSpace,
    Segment,
    bbox,
    cells,
    extent,
    intersection,
    is_rectangle,
    path_commands,
    rectangle_commands,
    same_clip_bounds,
    straight_edges,
)
from .vector_diff import text_runs

Record: TypeAlias = dict[str, object]
MAX_OBJECTS = 2_000
MAX_FORM_DEPTH = 8
ObjectPath: TypeAlias = tuple[int, ...]
MAX_ASSETS = 64
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_IMAGE_PIXELS = 16_000_000
MAX_GRID_EDGES = 256
MAX_CELLS = 1_000
MAX_FONT_WEIGHT = 1_000
INK_THRESHOLD = 250
LINE_COMMANDS = 2
STROKE_SCALE_TOLERANCE = 1e-5
MAX_SWATCH_MM = 20
MAX_TEXT_BYTES = 2_048
MAX_FONT_NAME_BYTES_WITH_NUL = 301
MAX_OMITTED_DIAGNOSTICS = 50
MAX_DRAWING_PATH_SEGMENTS = 1_024


@dataclass(frozen=True)
class InspectionOptions:
    """Controls for pixel measurements and text geometry in a page inventory."""

    measure_ink: bool = True
    include_text_quads: bool = False
    drawing_only: bool = False


@dataclass(frozen=True)
class _Form:
    object: pdfium.PdfObject
    index: ObjectPath
    transform: pdfium.PdfMatrix
    clip: Box
    roles: tuple[str, ...]


class Locator(TypedDict):
    """Location of an observation within a page and its nested objects."""

    page: int
    object_index: NotRequired[int]
    object_path: NotRequired[ObjectPath]


class Provenance(TypedDict):
    """Source and observation details attached to a layout item."""

    source_id: str
    locator: Locator
    status: str


class Diagnostic(TypedDict):
    """Diagnostic associated with an inspected item."""

    code: str
    message: str
    provenance: Provenance
    target_id: str


class LimitExceeded(Exception):
    """The PDF exceeds a document, page, or extraction budget."""


def font_traits(font, name: str) -> Record:
    """Read PDF font traits used to approximate the original typography."""
    weight = raw.FPDFFont_GetWeight(font)
    style = re.split(r"[-,]", name.partition("+")[2] or name, maxsplit=1)[-1].casefold()
    # Standard Type 1 and some embedded fonts have no usable descriptor weight.
    if not 1 <= weight <= MAX_FONT_WEIGHT:
        weight = 400
        for words, value in (
            (("black", "heavy"), 900),
            (("extrabold", "ultrabold"), 800),
            (("semibold", "demibold", "demi"), 600),
            (("bold",), 700),
            (("extralight", "ultralight"), 200),
            (("light",), 300),
            (("thin",), 100),
            (("medium",), 500),
        ):
            if any(word in style for word in words):
                weight = value
                break
    flags = raw.FPDFFont_GetFlags(font)
    return {
        "weight": weight,
        "italic": (flags > 0 and bool(flags & 64)) or "italic" in style or "oblique" in style,
    }


def color(obj: pdfium.PdfObject, *, fill: bool) -> Record | None:
    """Read a PDF object fill or stroke color."""
    getter = raw.FPDFPageObj_GetFillColor if fill else raw.FPDFPageObj_GetStrokeColor
    r, g, b, a = c_uint(), c_uint(), c_uint(), c_uint()
    if not getter(obj, byref(r), byref(g), byref(b), byref(a)) or not a.value:
        return None
    return {
        "space": "srgb",
        "components": [channel.value / 255 for channel in (r, g, b)],
        "alpha": a.value / 255,
    }


def ink_fraction(page: pdfium.PdfPage) -> float:
    """Estimate the page fraction occupied by nonwhite pixels."""
    with closing(
        page.render(scale=1024 / max(page.get_size()), grayscale=True, draw_annots=False)
    ) as bitmap:
        pixels = memoryview(bitmap.buffer).cast("B")
        ink = sum(
            sum(
                value < INK_THRESHOLD
                for value in pixels[y * bitmap.stride : y * bitmap.stride + bitmap.width]
            )
            for y in range(bitmap.height)
        )
        return ink / (bitmap.width * bitmap.height)


class PageInspection:
    """Collect records for one PDF page in paint order."""

    def __init__(self, number: int, space: PageSpace, *, drawing_only: bool = False) -> None:
        self.number = number
        self.id = f"page-{number}"
        self.space = space
        self.paper = space.bounds(space.crop)
        self.items: list[Record] = []
        self.assets: list[Record] = []
        self.diagnostics: list[Diagnostic] = []
        self.edges: list[Segment] = []
        self.object_count = 0
        self.drawing_only = drawing_only

    def item_id(self, index: ObjectPath) -> str:
        """Build an item identifier from its page and object path."""
        return f"{self.id}-obj-{'-'.join(map(str, index))}"

    def provenance(self, index: ObjectPath | None, status: str = "observed") -> Provenance:
        """Build provenance for a page or nested PDF object."""
        locator: Locator = {"page": self.number}
        if index is not None:
            locator["object_index"] = index[0]
            if len(index) > 1:
                locator["object_path"] = index
        return {"source_id": "pdf-1", "locator": locator, "status": status}

    def diagnostic(self, code: str, message: str, provenance: Provenance, target: str) -> None:
        """Append a diagnostic associated with an inspected target."""
        self.diagnostics.append(
            {"code": code, "message": message, "provenance": provenance, "target_id": target}
        )

    def unsupported(self, index: ObjectPath, code: str, message: str) -> None:
        """Record why a PDF object cannot be represented."""
        self.diagnostic(code, message, self.provenance(index, "unsupported"), self.item_id(index))

    def item(self, item_id: str, kind: str, box: Box, provenance: Provenance) -> Record:
        """Build a layout item with its page coordinates and provenance."""
        return {
            "id": item_id,
            "type": kind,
            "box_mm": extent(box),
            "z_order": len(self.items),
            "rotation_deg": 0,
            "anchor": "top_left",
            "provenance": provenance,
        }

    def path(
        self,
        obj: pdfium.PdfObject,
        item: Record,
        index: ObjectPath,
        matrix: pdfium.PdfMatrix,
        clip: Box,
    ) -> bool:
        """Record path geometry and paint when QGIS can represent them."""
        mode, stroke_on = c_int(), c_int()
        if not raw.FPDFPath_GetDrawMode(obj, byref(mode), byref(stroke_on)):
            self.unsupported(
                index, "unsupported_path", "PDFium could not read the path paint mode."
            )
            return False
        fill = color(obj, fill=True) if mode.value != raw.FPDF_FILLMODE_NONE else None
        stroke = color(obj, fill=False) if stroke_on.value else None
        if fill is None and stroke is None:
            return False
        max_segments = MAX_DRAWING_PATH_SEGMENTS if self.drawing_only else MAX_PATH_SEGMENTS
        commands = path_commands(obj, self.space, matrix, max_segments=max_segments)
        if not commands or not any(command["points_mm"] for command in commands):
            self.unsupported(
                index, "unsupported_path", "Path exceeds the segment limit or is invalid."
            )
            return False
        box = bbox(point for command in commands for point in command["points_mm"])
        clipped = intersection(box, clip)
        if clipped is None:
            return False
        edges = straight_edges(commands)
        matches_box = same_clip_bounds(clipped, box)
        if not matches_box and not same_clip_bounds(clipped, intersection(box, self.paper)):
            if not self._report_rectangle_clip(index, clipped, edges, fill, stroke):
                return False
            stroke = None
            commands = rectangle_commands(clipped)
            box = clipped
            edges = straight_edges(commands)
            matches_box = True
        item.update(
            type="line" if len(edges) == 1 and len(commands) == LINE_COMMANDS else "path",
            box_mm=extent(clipped),
            path=commands,
        )
        if not matches_box:
            self.unsupported(
                index, "crop_clipped_object", "Path commands extend beyond the page box."
            )
        if fill is not None:
            item["fill"] = fill
            item["fill_rule"] = (
                "even_odd" if mode.value == raw.FPDF_FILLMODE_ALTERNATE else "nonzero"
            )
        if stroke is not None:
            item["stroke"] = stroke
            self._record_stroke(
                obj, index, matrix, stroke, edges if fill is None and matches_box else ()
            )
        self._classify_rectangle(item, index, box, edges if matches_box else [])
        return True

    def _report_rectangle_clip(self, index, clipped, edges, fill, stroke) -> bool:
        if fill is None or not is_rectangle(edges) or min(extent(clipped)[2:]) <= 0:
            self.unsupported(index, "unsupported_clip", "Partly clipped path was omitted.")
            return False
        if stroke is not None:
            self.unsupported(index, "unsupported_clip_stroke", "Clipped stroke was omitted.")
        self.diagnostic(
            "rectangular_clip_applied",
            "Intersected the filled rectangle with its PDF clip.",
            self.provenance(index),
            self.item_id(index),
        )
        return True

    def _record_stroke(self, obj, index, matrix, stroke, edges) -> None:
        width = c_float()
        if raw.FPDFPageObj_GetStrokeWidth(obj, byref(width)):
            scale_x, scale_y = hypot(matrix.a, matrix.b), hypot(matrix.c, matrix.d)
            stroke["width_mm"] = width.value * scale_x * self.space.user_unit * MM_PER_PT
            if abs(scale_x - scale_y) > STROKE_SCALE_TOLERANCE:
                self.unsupported(
                    index, "nonuniform_stroke", "Stroke width uses local x-axis scale."
                )
        if raw.FPDFPageObj_GetDashCount(obj) > 0:
            self.unsupported(index, "unsupported_dash", "Dashed stroke pattern was omitted.")
        elif not self.drawing_only:
            self.edges.extend(
                edge for edge in edges if edge[0][0] == edge[1][0] or edge[0][1] == edge[1][1]
            )

    def _classify_rectangle(
        self, item: Record, index: ObjectPath, box: Box, edges: list[Segment]
    ) -> None:
        if not is_rectangle(edges):
            return
        if "fill" in item and max(extent(box)[2:]) <= MAX_SWATCH_MM:
            kind = "swatch"
        elif "fill" not in item and "stroke" in item:
            kind = "frame"
        else:
            return
        provenance = self.provenance(index, "inferred")
        item.update(type=kind, provenance=provenance)
        self.diagnostic(
            f"inferred_{kind}",
            "Rectangle classification needs review.",
            provenance,
            str(item["id"]),
        )

    def label(
        self,
        obj: pdfium.PdfTextObj,
        item: Record,
        index: ObjectPath,
        matrix: pdfium.PdfMatrix,
        parent: pdfium.PdfMatrix,
    ) -> bool:
        """Record text content, placement, and available font traits."""
        mode = raw.FPDFTextObj_GetTextRenderMode(obj)
        if mode in (raw.FPDF_TEXTRENDERMODE_INVISIBLE, raw.FPDF_TEXTRENDERMODE_CLIP):
            if mode == raw.FPDF_TEXTRENDERMODE_CLIP:
                self.unsupported(index, "unsupported_clip", "Text clipping operation was omitted.")
            return False
        if mode >= raw.FPDF_TEXTRENDERMODE_FILL_CLIP:
            self.unsupported(index, "unsupported_clip", "Text clipping operation was omitted.")
        text_bytes = raw.FPDFTextObj_GetText(obj, obj.textpage, None, 0)
        if not 0 < text_bytes <= MAX_TEXT_BYTES:
            self.unsupported(
                index, "unsupported_text", "Text is unreadable or exceeds the run limit."
            )
            return False
        literal = obj.extract()
        if not literal:
            # PDFium can omit a space-only object from the text page.
            if any(item["box_mm"][2:]):
                return False
            literal = " "
            item["_space_only"] = True
        text: Record = {"literal": literal, "baseline_mm": self.space.point(matrix.e, matrix.f)}
        self._set_text_font(obj, index, matrix, text)
        item.update(
            type="label",
            text=text,
            anchor="baseline_start",
            rotation_deg=self.space.rotation_of(matrix),
        )
        if literal.strip():
            with suppress(pdfium.PdfiumError):
                item["_text_quad_mm"] = [
                    self.space.point(*parent.on_point(*point)) for point in obj.get_quad_points()
                ]
        self._set_text_paint(obj, item, mode)
        return "fill" in item or "stroke" in item

    def _set_text_font(self, obj, index, matrix, text) -> None:
        font = raw.FPDFTextObj_GetFont(obj)
        font_length = raw.FPDFFont_GetBaseFontName(font, None, 0) if font else 0
        size = c_float()
        # PDFium counts the trailing NUL even when there is no base font name.
        if 1 < font_length <= MAX_FONT_NAME_BYTES_WITH_NUL:
            name = create_string_buffer(font_length)
            if raw.FPDFFont_GetBaseFontName(font, name, font_length):
                text["font"] = name.value.decode("utf-8", errors="replace")
                text.update(font_traits(font, text["font"]))
        if raw.FPDFTextObj_GetFontSize(obj, byref(size)):
            text["size_pt"] = size.value * hypot(matrix.c, matrix.d) * self.space.user_unit
        if "font" not in text or "size_pt" not in text:
            self.unsupported(index, "unsupported_font", "Source font name or size is unavailable.")

    @staticmethod
    def _set_text_paint(obj, item, mode) -> None:
        for key, modes in (
            ("fill", (0, 2, 4, 6)),
            ("stroke", (1, 2, 5, 6)),
        ):
            if mode in modes:
                paint = color(obj, fill=key == "fill")
                if paint is not None:
                    item[key] = paint

    def picture(
        self, obj: pdfium.PdfImage, item: Record, index: ObjectPath, matrix: pdfium.PdfMatrix
    ) -> bool:
        """Record an image reference when its dimensions and clip are supported."""
        width, height = obj.get_px_size()
        length = raw.FPDFImageObj_GetImageDataRaw(obj, None, 0)
        if len(self.assets) >= MAX_ASSETS or length > MAX_IMAGE_BYTES:
            raise LimitExceeded
        if width * height > MAX_IMAGE_PIXELS:
            raise LimitExceeded
        if not length or not width or not height:
            self.unsupported(index, "unsupported_image", "Embedded image stream is unavailable.")
            return False
        asset_id = f"{item['id']}-asset"
        self.assets.append(
            {
                "id": asset_id,
                "type": "embedded_image",
                "sha256": sha256(obj.get_data()).hexdigest(),
                "hash_basis": "pdf_raw_image_stream",
                "size_px": [width, height],
                "provenance": self.provenance(index),
            }
        )
        item.update(type="picture", asset_id=asset_id, rotation_deg=self.space.rotation_of(matrix))
        return True

    def objects(
        self,
        page: pdfium.PdfPage,
        text,
        form: _Form | None = None,
    ) -> None:
        """Visit the bounded sequence of page or form objects."""
        prefix = () if form is None else form.index
        clip = self.paper if form is None else form.clip
        parent = pdfium.PdfMatrix() if form is None else form.transform
        roles = () if form is None else form.roles
        for position, obj in enumerate(
            page.get_objects(
                form=None if form is None else form.object,
                level=len(prefix),
                max_depth=1,
                textpage=text,
            ),
            1,
        ):
            index = (*prefix, position)
            self.object_count += 1
            if self.object_count > MAX_OBJECTS:
                raise LimitExceeded
            try:
                active = c_int(1)
                if raw.FPDFPageObj_GetIsActive(obj, byref(active)) and not active.value:
                    continue
                object_clip = rectangular_clip(obj, self.space, parent, clip)
                if object_clip is None:
                    continue
                matrix = obj.get_matrix().multiply(parent)
                object_roles = tuple(dict.fromkeys((*roles, *optional_layers(obj))))
                if obj.type == raw.FPDF_PAGEOBJ_FORM:
                    if len(index) >= MAX_FORM_DEPTH:
                        self.unsupported(
                            index, "unsupported_form_depth", "Nested form was omitted."
                        )
                    else:
                        self.objects(
                            page, text, _Form(obj, index, matrix, object_clip, object_roles)
                        )
                else:
                    self.observe(obj, index, matrix, parent, object_clip, object_roles)
            except UnsupportedClip:
                self.unsupported(index, "unsupported_clip", "Nonrectangular PDF clip was omitted.")
            except pdfium.PdfiumError:
                self.unsupported(index, "unreadable_object", "PDFium could not inspect the object.")

    def observe(self, obj, index, matrix, parent, clip, roles) -> None:
        """Classify an object and record the result or a diagnostic."""
        if self.drawing_only and isinstance(obj, pdfium.PdfImage):
            self.unsupported(index, "unsupported_image", "Raster image was omitted.")
            return
        left, bottom, right, top = obj.get_bounds()
        box = bbox(
            self.space.point(*parent.on_point(x, y))
            for x, y in (
                (left, bottom),
                (left, top),
                (right, bottom),
                (right, top),
            )
        )
        clipped = intersection(box, clip)
        if clipped is None:
            return
        item = self.item(self.item_id(index), "path", clipped, self.provenance(index))
        if roles:
            item["layer_roles"] = [
                name
                if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name)
                else "ocg-" + sha256(name.encode()).hexdigest()[:16]
                for name in roles
            ]
            item["evidence"] = [
                {
                    "property": "pdf_optional_content_names",
                    "value": roles,
                    "provenance": self.provenance(index),
                }
            ]
        if obj.type != raw.FPDF_PAGEOBJ_PATH and not same_clip_bounds(clipped, box):
            if not same_clip_bounds(clipped, intersection(box, self.paper)):
                self.unsupported(index, "unsupported_clip", "Partly clipped object was omitted.")
                return
            self.unsupported(index, "crop_clipped_object", "Object is partly outside the page box.")
        if isinstance(obj, pdfium.PdfTextObj):
            accepted = self.label(obj, item, index, matrix, parent)
        elif isinstance(obj, pdfium.PdfImage):
            accepted = self.picture(obj, item, index, matrix)
        elif obj.type == raw.FPDF_PAGEOBJ_PATH:
            accepted = self.path(obj, item, index, matrix, clip)
        else:
            kind = "shading" if obj.type == raw.FPDF_PAGEOBJ_SHADING else "unknown"
            self.unsupported(index, f"unsupported_{kind}", f"PDF {kind} object was omitted.")
            accepted = False
        if accepted:
            self.items.append(item)

    def add_cells(self) -> None:
        """Add inferred rectangular cells to the page inventory."""
        if len(self.edges) > MAX_GRID_EDGES:
            self.diagnostic(
                "cell_limit",
                "Too many rules to infer cells on this page.",
                self.provenance(None, "unsupported"),
                self.id,
            )
            return
        boxes = cells(self.edges)
        if len(boxes) > MAX_CELLS:
            raise LimitExceeded
        for index, box in enumerate(boxes, 1):
            item_id = f"{self.id}-cell-{index}"
            provenance = self.provenance(None, "inferred")
            self.items.append(self.item(item_id, "cell", box, provenance))
            self.diagnostic(
                "inferred_cell",
                "Cell was inferred from intersecting stroked rules.",
                provenance,
                item_id,
            )

    def finish(self, page: pdfium.PdfPage) -> None:
        """Complete the inventory and report skipped annotations."""
        if not self.drawing_only:
            self.add_cells()
        if raw.FPDFPage_GetAnnotCount(page):
            self.diagnostic(
                "unsupported_annotation",
                "Interactive annotations and their actions were omitted.",
                self.provenance(None, "unsupported"),
                self.id,
            )


def inspect_page(
    page: pdfium.PdfPage,
    metadata: PageObject,
    source: Record,
    number: int,
    window: range | None,
    *,
    options: InspectionOptions = InspectionOptions(),
) -> Record:
    """Build a layout inventory for one PDF page."""
    space = PageSpace(page.get_bbox(), page.get_rotation(), float(metadata.user_unit))
    if not isfinite(space.user_unit) or space.user_unit <= 0 or min(page.get_size()) <= 0:
        raise ValueError("Invalid page size or UserUnit.")
    inspection = PageInspection(number, space, drawing_only=options.drawing_only)
    if raw.FPDFPage_CountObjects(page) > MAX_OBJECTS:
        raise LimitExceeded
    with closing(page.get_textpage()) as text:
        inspection.objects(page, text)
    if not options.include_text_quads:
        inspection.items = text_runs(inspection.items, glyphs_only=True)
        for z_order, item in enumerate(inspection.items):
            item["z_order"] = z_order
            item.pop("_text_quad_mm", None)
            item.pop("_space_only", None)
    inspection.finish(page)
    items = inspection.items if window is None else inspection.items[window.start : window.stop]
    visible_ids = {item["id"] for item in items} | {inspection.id}
    merged_targets = {key: item["id"] for item in items for key in item.get("source_item_ids", ())}
    all_ids = {item["id"] for item in inspection.items}
    all_ids.update(key for item in inspection.items for key in item.get("source_item_ids", ()))
    diagnostics, omitted = [], []
    for record in inspection.diagnostics:
        target = merged_targets.get(record["target_id"], record["target_id"])
        if window is None or target in visible_ids:
            diagnostics.append({**record, "target_id": target})
        elif window.start == 0 and record["target_id"] not in all_ids:
            omitted.append(record)
    diagnostics.extend(omitted[:MAX_OMITTED_DIAGNOSTICS])
    if len(omitted) > MAX_OMITTED_DIAGNOSTICS:
        diagnostics.append(
            {
                "code": "diagnostics_truncated",
                "message": f"{len(omitted) - MAX_OMITTED_DIAGNOSTICS} diagnostics for other objects omitted.",
                "provenance": inspection.provenance(None, "unsupported"),
                "target_id": inspection.id,
            }
        )
    asset_ids = {item.get("asset_id") for item in items}
    return {
        "page_count": len(page.pdf),
        "item_count": len(inspection.items),
        "layout": {
            "schema_version": "layout-template/1",
            "sources": [source],
            "pages": [
                {
                    "id": inspection.id,
                    "size_mm": extent(inspection.paper)[2:],
                    "origin": "top_left",
                    "source_box": {
                        "source_id": "pdf-1",
                        "page": number,
                        "space": "pdf_user_space",
                        "media_box_pt": list(map(float, metadata.mediabox)),
                        "crop_box_pt": list(map(float, metadata.cropbox)),
                        "effective_box_pt": space.crop,
                        "rotation_deg": space.rotation,
                        "user_unit": space.user_unit,
                    },
                    **({"visible_ink_fraction": ink_fraction(page)} if options.measure_ink else {}),
                    "items": items,
                }
            ],
            "assets": [asset for asset in inspection.assets if asset["id"] in asset_ids],
            "styles": [],
            "diagnostics": diagnostics,
        },
    }
