"""PDFium form metadata and clipping, in the same page space as the painted items."""

from ctypes import byref, c_ulong

import pypdfium2 as pdfium
from pypdfium2 import raw

from .geometry import (
    RECTANGLE_CORNERS,
    Box,
    PageSpace,
    bbox,
    decode_segments,
    intersection,
    is_rectangle,
    straight_edges,
)

MAX_MARK_BYTES = 256
MAX_CLIP_PATHS = 32


def mark_string(getter, *args) -> str:
    """Read a PDFium mark attribute as a Unicode string."""
    length = c_ulong()
    if not getter(*args, None, 0, byref(length)) or not 0 < length.value <= MAX_MARK_BYTES:
        return ""
    buffer = (raw.FPDF_WCHAR * (length.value // 2))()
    if not getter(*args, buffer, length.value, byref(length)):
        return ""
    return bytes(buffer).decode("utf-16-le", errors="replace").rstrip("\0")


def optional_layers(obj: pdfium.PdfObject) -> tuple[str, ...]:
    """Return the optional content layer names on an object."""
    names = []
    for index in range(min(raw.FPDFPageObj_CountMarks(obj), 32)):
        mark = raw.FPDFPageObj_GetMark(obj, index)
        if mark_string(raw.FPDFPageObjMark_GetName, mark) == "OC":
            name = mark_string(raw.FPDFPageObjMark_GetParamStringValue, mark, b"Name")
            if name:
                names.append(name)
    return tuple(names)


class UnsupportedClip(Exception):
    """The PDF clip cannot be represented by an intersection of rectangles."""


def rectangular_clip(obj, space: PageSpace, parent: pdfium.PdfMatrix, bounds: Box) -> Box | None:
    """Transform a supported rectangular form clip into page coordinates."""
    clip = raw.FPDFPageObj_GetClipPath(obj)
    if not clip:
        return bounds
    count = raw.FPDFClipPath_CountPaths(clip)
    # PDFium returns -1 for no clip and zero for an active text-only clip.
    if count == 0 or count > MAX_CLIP_PATHS:
        raise UnsupportedClip
    for index in range(count):
        segments = raw.FPDFClipPath_CountPathSegments(clip, index)
        if segments not in (4, 5):
            raise UnsupportedClip
        commands = decode_segments(
            (raw.FPDFClipPath_GetPathSegment(clip, index, i) for i in range(segments)),
            space,
            parent,
        )
        if (
            commands
            and len(commands) == RECTANGLE_CORNERS
            and [row["op"] for row in commands]
            == [
                "M",
                "L",
                "L",
                "L",
            ]
        ):
            # PDF closes open subpaths implicitly when establishing a clip.
            commands.append({"op": "Z", "points_mm": []})
        edges = straight_edges(commands or [])
        if not is_rectangle(edges):
            raise UnsupportedClip
        bounds = intersection(bounds, bbox(point for edge in edges for point in edge))
        if bounds is None:
            return None
    return bounds
