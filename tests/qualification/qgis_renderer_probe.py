"""Load exported QML and check legend labels and interior map pixels."""

import sys
from array import array
from pathlib import Path

from osgeo import gdal, osr
from qgis.core import (
    QgsApplication,
    QgsFeature,
    QgsGeometry,
    QgsMapRendererSequentialJob,
    QgsMapSettings,
    QgsRasterLayer,
    QgsRectangle,
    QgsVectorLayer,
)
from qgis.PyQt.QtCore import QSize
from qgis.PyQt.QtGui import QColor

CLEAR = (255, 255, 255)
RED_HALF = (255, 127, 127)
RED_QUARTER = (255, 191, 191)
BLUE_HALF = (127, 127, 255)


def vector(field, datatype, values):
    layer = QgsVectorLayer(f"Polygon?crs=EPSG:3857&field={field}:{datatype}", "Sample", "memory")
    features = []
    for x, value in enumerate(values):
        item = QgsFeature(layer.fields())
        item.setAttributes([value])
        item.setGeometry(QgsGeometry.fromRect(QgsRectangle(x, 0, x + 1, 1)))
        features.append(item)
    assert layer.dataProvider().addFeatures(features)[0]
    layer.updateExtents()
    return layer


def raster(path, values):
    data = gdal.GetDriverByName("GTiff").Create(str(path), len(values), 1, 2, gdal.GDT_Float64)
    data.SetGeoTransform((0, 1, 0, 1, 0, -1))
    crs = osr.SpatialReference()
    crs.ImportFromEPSG(3857)
    data.SetProjection(crs.ExportToWkt())
    data.GetRasterBand(1).WriteRaster(
        0, 0, len(values), 1, array("d", range(len(values))).tobytes()
    )
    band = data.GetRasterBand(2)
    band.SetNoDataValue(-999)
    band.WriteRaster(0, 0, len(values), 1, array("d", values).tobytes())
    data = None
    return QgsRasterLayer(str(path), "Sample")


def check(layer, qml, labels, expected):
    assert layer.isValid()
    message, ok = layer.loadNamedStyle(str(qml))
    assert ok, message
    if isinstance(layer, QgsRasterLayer):
        legend = [label for label, _ in layer.renderer().legendSymbologyItems()]
    else:
        legend = [item.label() for item in layer.renderer().legendSymbolItems()]
    assert legend == labels, legend
    options = QgsMapSettings()
    options.setLayers([layer])
    options.setDestinationCrs(layer.crs())
    options.setBackgroundColor(QColor("white"))
    options.setExtent(QgsRectangle(0, 0, len(expected), 1))
    options.setOutputSize(QSize(len(expected) * 20, 20))
    job = QgsMapRendererSequentialJob(options)
    job.start()
    job.waitForFinished()
    image = job.renderedImage()
    for x, color in enumerate(expected):
        actual = image.pixelColor(20 * x + 10, 10).getRgb()[:3]
        assert max(abs(a - b) for a, b in zip(actual, color, strict=True)) <= 1, (x, actual, color)


def main():
    gdal.UseExceptions()
    categories, graduated, classified = map(Path, sys.argv[1:])
    app = QgsApplication([], False)
    app.initQgis()
    check(
        vector("kind", "string", ["a", "b", "other", None]),
        categories,
        ["Second", "First"],
        [RED_QUARTER, BLUE_HALF, CLEAR, CLEAR],
    )
    check(
        vector("level", "double", [-1, 0, 5, 5.01, 10, 11, None]),
        graduated,
        ["High", "Low"],
        [CLEAR, RED_HALF, RED_HALF, (0, 0, 255), (0, 0, 255), CLEAR, CLEAR],
    )
    check(
        raster(
            classified.parent.parent.parent / "sample.tif",
            [-1, 0, 4, 5, 5.000000000000001, 5.000000000000002, 10, 11, -999],
        ),
        classified,
        ["Low", "High"],
        [CLEAR, RED_QUARTER, CLEAR, RED_QUARTER, RED_QUARTER, BLUE_HALF, BLUE_HALF, CLEAR, CLEAR],
    )


if __name__ == "__main__":
    main()
