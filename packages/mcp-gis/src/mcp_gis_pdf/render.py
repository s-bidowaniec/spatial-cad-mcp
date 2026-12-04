"""Validate the standalone QPT subset before sending XML to system PyQGIS."""

import base64
import math
import xml.etree.ElementTree as ET
from hashlib import sha256
from pathlib import Path
from struct import unpack

from .convert import MAX_LAYOUT_BYTES, ConversionError, read_limited, run_qgis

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


def validate_qpt(data: bytes, dpi: int) -> ET.Element:
    try:
        text = data.decode("utf-8")
        if "<!DOCTYPE" in text or "<!ENTITY" in text:
            raise ValueError
        root = ET.fromstring(text)
        if root.tag != "Layout" or root.get("units") != "mm":
            raise ValueError
        items = list(root.iter("LayoutItem"))
        pages = root.findall("./PageCollection/LayoutItem")
        if not pages or len(pages) > 32 or len(items) > 4032:
            raise ConversionError("layout_limit_exceeded")
        for paper in pages:
            width, height, units = paper.attrib["size"].split(",")
            size = float(width), float(height)
            if (
                paper.get("type") != "65638"
                or paper.get("excludeFromExports", "0") != "0"
                or units != "mm"
                or not all(0 < bound <= 5000 for bound in size)
                or math.prod(math.ceil(bound * dpi / 25.4) for bound in size) > MAX_PIXELS
            ):
                raise ConversionError("layout_limit_exceeded")
        image_pixels = 0
        for element in root.iter():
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
            if element.tag == "LayoutItem":
                if element.get("type") not in ITEM_TYPES or element.attrib.keys() - ITEM_ATTRIBUTES:
                    raise ValueError
                path = element.get("file", "")
                if path:
                    if element.get("type") != "65640" or not path.startswith("base64:"):
                        raise ValueError
                    png = base64.b64decode(path[7:], validate=True)
                    if png[:16] != b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR" or len(png) < 33:
                        raise ValueError
                    width, height = unpack(">II", png[16:24])
                    image_pixels += width * height
                    if not width or not height or image_pixels > 32_000_000:
                        raise ConversionError("layout_limit_exceeded")
                elif element.get("type") == "65640":
                    raise ValueError
            if any(
                element.get(key) for key in ("shapeSVGFile", "startMarkerFile", "endMarkerFile")
            ):
                raise ValueError
        for parent in root.iter():
            for child in list(parent):
                if child.tag in PROPERTY_TAGS:
                    properties = child.findall(".//Option[@name='properties']/Option")
                    for prop in properties:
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
        return root
    except ET.ParseError as exc:
        raise ConversionError("qpt_xml_syntax", detail=str(exc)) from exc
    except UnicodeDecodeError as exc:
        raise ConversionError(
            "qpt_xml_syntax", detail=f"Invalid UTF-8 at byte {exc.start}."
        ) from exc
    except (KeyError, ValueError, OSError) as exc:
        raise ConversionError("unsupported_qpt") from exc


def render_qpt(source: Path, stage: Path, dpi: int) -> tuple[Path, dict]:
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
