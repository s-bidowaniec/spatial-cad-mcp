"""Inspect or edit native layout items from a validated, resource-free QPT."""

import json
import resource
import sys
from math import isclose
from pathlib import Path

try:
    from qgis.core import (
        Qgis,
        QgsApplication,
        QgsLayoutItemLabel,
        QgsLayoutItemMap,
        QgsLayoutItemPicture,
        QgsLayoutItemPolygon,
        QgsLayoutItemPolyline,
        QgsLayoutItemShape,
        QgsLayoutMeasurement,
        QgsLayoutSize,
        QgsPrintLayout,
        QgsProject,
        QgsReadWriteContext,
        QgsSimpleFillSymbolLayer,
        QgsSimpleLineSymbolLayer,
    )
    from qgis.PyQt.QtCore import Qt
    from qgis.PyQt.QtGui import QColor
    from qgis.PyQt.QtXml import QDomDocument
except ImportError:
    sys.exit(2)

KINDS = {
    QgsLayoutItemLabel: "label",
    QgsLayoutItemMap: "map",
    QgsLayoutItemPicture: "picture",
    QgsLayoutItemPolygon: "polygon",
    QgsLayoutItemPolyline: "polyline",
    QgsLayoutItemShape: "shape",
}
MM = Qgis.RenderUnit.Millimeters
PT = Qgis.RenderUnit.Points
TOLERANCE_MM = 0.0001
OPAQUE_ALPHA = 255
MAX_INLINE_LABEL_CHARS = 128


class AdjustmentError(Exception):
    """An invalid or unsupported native layout adjustment."""

    pass


def box_mm(item, paper):
    """Measure an item box relative to its page."""
    origin = item.mapToScene(0, 0) - paper.pos()
    return [origin.x(), origin.y(), item.rect().width(), item.rect().height()]


def color_name(color):
    """Encode a Qt color with alpha when the color is translucent."""
    mode = QColor.HexRgb if color.alpha() == OPAQUE_ALPHA else QColor.HexArgb
    return color.name(mode)


def style_controls(item):
    """Return current value and setter for each supported native paint property."""
    if isinstance(item, QgsLayoutItemLabel):
        return _label_style(item)
    if isinstance(item, QgsLayoutItemMap):
        return _map_style(item)
    if not isinstance(item, (QgsLayoutItemShape, QgsLayoutItemPolygon, QgsLayoutItemPolyline)):
        return {}
    symbol = item.symbol()
    if symbol.symbolLayerCount() != 1:
        return {}
    layer = symbol.symbolLayer(0)
    if isinstance(layer, QgsSimpleLineSymbolLayer):
        return _line_style(layer)
    return _fill_style(layer) if isinstance(layer, QgsSimpleFillSymbolLayer) else {}


def _label_style(item):
    fmt = item.textFormat()

    def apply(method, value):
        method(value)
        item.setTextFormat(fmt)

    def size(value):
        fmt.setSizeUnit(PT)
        apply(fmt.setSize, value)

    return {
        "text_color": (color_name(fmt.color()), lambda value: apply(fmt.setColor, QColor(value))),
        "font_size_pt": (fmt.size() if fmt.sizeUnit() == PT else None, size),
    }


def _map_style(item):
    def fill(value):
        item.setBackgroundEnabled(True)
        item.setBackgroundColor(QColor(value))

    def stroke(value):
        item.setFrameEnabled(True)
        item.setFrameStrokeColor(QColor(value))

    def width(value):
        item.setFrameEnabled(True)
        item.setFrameStrokeWidth(QgsLayoutMeasurement(value))

    return {
        "fill_color": (color_name(item.backgroundColor()) if item.hasBackground() else None, fill),
        "stroke_color": (
            color_name(item.frameStrokeColor()) if item.frameEnabled() else None,
            stroke,
        ),
        "stroke_width_mm": (
            item.layout().convertToLayoutUnits(item.frameStrokeWidth())
            if item.frameEnabled()
            else None,
            width,
        ),
    }


def _line_style(layer):
    def width(value):
        layer.setWidthUnit(MM)
        layer.setWidth(value)

    return {
        "stroke_color": (color_name(layer.color()), lambda value: layer.setColor(QColor(value))),
        "stroke_width_mm": (layer.width() if layer.widthUnit() == MM else None, width),
    }


def _fill_style(layer):
    def stroke(value):
        layer.setStrokeColor(QColor(value))
        if layer.strokeStyle() == Qt.NoPen:
            layer.setStrokeStyle(Qt.SolidLine)

    def width(value):
        if layer.strokeStyle() == Qt.NoPen:
            layer.setStrokeStyle(Qt.SolidLine)
        layer.setStrokeWidthUnit(MM)
        layer.setStrokeWidth(value)

    def fill(value):
        layer.setFillColor(QColor(value))
        if layer.brushStyle() == Qt.NoBrush:
            layer.setBrushStyle(Qt.SolidPattern)

    return {
        "fill_color": (color_name(layer.fillColor()), fill),
        "stroke_color": (color_name(layer.strokeColor()), stroke),
        "stroke_width_mm": (layer.strokeWidth() if layer.strokeWidthUnit() == MM else None, width),
    }


def summary(item, key, paper):
    """Summarize the editable fields of a native layout item."""
    row = {
        "id": key,
        "type": KINDS[type(item)],
        "page": item.page() + 1,
        "box_mm": box_mm(item, paper),
        "rotation_deg": item.itemRotation(),
        "locked": item.isLocked(),
        "style": {key: value for key, (value, _) in style_controls(item).items()},
    }
    if isinstance(item, QgsLayoutItemLabel):
        text = item.text()
        row.update(
            text=text[:MAX_INLINE_LABEL_CHARS], text_truncated=len(text) > MAX_INLINE_LABEL_CHARS
        )
    return row


def inside_page(item, paper) -> bool:
    """Check whether the scene bounds of an item fit on the page."""
    bounds = item.mapToScene(item.rect()).boundingRect().translated(-paper.pos())
    return (
        bounds.left() >= -TOLERANCE_MM
        and bounds.top() >= -TOLERANCE_MM
        and bounds.right() <= paper.rect().width() + TOLERANCE_MM
        and bounds.bottom() <= paper.rect().height() + TOLERANCE_MM
    )


def inverse_edit(item, paper, edit: dict) -> dict | None:
    """Capture the reverse patch when the prior state fits the patch format."""
    # Typed style setters can enable previously disabled native paint. The
    # parent snapshot preserves these states, along with out-of-page positions.
    if edit["style"] or (edit["box_mm"] is not None and not inside_page(item, paper)):
        return None
    inverse = {"element_id": edit["element_id"]}
    if edit["box_mm"] is not None:
        inverse["box_mm"] = box_mm(item, paper)
    if edit["text"] is not None:
        if not isinstance(item, QgsLayoutItemLabel):
            return None
        inverse["text"] = item.text()
    return inverse


def apply_patch(item, paper, job):
    """Apply a validated patch to a native layout item."""
    if item.isLocked():
        raise AdjustmentError("layout_element_not_editable")
    style = style_controls(item)
    text, box = job["text"], job["box_mm"]
    changes = job["style"] or {}
    if changes.keys() - style.keys() or (
        text is not None and not isinstance(item, QgsLayoutItemLabel)
    ):
        raise AdjustmentError("invalid_adjustment")
    if box is not None:
        x, y, width, height = box
        if not max(width, height) or (
            not min(width, height) and not isinstance(item, QgsLayoutItemPolyline)
        ):
            raise AdjustmentError("invalid_adjustment")
        page = item.page()
        item.attemptResize(QgsLayoutSize(width, height))
        current_x, current_y, _, _ = box_mm(item, paper)
        item.attemptMoveBy(x - current_x, y - current_y)
        actual = box_mm(item, paper)
        if not all(isclose(a, b, abs_tol=TOLERANCE_MM) for a, b in zip(actual, box, strict=True)):
            raise AdjustmentError("layout_element_not_editable")
        if item.page() != page or not inside_page(item, paper):
            raise AdjustmentError("layout_element_out_of_bounds")
    if text is not None:
        item.setText(text)
    for key, value in changes.items():
        style[key][1](value)


def main() -> int:
    """Read an adjustment request and serialize the revised QGIS layout."""
    resource.setrlimit(resource.RLIMIT_FSIZE, (8 * 1024**2, 8 * 1024**2))
    request = Path(sys.argv[1])
    stage = request.parent
    job = json.loads(request.read_text(encoding="utf-8"))
    app = QgsApplication([], False)
    app.initQgis()
    project = QgsProject()
    layout = QgsPrintLayout(project)
    context = QgsReadWriteContext()
    doc = QDomDocument()
    if not doc.setContent((stage / "reload.qpt").read_text(encoding="utf-8"))[0]:
        return 1
    items, loaded = layout.loadFromTemplate(doc, context)
    if not loaded:
        return 1
    try:
        result = _process_targets(layout, items, job, stage, context)
    except AdjustmentError as exc:
        result = {"error": str(exc)}
    if result is None:
        return 1
    (stage / "element-result.json").write_text(
        json.dumps(result, allow_nan=False), encoding="utf-8"
    )
    return 0


def _process_targets(layout, items, job, stage, context):
    rows, reverse_edits = [], []
    edits = job.get("edits", {})
    out = QDomDocument()
    root = out.createElement("Layout")
    out.appendChild(root)
    by_id = {item.id(): item for item in items if type(item) in KINDS}
    for key, worker_id in job["targets"].items():
        item = by_id.get(worker_id)
        if item is None:
            raise AdjustmentError("layout_element_not_editable")
        paper = layout.pageCollection().page(item.page())
        if paper is None:
            raise AdjustmentError("layout_element_out_of_bounds")
        if key in edits:
            edit = edits[key]
            if job["batch"]:
                reverse_edits.append(inverse_edit(item, paper, edit))
            apply_patch(item, paper, edit)
            if not item.writeXml(root, out, context):
                return None
        rows.append(summary(item, key, paper))
    if edits:
        (stage / "elements.xml").write_text(out.toString(), encoding="utf-8")
    return {"items": rows, "reverse_edits": reverse_edits}


if __name__ == "__main__":
    sys.exit(main())
