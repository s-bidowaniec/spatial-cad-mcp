"""Extract printed PDF primitives and report ambiguities with source locators."""

from contextlib import closing, suppress
from ctypes import byref, c_float, c_int, c_uint, create_string_buffer
from hashlib import sha256
from math import hypot, isfinite
from typing import NotRequired, TypeAlias, TypedDict

import pypdfium2 as pdfium
from pypdf import PageObject
from pypdfium2 import raw

from .geometry import (
    MM_PER_PT,
    Box,
    PageSpace,
    Segment,
    bbox,
    cells,
    extent,
    is_rectangle,
    path_commands,
    straight_edges,
)

Record: TypeAlias = dict[str, object]
MAX_OBJECTS = 2_000
MAX_ASSETS = 64
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_IMAGE_PIXELS = 16_000_000
MAX_GRID_EDGES = 256
MAX_CELLS = 1_000


class Locator(TypedDict):
    page: int
    object_index: NotRequired[int]


class Provenance(TypedDict):
    source_id: str
    locator: Locator
    status: str


class Diagnostic(TypedDict):
    code: str
    message: str
    provenance: Provenance
    target_id: str


class LimitExceeded(Exception):
    """The PDF exceeds a document, page, or extraction budget."""


def color(obj: pdfium.PdfObject, *, fill: bool) -> Record | None:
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
    with closing(
        page.render(scale=1024 / max(page.get_size()), grayscale=True, draw_annots=False)
    ) as bitmap:
        pixels = memoryview(bitmap.buffer).cast("B")
        ink = sum(
            sum(
                value < 250
                for value in pixels[y * bitmap.stride : y * bitmap.stride + bitmap.width]
            )
            for y in range(bitmap.height)
        )
        return ink / (bitmap.width * bitmap.height)


class PageInspection:
    """Collect records for one PDF page in paint order."""

    def __init__(self, number: int, space: PageSpace, *, include_text_quads: bool = False) -> None:
        self.number = number
        self.id = f"page-{number}"
        self.space = space
        self.paper = space.bounds(space.crop)
        self.items: list[Record] = []
        self.assets: list[Record] = []
        self.diagnostics: list[Diagnostic] = []
        self.edges: list[Segment] = []
        self.include_text_quads = include_text_quads

    def provenance(self, index: int | None, status: str = "observed") -> Provenance:
        locator: Locator = {"page": self.number}
        if index is not None:
            locator["object_index"] = index
        return {"source_id": "pdf-1", "locator": locator, "status": status}

    def diagnostic(self, code: str, message: str, provenance: Provenance, target: str) -> None:
        self.diagnostics.append(
            {"code": code, "message": message, "provenance": provenance, "target_id": target}
        )

    def unsupported(self, index: int, code: str, message: str) -> None:
        self.diagnostic(code, message, self.provenance(index, "unsupported"), self.id)

    def item(self, item_id: str, kind: str, box: Box, provenance: Provenance) -> Record:
        return {
            "id": item_id,
            "type": kind,
            "box_mm": extent(box),
            "z_order": len(self.items),
            "rotation_deg": 0,
            "anchor": "top_left",
            "provenance": provenance,
        }

    def path(self, obj: pdfium.PdfObject, item: Record, index: int) -> bool:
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
        commands = path_commands(obj, self.space)
        if not commands or not any(command["points_mm"] for command in commands):
            self.unsupported(
                index, "unsupported_path", "Path exceeds the segment limit or is invalid."
            )
            return False
        box = bbox(point for command in commands for point in command["points_mm"])
        clipped = self.clip(box)
        if clipped is None:
            return False
        edges = straight_edges(commands)
        item.update(
            type="line" if len(edges) == 1 and len(commands) == 2 else "path",
            box_mm=extent(clipped),
            path=commands,
        )
        if clipped != box:
            self.unsupported(
                index, "crop_clipped_object", "Path commands extend beyond the page box."
            )
        if fill is not None:
            item["fill"] = fill
            item["fill_rule"] = (
                "even_odd" if mode.value == raw.FPDF_FILLMODE_ALTERNATE else "nonzero"
            )
        if stroke is not None:
            width = c_float()
            if raw.FPDFPageObj_GetStrokeWidth(obj, byref(width)):
                matrix = obj.get_matrix()
                scale_x, scale_y = hypot(matrix.a, matrix.b), hypot(matrix.c, matrix.d)
                stroke["width_mm"] = width.value * scale_x * self.space.user_unit * MM_PER_PT
                if abs(scale_x - scale_y) > 1e-5:
                    self.unsupported(
                        index, "nonuniform_stroke", "Stroke width uses local x-axis scale."
                    )
            item["stroke"] = stroke
            if raw.FPDFPageObj_GetDashCount(obj) > 0:
                self.unsupported(index, "unsupported_dash", "Dashed stroke pattern was omitted.")
            elif fill is None and clipped == box:
                self.edges.extend(
                    edge for edge in edges if edge[0][0] == edge[1][0] or edge[0][1] == edge[1][1]
                )
        if clipped == box and is_rectangle(edges):
            width_mm, height_mm = extent(box)[2:]
            kind = "swatch" if fill is not None and max(width_mm, height_mm) <= 20 else None
            if fill is None and stroke is not None:
                kind = "frame"
            if kind:
                item.update(type=kind, provenance=self.provenance(index, "inferred"))
                target = str(item["id"])
                self.diagnostic(
                    f"inferred_{kind}",
                    "Rectangle classification needs review.",
                    self.provenance(index, "inferred"),
                    target,
                )
        return True

    def label(self, obj: pdfium.PdfTextObj, item: Record, index: int) -> bool:
        mode = raw.FPDFTextObj_GetTextRenderMode(obj)
        if mode in (raw.FPDF_TEXTRENDERMODE_INVISIBLE, raw.FPDF_TEXTRENDERMODE_CLIP):
            if mode == raw.FPDF_TEXTRENDERMODE_CLIP:
                self.unsupported(index, "unsupported_clip", "Text clipping operation was omitted.")
            return False
        if mode >= raw.FPDF_TEXTRENDERMODE_FILL_CLIP:
            self.unsupported(index, "unsupported_clip", "Text clipping operation was omitted.")
        text_bytes = raw.FPDFTextObj_GetText(obj, obj.textpage, None, 0)
        if not 0 < text_bytes <= 2048:
            self.unsupported(
                index, "unsupported_text", "Text is unreadable or exceeds the run limit."
            )
            return False
        literal = obj.extract()
        if not literal.strip():
            return False
        matrix = obj.get_matrix()
        text: Record = {"literal": literal, "baseline_mm": self.space.point(matrix.e, matrix.f)}
        font = raw.FPDFTextObj_GetFont(obj)
        font_length = raw.FPDFFont_GetBaseFontName(font, None, 0) if font else 0
        size = c_float()
        # PDFium counts the trailing NUL even when there is no base font name.
        if 1 < font_length <= 301:
            name = create_string_buffer(font_length)
            if raw.FPDFFont_GetBaseFontName(font, name, font_length):
                text["font"] = name.value.decode("utf-8", errors="replace")
        if raw.FPDFTextObj_GetFontSize(obj, byref(size)):
            text["size_pt"] = size.value * hypot(matrix.c, matrix.d) * self.space.user_unit
        if "font" not in text or "size_pt" not in text:
            self.unsupported(index, "unsupported_font", "Source font name or size is unavailable.")
        item.update(
            type="label",
            text=text,
            anchor="baseline_start",
            rotation_deg=self.space.rotation_of(matrix),
        )
        if self.include_text_quads:
            with suppress(pdfium.PdfiumError):
                item["_text_quad_mm"] = [
                    self.space.point(*point) for point in obj.get_quad_points()
                ]
        for key, modes in (
            ("fill", (0, 2, 4, 6)),
            ("stroke", (1, 2, 5, 6)),
        ):
            if mode in modes:
                paint = color(obj, fill=key == "fill")
                if paint is not None:
                    item[key] = paint
        return "fill" in item or "stroke" in item

    def picture(self, obj: pdfium.PdfImage, item: Record, index: int) -> bool:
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
        item.update(
            type="picture", asset_id=asset_id, rotation_deg=self.space.rotation_of(obj.get_matrix())
        )
        return True

    def clip(self, box: Box) -> Box | None:
        clipped: Box = (
            max(box[0], self.paper[0]),
            max(box[1], self.paper[1]),
            min(box[2], self.paper[2]),
            min(box[3], self.paper[3]),
        )
        return clipped if clipped[0] <= clipped[2] and clipped[1] <= clipped[3] else None

    def observe(self, obj: pdfium.PdfObject, index: int) -> None:
        active = c_int(1)
        if raw.FPDFPageObj_GetIsActive(obj, byref(active)) and not active.value:
            return
        box = self.space.bounds(obj.get_bounds())
        clipped = self.clip(box)
        if clipped is None:
            return
        item_id = f"{self.id}-obj-{index}"
        item = self.item(item_id, "path", clipped, self.provenance(index))
        clip_path = raw.FPDFPageObj_GetClipPath(obj)
        has_clip = bool(clip_path and raw.FPDFClipPath_CountPaths(clip_path) > 0)
        if has_clip:
            self.unsupported(index, "unsupported_clip", "Object clipping mask was omitted.")
            return
        if obj.type != raw.FPDF_PAGEOBJ_PATH and clipped != box:
            self.unsupported(index, "crop_clipped_object", "Object is partly outside the page box.")
        if isinstance(obj, pdfium.PdfTextObj):
            accepted = self.label(obj, item, index)
        elif isinstance(obj, pdfium.PdfImage):
            accepted = self.picture(obj, item, index)
        elif obj.type == raw.FPDF_PAGEOBJ_PATH:
            accepted = self.path(obj, item, index)
        else:
            kind = {raw.FPDF_PAGEOBJ_FORM: "form", raw.FPDF_PAGEOBJ_SHADING: "shading"}.get(
                obj.type, "unknown"
            )
            self.unsupported(index, f"unsupported_{kind}", f"PDF {kind} object was omitted.")
            accepted = False
        if accepted:
            self.items.append(item)

    def add_cells(self) -> None:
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


def inspect_page(
    page: pdfium.PdfPage,
    metadata: PageObject,
    source: Record,
    number: int,
    window: range,
    *,
    measure_ink: bool = True,
    include_text_quads: bool = False,
) -> Record:
    space = PageSpace(page.get_bbox(), page.get_rotation(), float(metadata.user_unit))
    if not isfinite(space.user_unit) or space.user_unit <= 0 or min(page.get_size()) <= 0:
        raise ValueError("Invalid page size or UserUnit.")
    inspection = PageInspection(number, space, include_text_quads=include_text_quads)
    if raw.FPDFPage_CountObjects(page) > MAX_OBJECTS:
        raise LimitExceeded
    with closing(page.get_textpage()) as text:
        for index, obj in enumerate(page.get_objects(max_depth=1, textpage=text), 1):
            try:
                inspection.observe(obj, index)
            except pdfium.PdfiumError:
                inspection.unsupported(
                    index, "unreadable_object", "PDFium could not inspect the object."
                )
    inspection.add_cells()
    if raw.FPDFPage_GetAnnotCount(page):
        inspection.diagnostic(
            "unsupported_annotation",
            "Interactive annotations and their actions were omitted.",
            inspection.provenance(None, "unsupported"),
            inspection.id,
        )
    items = inspection.items[window.start : window.stop]
    visible_ids = {item["id"] for item in items} | {inspection.id}
    diagnostics, omitted = [], []
    for record in inspection.diagnostics:
        locator = record["provenance"]["locator"]
        object_index = locator.get("object_index")
        if record["target_id"] != inspection.id:
            if record["target_id"] in visible_ids:
                diagnostics.append(record)
        elif object_index is None or f"{inspection.id}-obj-{object_index}" in visible_ids:
            diagnostics.append(record)
        elif window.start == 0:
            omitted.append(record)
    diagnostics.extend(omitted[:50])
    if len(omitted) > 50:
        diagnostics.append(
            {
                "code": "diagnostics_truncated",
                "message": f"{len(omitted) - 50} diagnostics for other objects omitted.",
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
                    **({"visible_ink_fraction": ink_fraction(page)} if measure_ink else {}),
                    "items": items,
                }
            ],
            "assets": [asset for asset in inspection.assets if asset["id"] in asset_ids],
            "styles": [],
            "diagnostics": diagnostics,
        },
    }
