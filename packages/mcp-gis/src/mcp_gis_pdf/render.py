"""Validate the standalone QPT subset before sending XML to system PyQGIS."""

import base64
import math
import xml.etree.ElementTree as ET
from hashlib import sha256
from pathlib import Path
from struct import unpack

from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import fromstring

from .convert import (
    MAX_BUNDLE_IMAGE_PIXELS,
    MAX_DRAWABLE_ITEMS,
    MAX_LAYOUT_BYTES,
    MAX_LAYOUT_PAGES,
    MAX_PAGE_MM,
    ConversionError,
    read_limited,
    run_qgis,
)

# Resource-free item and symbol types emitted by the converter. The structure
# allowlist also excludes linked layers, map grids, plugins and layout objects
# that can load HTML, external SVGs or arbitrary datasets.
TAGS = frozenset(
    [
        "Layout",
        "Snapper",
        "Grid",
        "PageCollection",
        "GuideCollection",
        "Guide",
        "LayoutItem",
        "LayoutObject",
        "BackgroundColor",
        "FrameColor",
        "Extent",
        "LayerSet",
        "Atlas",
        "AtlasMap",
        "atlasClippingSettings",
        "itemClippingSettings",
        "layersToClip",
        "labelBlockingItems",
        "customproperties",
        "symbol",
        "layer",
        "Option",
        "dataDefinedProperties",
        "data_defined_properties",
        "dd_properties",
        "text-style",
        "text-buffer",
        "text-mask",
        "background",
        "shadow",
        "families",
        "family",
        "nodes",
        "node",
    ]
)
ITEM_ATTRIBUTES = frozenset(
    [
        "anchorPoint",
        "arrowHeadFillColor",
        "arrowHeadOutlineColor",
        "arrowHeadWidth",
        "background",
        "blendMode",
        "cornerRadiusMeasure",
        "drawCanvasItems",
        "enableZRange",
        "endMarkerFile",
        "excludeFromExports",
        "file",
        "followPreset",
        "followPresetName",
        "frame",
        "frameJoinStyle",
        "groupUuid",
        "halign",
        "htmlState",
        "id",
        "isTemporal",
        "itemRotation",
        "keepLayerSet",
        "labelMargin",
        "labelText",
        "mapFlags",
        "mapRotation",
        "mapUuid",
        "marginX",
        "marginY",
        "markerMode",
        "mode",
        "northMode",
        "northOffset",
        "opacity",
        "outlineWidth",
        "outlineWidthM",
        "pictureHeight",
        "pictureRotation",
        "pictureWidth",
        "position",
        "positionLock",
        "positionOnPage",
        "referencePoint",
        "resizeMode",
        "shapeType",
        "size",
        "startMarkerFile",
        "startMarkerMode",
        "svgBorderColor",
        "svgBorderWidth",
        "svgFillColor",
        "templateUuid",
        "type",
        "uuid",
        "valign",
        "visibility",
        "zValue",
    ]
)
ITEM_TYPES = {"65638", "65639", "65640", "65641", "65643", "65644", "65645"}
PROPERTY_TAGS = {"dataDefinedProperties", "data_defined_properties", "dd_properties"}
MAX_PIXELS = 20_000_000
PNG_HEADER = b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR"
PNG_IHDR_END = 33


def _validate_pages(root: ET.Element, dpi: int) -> None:
    if root.tag != "Layout" or root.get("units") != "mm":
        raise ValueError
    items = list(root.iter("LayoutItem"))
    pages = root.findall("./PageCollection/LayoutItem")
    if (
        not pages
        or len(pages) > MAX_LAYOUT_PAGES
        or len(items) > MAX_DRAWABLE_ITEMS + MAX_LAYOUT_PAGES
    ):
        raise ConversionError("layout_limit_exceeded")
    for paper in pages:
        width, height, units = paper.attrib["size"].split(",")
        size = float(width), float(height)
        if (
            paper.get("type") != "65638"
            or paper.get("excludeFromExports", "0") != "0"
            or units != "mm"
            or not all(0 < bound <= MAX_PAGE_MM for bound in size)
            or math.prod(math.ceil(bound * dpi / 25.4) for bound in size) > MAX_PIXELS
        ):
            raise ConversionError("layout_limit_exceeded")


def _item_image_pixels(element: ET.Element) -> int:
    kind = element.get("type")
    if kind not in ITEM_TYPES or element.attrib.keys() - ITEM_ATTRIBUTES:
        raise ValueError
    path = element.get("file", "")
    if kind != "65640":
        if path:
            raise ValueError
        return 0
    if not path.startswith("base64:"):
        raise ValueError
    png = base64.b64decode(path.removeprefix("base64:"), validate=True)
    if not png.startswith(PNG_HEADER) or len(png) < PNG_IHDR_END:
        raise ValueError
    width, height = unpack(">II", png[16:24])
    if not width or not height:
        raise ConversionError("layout_limit_exceeded")
    return width * height


def _validate_element(element: ET.Element) -> None:
    if element.tag not in TAGS or (element.text or "").strip():
        raise ValueError
    if any("[%" in value for value in element.attrib.values()):
        raise ValueError
    if element.tag == "Atlas" and element.get("enabled", "0") != "0":
        raise ValueError
    if element.get("allowHtml", "0") != "0" or element.get("htmlState", "0") != "0":
        raise ValueError
    if element.tag == "layer" and element.get("class") not in {"SimpleFill", "SimpleLine"}:
        raise ValueError
    if any(element.get(key) for key in ("shapeSVGFile", "startMarkerFile", "endMarkerFile")):
        raise ValueError


def _remove_properties(root: ET.Element) -> None:
    for parent in root.iter():
        for child in list(parent):
            if child.tag in PROPERTY_TAGS:
                for prop in child.findall(".//Option[@name='properties']/Option"):
                    expression = prop.find("Option[@name='expression']")
                    if (
                        prop.get("name") != "dataDefinedMapLayers"
                        or expression is None
                        or expression.get("value") != "char(0)"
                    ):
                        raise ValueError
                parent.remove(child)
            elif child.tag == "customproperties":
                parent.remove(child)


def validate_qpt(data: bytes, dpi: int) -> ET.Element:
    """Validate layout XML, page limits, and embedded assets before QGIS loads it."""
    try:
        root = fromstring(data.decode("utf-8"), forbid_dtd=True)
        _validate_pages(root, dpi)
        image_pixels = 0
        for element in root.iter():
            _validate_element(element)
            if element.tag == "LayoutItem":
                image_pixels += _item_image_pixels(element)
                if image_pixels > MAX_BUNDLE_IMAGE_PIXELS:
                    raise ConversionError("layout_limit_exceeded")
        _remove_properties(root)
    except ET.ParseError as exc:
        raise ConversionError("qpt_xml_syntax", detail=str(exc)) from exc
    except UnicodeDecodeError as exc:
        raise ConversionError(
            "qpt_xml_syntax", detail=f"Invalid UTF-8 at byte {exc.start}."
        ) from exc
    except (KeyError, ValueError, OSError, DefusedXmlException) as exc:
        raise ConversionError("unsupported_qpt") from exc
    return root


def render_qpt(source: Path, stage: Path, dpi: int) -> tuple[Path, dict]:
    """Validate and render one QPT through the isolated QGIS worker."""
    data = read_limited(source, MAX_LAYOUT_BYTES)
    root = validate_qpt(data, dpi)
    job = stage / "reload.qpt"
    job.write_bytes(ET.tostring(root, encoding="utf-8"))
    (stage / "dpi.txt").write_text(str(dpi), encoding="ascii")
    run_qgis("qgis_render.py", job, "qgis_render_failed")
    return stage / "candidate.pdf", {
        "qpt_sha256": sha256(data).hexdigest(),
        "qgis_version": (stage / "qgis-version.txt").read_text(encoding="ascii"),
    }
