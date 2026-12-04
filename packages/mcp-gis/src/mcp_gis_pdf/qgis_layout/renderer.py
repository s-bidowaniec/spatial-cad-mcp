"""Translate neutral layer renderers to native QGIS styles."""

import math
import re
import sys
from itertools import pairwise
from pathlib import Path

from qgis.core import (
    Qgis,
    QgsCategorizedSymbolRenderer,
    QgsColorRampLegendNodeSettings,
    QgsColorRampShader,
    QgsExpression,
    QgsFillSymbol,
    QgsLineSymbol,
    QgsMapLayer,
    QgsMarkerSymbol,
    QgsRasterLayer,
    QgsRasterShader,
    QgsRasterTransparency,
    QgsReadWriteContext,
    QgsRendererCategory,
    QgsRuleBasedRenderer,
    QgsSingleBandPseudoColorRenderer,
    QgsSingleSymbolRenderer,
    QgsVectorLayer,
)
from qgis.PyQt.QtGui import QColor
from qgis.PyQt.QtXml import QDomDocument


def color(paint: dict | None) -> QColor:
    """Convert layout paint channels to a Qt color."""
    if paint is None:
        return QColor(0, 0, 0, 0)
    components = paint["components"]
    alpha = paint["alpha"]
    if paint["space"] == "cmyk":
        return QColor.fromCmykF(*components, alpha).toRgb()
    if paint["space"] == "gray":
        components = components * 3
    return QColor.fromRgbF(*components, alpha)


def paint_string(paint: dict | None) -> str:
    """Encode a Qt color for QGIS symbol properties."""
    return ",".join(map(str, color(paint).getRgb()))


def fill_symbol(item: dict) -> QgsFillSymbol:
    """Build a QGIS fill symbol with the requested stroke."""
    stroke = item.get("stroke")
    return QgsFillSymbol.createSimple(
        {
            "color": paint_string(item.get("fill")),
            "outline_color": paint_string(stroke),
            "outline_style": "solid" if stroke else "no",
            "outline_width": str(stroke.get("width_mm", 0) if stroke else 0),
            "joinstyle": "miter",
        }
    )


class UnsupportedRenderer(ValueError):
    """The renderer cannot be translated with its supplied semantics."""


def class_paint(record: dict, swatches: dict, raster: bool) -> dict:
    """Resolve class paint from one supported symbol or a painted swatch."""
    layers = record.get("symbol_layers", [])
    if "swatch_id" in record:
        swatch = swatches.get(record["swatch_id"])
        if layers or not swatch or "fill" not in swatch:
            raise UnsupportedRenderer("Supply a painted swatch or one simple symbol per class.")
        return {"type": "raster" if raster else "fill", "color": swatch["fill"]}
    if len(layers) != 1 or "color" not in layers[0]:
        raise UnsupportedRenderer("Supply one simple, colored symbol per class.")
    return layers[0]


def vector_symbol(paint: dict, opacity: float):
    """Build a native vector symbol and apply the renderer opacity."""
    kind = paint["type"]
    stroke = paint.get("stroke")
    size = paint.get("size_mm")
    if kind == "fill" and size is None:
        symbol = fill_symbol({"fill": paint["color"], "stroke": stroke})
    elif kind == "marker" and size and size > 0:
        symbol = QgsMarkerSymbol.createSimple(
            {
                "name": "circle",
                "color": paint_string(paint["color"]),
                "size": str(size),
                "outline_style": "solid" if stroke else "no",
                "outline_color": paint_string(stroke),
                "outline_width": str(stroke.get("width_mm", 0) if stroke else 0),
            }
        )
    elif kind == "line" and not stroke and size and size > 0:
        symbol = QgsLineSymbol.createSimple(
            {"line_color": paint_string(paint["color"]), "line_width": str(size)}
        )
    else:
        raise UnsupportedRenderer("Supply a simple fill, sized circle marker or sized solid line.")
    symbol.setOpacity(opacity)
    return symbol


def renderer_text(value) -> bool:
    """Check that the value is a nonempty XML-safe string."""
    return (
        isinstance(value, str)
        and bool(value)
        and not re.search(r"[\x00-\x1f\ud800-\udfff\ufffe\uffff]", value)
    )


def interval_bounds(classes: list[dict]) -> list[tuple]:
    """Validate class intervals and preserve their endpoint inclusivity."""
    bounds = []
    for row in classes:
        lower, upper = row.get("lower"), row.get("upper")
        left, right = row.get("lower_inclusive"), row.get("upper_inclusive")
        if (
            lower is None
            or upper is None
            or not -sys.float_info.max <= lower < upper <= sys.float_info.max
            or float(lower) != lower
            or float(upper) != upper
            or left is None
            or right is None
            or "value" in row
        ):
            raise UnsupportedRenderer("Supply finite exact lower and upper bounds and inclusivity.")
        bounds.append((lower, upper, left, right))
    for a, b in pairwise(sorted(bounds)):
        if a[1] > b[0] or (a[1] == b[0] and a[3] and b[2]):
            raise UnsupportedRenderer("Supply disjoint class intervals.")
    return bounds


def vector_layer(spec: dict, classes: list[dict], paints: list[dict]) -> QgsVectorLayer:
    """Construct an in-memory vector layer with the requested renderer."""
    geometry = {"fill": "Polygon", "line": "LineString", "marker": "Point"}
    kinds = {paint["type"] for paint in paints}
    if len(kinds) != 1 or not kinds <= geometry.keys():
        raise UnsupportedRenderer("Use the same vector geometry type for every class.")
    layer = QgsVectorLayer(geometry[next(iter(kinds))], "", "memory")
    symbols = [vector_symbol(paint, spec.get("opacity", 1)) for paint in paints]
    kind = spec["type"]
    if kind == "single_symbol":
        layer.setRenderer(QgsSingleSymbolRenderer(symbols[0]))
        return layer
    field = spec.get("field")
    if not renderer_text(field):
        raise UnsupportedRenderer("Supply a literal target vector field name.")
    column = QgsExpression.quotedColumnRef(field)
    if kind == "unique_value":
        layer.setRenderer(_categorized_renderer(column, classes, symbols))
    else:
        # Native graduated ranges cannot express arbitrary endpoint inclusivity.
        rule = QgsRuleBasedRenderer.Rule
        root = rule(None)
        for (lower, upper, left, right), symbol, row in zip(
            interval_bounds(classes), symbols, classes, strict=True
        ):
            predicate = f"{column} {'>=' if left else '>'} {lower}"
            predicate += f" AND {column} {'<=' if right else '<'} {upper}"
            root.appendChild(rule(symbol, filterExp=predicate, label=row["label"]))
        layer.setRenderer(QgsRuleBasedRenderer(root))
    return layer


def _categorized_renderer(column, classes, symbols):
    values = [row.get("value") for row in classes]
    strings = all(renderer_text(value) for value in values)
    integers = all(type(value) is int and -(2**31) <= value < 2**31 for value in values)
    if (
        not (strings or integers)
        or len(set(values)) != len(values)
        or any(
            {"lower", "upper", "lower_inclusive", "upper_inclusive"} & row.keys() for row in classes
        )
    ):
        raise UnsupportedRenderer("Supply unique, nonempty text or 32-bit integer categories.")
    categories = [
        QgsRendererCategory(value, symbol, row["label"])
        for value, symbol, row in zip(values, symbols, classes, strict=True)
    ]
    return QgsCategorizedSymbolRenderer(column, categories)


def transparent_range(lower: float, upper: float):
    """Create a transparent mask for a closed raster value interval."""
    pixel = QgsRasterTransparency.TransparentSingleValuePixel()
    pixel.min = lower
    pixel.max = upper
    pixel.opacity = 0
    return pixel


def raster_layer(spec: dict, classes: list[dict], paints: list[dict]) -> QgsRasterLayer:
    """Build a discrete single-band raster renderer and its transparency mask."""
    if "band" not in spec or any(
        paint.keys() != {"type", "color"} or paint["type"] != "raster" for paint in paints
    ):
        raise UnsupportedRenderer("Supply a target band and one raster color per class.")
    bounds = interval_bounds(classes)
    if not all(right for _, _, _, right in bounds) or any(
        a[1] != b[0] or b[2] for a, b in pairwise(bounds)
    ):
        raise UnsupportedRenderer(
            "Use ascending, contiguous raster intervals with closed upper bounds."
        )
    lower, upper = bounds[0][0], bounds[-1][1]
    ramp = QgsColorRampShader(lower, upper, None, Qgis.ShaderInterpolationMethod.Discrete)
    ramp.setColorRampItemList(
        [
            QgsColorRampShader.ColorRampItem(bound[1], color(paint["color"]), row["label"])
            for bound, paint, row in zip(bounds, paints, classes, strict=True)
        ]
    )
    legend = QgsColorRampLegendNodeSettings()
    legend.setUseContinuousLegend(False)
    ramp.setLegendSettings(legend)
    shader = QgsRasterShader(lower, upper)
    shader.setRasterShaderFunction(ramp)
    renderer = QgsSingleBandPseudoColorRenderer(None, spec["band"], shader)
    renderer.setClassificationMin(lower)
    renderer.setClassificationMax(upper)
    renderer.setOpacity(spec.get("opacity", 1))
    # Discrete QGIS ramps admit values below their first break. The native
    # transparency mask uses a closed bound with a four-epsilon tolerance.
    cutoff = (
        math.nextafter(lower - 4 * sys.float_info.epsilon, -math.inf) if bounds[0][2] else lower
    )
    masked = [transparent_range(-math.inf, cutoff)]
    no_data = (spec.get("no_data") or {}).get("value")
    if no_data is not None:
        if not -sys.float_info.max <= no_data <= sys.float_info.max or float(no_data) != no_data:
            raise UnsupportedRenderer("Supply a finite, representable raster no-data value.")
        masked.append(transparent_range(no_data, no_data))
    transparency = QgsRasterTransparency()
    transparency.setTransparentSingleValuePixelList(masked)
    renderer.setRasterTransparency(transparency)
    layer = QgsRasterLayer()
    layer.setRenderer(renderer)
    return layer


def style_layer(spec: dict, swatches: dict) -> QgsMapLayer:
    """Translate a supported neutral renderer into a native QGIS layer."""
    kind = spec["type"]
    if kind == "unsupported":
        raise UnsupportedRenderer("This source renderer has no supported translation.")
    raster = kind == "classified_raster"
    no_data = spec.get("no_data") or {}
    if no_data and (
        no_data["behavior"] != "transparent"
        or "color" in no_data
        or (not raster and no_data.get("value") is not None)
    ):
        raise UnsupportedRenderer("Use transparent no-data or supply a supported renderer.")
    if (raster and spec.get("field") is not None) or (not raster and "band" in spec):
        raise UnsupportedRenderer("Use a band for raster styles and a field for vector classes.")
    classes = spec.get("classes", [])
    if kind == "single_symbol":
        if classes or spec.get("field") is not None:
            raise UnsupportedRenderer("Supply an unclassified symbol without a field.")
        return vector_layer(spec, [], [class_paint(spec, swatches, False)])
    if (
        not classes
        or spec.get("symbol_layers")
        or not all(renderer_text(row.get("label")) for row in classes)
    ):
        raise UnsupportedRenderer("Supply explicit classes with labels and per-class paint.")
    paints = [class_paint(row, swatches, raster) for row in classes]
    return raster_layer(spec, classes, paints) if raster else vector_layer(spec, classes, paints)


def preserve_raster_precision(doc: QDomDocument, layer: QgsRasterLayer) -> None:
    """Write raster break values at double precision in the QML document."""
    # QGIS rounds raster numbers to 15 significant digits in its XML writer.
    # Keep double precision so reloading the style does not shift class breaks.
    renderer = layer.renderer()
    xml = doc.elementsByTagName("rasterrenderer").at(0).toElement()
    ramp_xml = xml.elementsByTagName("colorrampshader").at(0).toElement()
    lower, upper = repr(renderer.classificationMin()), repr(renderer.classificationMax())
    xml.setAttribute("classificationMin", lower)
    xml.setAttribute("classificationMax", upper)
    xml.setAttribute("opacity", repr(renderer.opacity()))
    ramp_xml.setAttribute("minimumValue", lower)
    ramp_xml.setAttribute("maximumValue", upper)
    items = ramp_xml.elementsByTagName("item")
    ramp = renderer.shader().rasterShaderFunction()
    for index, item in enumerate(ramp.colorRampItemList()):
        items.at(index).toElement().setAttribute("value", repr(item.value))
    masks = xml.elementsByTagName("pixelListEntry")
    for index, mask in enumerate(renderer.rasterTransparency().transparentSingleValuePixelList()):
        node = masks.at(index).toElement()
        node.setAttribute("min", repr(mask.min))
        node.setAttribute("max", repr(mask.max))


def _style_from_record(style: dict, swatches: dict) -> QgsMapLayer:
    if style["provenance"]["status"] in {"unsupported", "unset"}:
        raise UnsupportedRenderer("Renderer behavior is unresolved in the source.")
    return style_layer(style["renderer"], swatches)


def write_styles(job: dict, bundle: Path, diagnostics: list[dict]) -> list[dict]:
    """Write supported layer styles and report unsupported renderer records."""
    swatches = {
        item["id"]: item
        for page in job["pages"]
        for item in page["items"]
        if item["type"] == "swatch"
    }
    results = []
    for index, style in enumerate(job["styles"], 1):
        entry = {key: style[key] for key in ("id", "layer_role", "provenance")}
        entry["renderer_type"] = style["renderer"]["type"]
        try:
            layer = _style_from_record(style, swatches)
        except UnsupportedRenderer as exc:
            entry["status"] = "unsupported"
            diagnostics.append(
                {
                    "code": "unsupported_renderer",
                    "target_id": style["id"],
                    "message": str(exc),
                    "provenance": style["provenance"],
                }
            )
        else:
            doc = QDomDocument()
            error = layer.exportNamedStyle(doc, QgsReadWriteContext(), QgsMapLayer.Symbology)
            if error or doc.documentElement().tagName() != "qgis":
                raise OSError("QGIS could not serialize a layer style.")
            if isinstance(layer, QgsRasterLayer):
                preserve_raster_precision(doc, layer)
            path = bundle / "styles" / f"style-{index}.qml"
            path.parent.mkdir(exist_ok=True)
            path.write_text(doc.toString(), encoding="utf-8")
            entry.update(status="written", path=path.relative_to(bundle).as_posix())
        results.append(entry)
    return results
