"""Build and save a native QGIS print layout in the system Python runtime."""

import base64
import json
import math
import re
import sys
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

try:
    from qgis.core import (
        Qgis,
        QgsApplication,
        QgsLayoutItem,
        QgsLayoutItemLabel,
        QgsLayoutItemMap,
        QgsLayoutItemPage,
        QgsLayoutItemPicture,
        QgsLayoutItemPolygon,
        QgsLayoutItemPolyline,
        QgsLayoutItemShape,
        QgsLayoutMeasurement,
        QgsLayoutObject,
        QgsLayoutPoint,
        QgsLayoutSize,
        QgsLineSymbol,
        QgsPrintLayout,
        QgsProject,
        QgsProperty,
        QgsReadWriteContext,
        QgsRectangle,
        QgsRenderContext,
        QgsTextDocument,
        QgsTextDocumentMetrics,
        QgsTextFormat,
        QgsTextRenderer,
    )
    from qgis.PyQt.QtCore import QPointF, Qt
    from qgis.PyQt.QtGui import QFont, QFontDatabase, QPainterPath, QPolygonF
    from qgis.PyQt.QtXml import QDomDocument

    if __package__:
        from .renderer import color, fill_symbol, paint_string, write_styles
    else:
        from renderer import color, fill_symbol, paint_string, write_styles
except ImportError:
    if __name__ == "__main__":
        sys.exit(2)
    raise

MIN_SEGMENT_POINTS = 2
MIN_ROTATION_DETERMINANT = 1e-6


def _painter_path(commands: list[dict]) -> QPainterPath:
    path = QPainterPath()
    for command in commands:
        points = [QPointF(*point) for point in command["points_mm"]]
        match command["op"]:
            case "M":
                path.moveTo(*points)
            case "L":
                path.lineTo(*points)
            case "C":
                path.cubicTo(*points)
            case "Z":
                path.closeSubpath()
    return path


class LayoutBuilder:
    """Create native QGIS items from one validated neutral layout."""

    def __init__(self, layout: QgsPrintLayout, job: dict, bundle: Path) -> None:
        self.layout = layout
        self.job = job
        self.assets = {
            key: "base64:" + base64.b64encode((bundle / asset["path"]).read_bytes()).decode("ascii")
            for key, asset in job["assets"].items()
        }
        self.diagnostics: list[dict] = []
        self.families = {family.casefold(): family for family in QFontDatabase().families()}
        self.default_font = QFontDatabase.systemFont(QFontDatabase.GeneralFont)
        self.count = 0

    def diagnostic(self, item: dict, code: str, message: str) -> None:
        """Record a conversion diagnostic for a layout item."""
        self.diagnostics.append(
            {
                "code": code,
                "message": message,
                "target_id": item["id"],
                "provenance": item["provenance"],
            }
        )

    def add(
        self, native: QgsLayoutItem, item: dict, page: int, box: tuple, rotation: float
    ) -> None:
        """Place and register a native QGIS item on a page."""
        x, y, width, height = box
        self.layout.addLayoutItem(native)
        native.setId(item["id"])
        native.setCustomProperty("layout-template/type", item["type"])
        for key in ("parent_id", "frame_id", "asset_id"):
            if key in item:
                native.setCustomProperty(f"layout-template/{key}", item[key])
        native.setItemRotation(rotation, False)
        native.attemptResize(QgsLayoutSize(width, height))
        native.attemptMove(QgsLayoutPoint(x, y), False, False, page)
        self.count += 1

    def _label_format(self, item: dict) -> QgsTextFormat:
        source = item["text"]
        name = source.get("font") or ""
        desired = self.job["font_substitutions"].get(name, name)
        family = self.families.get(desired.casefold())
        if family is None:
            family = self.default_font.family()
            self.diagnostic(
                item, "font_missing", f"Font {desired!r} is unavailable. Using {family!r}."
            )
        elif desired != name:
            self.diagnostic(item, "font_substituted", f"Using {family!r} for {name!r}.")
        size_pt = source.get("size_pt") or max(1, self.default_font.pointSizeF())
        font = QFont(family)
        font.setPointSizeF(size_pt)
        if "weight" in source:
            weights = {
                100: QFont.Thin,
                200: QFont.ExtraLight,
                300: QFont.Light,
                400: QFont.Normal,
                500: QFont.Medium,
                600: QFont.DemiBold,
                700: QFont.Bold,
                800: QFont.ExtraBold,
                900: QFont.Black,
            }
            font.setWeight(weights[min(weights, key=lambda value: abs(value - source["weight"]))])
        font.setItalic(source.get("italic", False))
        fmt = QgsTextFormat()
        fmt.setFont(font)
        fmt.setSize(size_pt)
        if "fill" in item or "stroke" in item:
            fmt.setColor(color(item.get("fill", item.get("stroke"))))
        return fmt

    def label(self, item: dict, page: int) -> None:
        """Build and position a native QGIS label."""
        source = item["text"]
        fmt = self._label_format(item)
        literal = source.get("literal")
        if literal is None:
            literal = "{" + source["field_ref"] + "}"
            self.diagnostic(
                item, "field_unbound", "The field reference was written as an editable placeholder."
            )
        literal, replaced = re.subn(
            r"[^\x09\x0a\x0d\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]", "\ufffd", literal
        )
        if replaced:
            self.diagnostic(
                item,
                "label_xml_character_replaced",
                f"Replaced {replaced} XML 1.0-forbidden label characters with U+FFFD.",
            )
        if "[%" in literal:
            # Layout labels evaluate QGIS expressions even in plain-text mode.
            literal = literal.replace("[%", "[\u200b%")
            self.diagnostic(
                item,
                "label_expression_escaped",
                "The expression delimiter was escaped to preserve literal text.",
            )
        label = QgsLayoutItemLabel(self.layout)
        label.setMargin(0)
        label.setText(literal)
        label.setTextFormat(fmt)
        size = label.sizeForText()
        x, y, width, height = item["box_mm"]
        rotation = item["rotation_deg"]
        if "baseline_mm" in source:
            x, y = source["baseline_mm"]
            # Match QgsLayoutItemLabel's top-aligned rectangle renderer.
            context = QgsRenderContext()
            context.setScaleFactor(self.layout.renderContext().dpi() / 25.4)
            context.setFlag(Qgis.RenderContextFlag.ApplyScalingWorkaroundForTextRendering)
            document = QgsTextDocument.fromPlainText(literal.split("\n"))
            scale = QgsTextRenderer.calculateScaleFactorForFormat(context, fmt)
            metrics = QgsTextDocumentMetrics.calculateMetrics(document, fmt, context, scale)
            ascent_mm = metrics.baselineOffset(0, Qgis.TextLayoutMode.Rectangle)
            ascent_mm /= context.scaleFactor()
            angle = math.radians(rotation)
            x += math.sin(angle) * ascent_mm
            y -= math.cos(angle) * ascent_mm
        if rotation % 180:
            width, height = size.width(), size.height()
        self.add(
            label,
            item,
            page,
            (x, y, max(width, size.width()), max(height, size.height())),
            rotation,
        )

    def geometry(self, item: dict, page: int) -> None:
        """Build native QGIS line and fill items from vector commands."""
        path = _painter_path(item["path"])
        segments = path.toSubpathPolygons()
        if len(segments) > 1 and "fill" in item:
            if "stroke" not in item:
                # Qt rewinds the rings into a single editable polygon with preserved holes.
                if item.get("fill_rule") == "nonzero":
                    path.setFillRule(Qt.WindingFill)
                    path = path.simplified()
                segments = [path.toFillPolygon()]
                self.diagnostic(
                    item, "compound_path", "The compound fill was rewound into a polygon."
                )
            else:
                self.diagnostic(
                    item, "compound_path", "The compound fill was omitted. Strokes were retained."
                )
        if any(command["op"] == "C" for command in item["path"]):
            self.diagnostic(
                item,
                "curve_segmentized",
                "The curve was approximated with editable straight segments.",
            )
        for index, segment in enumerate(segments):
            if len(segment) < MIN_SEGMENT_POINTS:
                continue
            bounds = segment.boundingRect()
            nodes = QPolygonF([point - bounds.topLeft() for point in segment])
            if "fill" in item and len(segments) == 1:
                native = QgsLayoutItemPolygon(nodes, self.layout)
                native.setSymbol(fill_symbol(item))
            elif "stroke" in item:
                stroke = item["stroke"]
                native = QgsLayoutItemPolyline(nodes, self.layout)
                native.setSymbol(
                    QgsLineSymbol.createSimple(
                        {
                            "line_color": paint_string(stroke),
                            "line_width": str(stroke.get("width_mm", 0)),
                        }
                    )
                )
            else:
                continue
            part = item if index == 0 else {**item, "id": f"{item['id']}:{index}"}
            box = (bounds.x(), bounds.y(), bounds.width(), bounds.height())
            self.add(native, part, page, box, 0)

    def box_item(self, item: dict, page: int) -> None:
        """Create a native box or image item from layout evidence."""
        box = item["box_mm"]
        rotation = item["rotation_deg"]
        kind = item["type"]
        if kind == "frame":
            native = QgsLayoutItemMap(self.layout)
            native.setKeepLayerSet(True)
            native.setLayers([])
            # QGIS uses the project canvas when the stored layer list is empty.
            native.dataDefinedProperties().setProperty(
                QgsLayoutObject.DataDefinedProperty.MapLayers, QgsProperty.fromExpression("char(0)")
            )
            native.setDrawAnnotations(False)
            native.setBackgroundEnabled("fill" in item)
            if "fill" in item:
                native.setBackgroundColor(color(item["fill"]))
            if "stroke" in item:
                native.setFrameEnabled(True)
                native.setFrameStrokeColor(color(item["stroke"]))
                native.setFrameStrokeWidth(QgsLayoutMeasurement(item["stroke"].get("width_mm", 0)))
        elif kind == "picture" and item["asset_id"] in self.assets:
            native = QgsLayoutItemPicture(self.layout)
            native.setResizeMode(QgsLayoutItemPicture.Stretch)
            box = picture_box(box, rotation)
        else:
            native = QgsLayoutItemShape(self.layout)
            native.setSymbol(fill_symbol(item))
            if kind == "picture":
                self.diagnostic(
                    item, "picture_placeholder", "A placeholder replaces the unavailable picture."
                )
                native.setSymbol(
                    fill_symbol(
                        {
                            **item,
                            "stroke": {
                                "space": "gray",
                                "components": [0.5],
                                "alpha": 1,
                                "width_mm": 0.2,
                            },
                        }
                    )
                )
            elif (
                kind in {"legend", "scalebar", "north_arrow"}
                and not {"fill", "stroke"} & item.keys()
            ):
                self.diagnostic(
                    item, "unbound_layout_item", "This item needs project or layer binding."
                )
        self.add(native, item, page, box, rotation)
        if isinstance(native, QgsLayoutItemPicture):
            native.setPicturePath(self.assets[item["asset_id"]])
            if native.isMissingImage():
                self.diagnostic(
                    item, "picture_decode_failed", "QGIS could not decode the embedded picture."
                )
        if isinstance(native, QgsLayoutItemMap) and min(box[2:]) > 0:
            native.zoomToExtent(QgsRectangle(0, 0, *box[2:]))

    def build(self) -> None:
        """Build all requested pages and their items."""
        for index, page in enumerate(self.job["pages"]):
            paper = QgsLayoutItemPage(self.layout)
            paper.setId(page["id"])
            paper.setPageSize(QgsLayoutSize(*page["size_mm"]))
            self.layout.pageCollection().addPage(paper)
            for item in sorted(page["items"], key=lambda item: item["z_order"]):
                if item["type"] == "label":
                    self.label(item, index)
                elif "path" in item and item["type"] not in {"frame", "picture", "swatch", "cell"}:
                    self.geometry(item, index)
                else:
                    self.box_item(item, index)


def picture_box(box: list[float], rotation: float) -> tuple[float, float, float, float]:
    """Recover the top-left corner and local dimensions from a rotated source box."""
    x, y, width, height = box
    angle = math.radians(rotation)
    cosine, sine = math.cos(angle), math.sin(angle)
    c, s = abs(cosine), abs(sine)
    determinant = c * c - s * s
    if abs(determinant) > MIN_ROTATION_DETERMINANT:
        local_width = (c * width - s * height) / determinant
        local_height = (c * height - s * width) / determinant
        if min(local_width, local_height) > 0:
            width, height = local_width, local_height
    return (
        x - min(0, width * cosine) - min(0, -height * sine),
        (y - min(0, width * sine) - min(0, height * cosine)),
        width,
        height,
    )


def main() -> None:
    """Build and export the staged layout in the QGIS worker."""
    job = Path(sys.argv[1])
    stage = job.parent
    bundle = stage / "bundle"
    app = QgsApplication([], False)
    app.initQgis()
    project = QgsProject()
    layout = QgsPrintLayout(project)
    layout.setName("Layout template")
    data = json.loads(job.read_text(encoding="utf-8"))
    builder = LayoutBuilder(layout, data, bundle)
    builder.build()
    styles = write_styles(data, bundle, builder.diagnostics)
    document = QDomDocument()
    document.appendChild(layout.writeXml(document, QgsReadWriteContext()))
    # Give native items repeatable UUIDs in addition to the public layout-template IDs.
    nodes = document.elementsByTagName("LayoutItem")
    for index in range(nodes.count()):
        element = nodes.at(index).toElement()
        stable = str(uuid5(NAMESPACE_URL, f"layout-template/1/{index}/{element.attribute('id')}"))
        element.setAttribute("uuid", stable)
        if element.hasAttribute("templateUuid"):
            element.setAttribute("templateUuid", stable)
    (bundle / "layout.qpt").write_text(document.toString(), encoding="utf-8")
    (stage / "qgis-result.json").write_text(
        json.dumps(
            {"item_count": builder.count, "diagnostics": builder.diagnostics, "styles": styles}
        ),
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
