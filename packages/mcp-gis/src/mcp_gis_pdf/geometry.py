"""Convert PDF coordinates, preserve path commands and node ruled cell candidates."""

from collections.abc import Iterable
from ctypes import byref, c_float
from dataclasses import dataclass
from math import atan2, degrees, isclose
from typing import TypedDict

import pypdfium2 as pdfium
from pypdfium2 import raw
from shapely import LineString, get_parts, polygonize, union_all

Point = tuple[float, float]
Box = tuple[float, float, float, float]
Segment = tuple[Point, Point]
MM_PER_PT = 25.4 / 72
MAX_PATH_SEGMENTS = 64
CELL_PRECISION_MM = 0.000001
RECTANGLE_CORNERS = 4
RECTANGLE_COORDINATES_PER_AXIS = 2
BEZIER_POINTS = 3
MAX_CELL_AREA_ERROR_MM2 = 1e-8


@dataclass(frozen=True, slots=True)
class PageSpace:
    """PDF page geometry for transforming points to millimetres."""

    crop: Box
    rotation: int
    user_unit: float

    def point(self, x: float, y: float) -> Point:
        """Map a PDF coordinate to the formatted page."""
        left, bottom, right, top = self.crop
        u, v = {
            0: (x - left, top - y),
            90: (y - bottom, x - left),
            180: (right - x, y - bottom),
            270: (top - y, right - x),
        }[self.rotation]
        scale = MM_PER_PT * self.user_unit
        return u * scale, v * scale

    def bounds(self, box: Box) -> Box:
        """Transform a bounding box into formatted page coordinates."""
        x0, y0, x1, y1 = box
        return bbox((self.point(x0, y0), self.point(x1, y1)))

    def rotation_of(self, matrix: pdfium.PdfMatrix) -> float:
        """Return the page-space rotation of a transformation matrix."""
        x0, y0 = self.point(matrix.e, matrix.f)
        x1, y1 = self.point(matrix.e + matrix.a, matrix.f + matrix.b)
        return degrees(atan2(y1 - y0, x1 - x0))


class Command(TypedDict):
    """Path operation with its destination and optional Bézier controls."""

    op: str
    points_mm: list[Point]


def bbox(points: Iterable[Point]) -> Box:
    """Return the bounds of a nonempty collection of points."""
    xs, ys = zip(*points, strict=True)
    return min(xs), min(ys), max(xs), max(ys)


def extent(box: Box) -> Box:
    """Return a box as origin, width, and height."""
    x0, y0, x1, y1 = box
    return x0, y0, x1 - x0, y1 - y0


def intersection(a: Box, b: Box) -> Box | None:
    """Return the overlap of two boxes, including shared edges."""
    result = max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])
    return result if result[0] <= result[2] and result[1] <= result[3] else None


def same_clip_bounds(a: Box, b: Box | None) -> bool:
    """Compare clip bounds at the precision of the PDFium transformations."""
    # Allow for several float32 rounding steps in PDFium's nested transforms.
    return b is not None and all(
        isclose(x, y, rel_tol=1e-6, abs_tol=1e-5) for x, y in zip(a, b, strict=True)
    )


def rectangle_commands(box: Box) -> list[Command]:
    """Return the closed path of an axis-aligned rectangle."""
    left, top, right, bottom = box
    return [
        {"op": "M", "points_mm": [(left, top)]},
        {"op": "L", "points_mm": [(right, top)]},
        {"op": "L", "points_mm": [(right, bottom)]},
        {"op": "L", "points_mm": [(left, bottom)]},
        {"op": "Z", "points_mm": []},
    ]


def path_commands(
    obj: pdfium.PdfObject,
    space: PageSpace,
    matrix: pdfium.PdfMatrix,
    *,
    max_segments: int = MAX_PATH_SEGMENTS,
) -> list[Command] | None:
    """Read and convert the path segments of a PDF object."""
    count = raw.FPDFPath_CountSegments(obj)
    if not 0 < count <= max_segments:
        return None
    return decode_segments(
        (raw.FPDFPath_GetPathSegment(obj, index) for index in range(count)), space, matrix
    )


def decode_segments(
    segments: Iterable, space: PageSpace, matrix: pdfium.PdfMatrix
) -> list[Command] | None:
    """Decode PDFium segments into page-space path commands."""
    commands: list[Command] = []
    controls: list[Point] = []
    for segment in segments:
        x, y = c_float(), c_float()
        if not raw.FPDFPathSegment_GetPoint(segment, byref(x), byref(y)):
            return None
        point = space.point(*matrix.on_point(x.value, y.value))
        kind = raw.FPDFPathSegment_GetType(segment)
        if kind == raw.FPDF_SEGMENT_BEZIERTO:
            controls.append(point)
            if len(controls) == BEZIER_POINTS:
                commands.append({"op": "C", "points_mm": controls})
                controls = []
            elif not raw.FPDFPathSegment_GetClose(segment):
                continue
        elif kind in (raw.FPDF_SEGMENT_MOVETO, raw.FPDF_SEGMENT_LINETO) and not controls:
            op = "M" if kind == raw.FPDF_SEGMENT_MOVETO else "L"
            commands.append({"op": op, "points_mm": [point]})
        else:
            return None
        if raw.FPDFPathSegment_GetClose(segment):
            commands.append({"op": "Z", "points_mm": []})
    return commands if not controls else None


def straight_edges(commands: list[Command]) -> list[Segment]:
    """Extract straight segments from a path without curves."""
    if any(command["op"] == "C" for command in commands):
        return []
    edges: list[Segment] = []
    start: Point | None = None
    last: Point | None = None
    for command in commands:
        if command["op"] == "M":
            start = last = command["points_mm"][0]
            continue
        point = start if command["op"] == "Z" else command["points_mm"][0]
        if point is not None and last is not None and point != last:
            edges.append((last, point))
        last = point
    return edges


def is_rectangle(edges: list[Segment]) -> bool:
    """Check whether the segments form an axis-aligned rectangle."""
    if len(edges) != RECTANGLE_CORNERS or any(a[0] != b[0] and a[1] != b[1] for a, b in edges):
        return False
    if not all(
        edge[1] == edges[(index + 1) % RECTANGLE_CORNERS][0] for index, edge in enumerate(edges)
    ):
        return False
    corners = {start for start, _ in edges}
    return (
        len(corners) == RECTANGLE_CORNERS
        and len({x for x, _ in corners})
        == len({y for _, y in corners})
        == RECTANGLE_COORDINATES_PER_AXIS
    )


def cells(edges: list[Segment]) -> list[Box]:
    """Find rectangular cells enclosed by the supplied straight edges."""
    if not edges:
        return []
    noded = union_all([LineString(edge) for edge in edges], grid_size=CELL_PRECISION_MM)
    candidates = []
    for polygon in get_parts(polygonize(get_parts(noded))):
        x0, y0, x1, y1 = polygon.bounds
        if (
            not polygon.interiors
            and abs(polygon.area - (x1 - x0) * (y1 - y0)) < MAX_CELL_AREA_ERROR_MM2
        ):
            candidates.append(polygon.bounds)
    shared = _shared_cell_sides(candidates)
    return sorted((candidates[index] for index in shared), key=lambda box: (box[1], box[0], box))


def _shared_cell_sides(candidates: list[Box]) -> set[int]:
    # A standalone closed outline could be a frame. A ruled cell shares a side with a neighbor.
    vertical: dict[float, list[tuple[int, float, float, bool]]] = {}
    horizontal: dict[float, list[tuple[int, float, float, bool]]] = {}
    for index, (x0, y0, x1, y1) in enumerate(candidates):
        for x, right in ((x0, False), (x1, True)):
            vertical.setdefault(x, []).append((index, y0, y1, right))
        for y, bottom in ((y0, False), (y1, True)):
            horizontal.setdefault(y, []).append((index, x0, x1, bottom))
    shared: set[int] = set()
    for sides in (*vertical.values(), *horizontal.values()):
        for index, start, end, positive in sides:
            if positive:
                for neighbor, other_start, other_end, other_positive in sides:
                    if not other_positive and max(start, other_start) < min(end, other_end):
                        shared.update((index, neighbor))
    return shared
