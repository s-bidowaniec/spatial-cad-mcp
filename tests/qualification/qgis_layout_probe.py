"""Reload a relocated template in a separate headless QGIS process and render it."""

import json
import math
import sys
from pathlib import Path

from qgis.core import (
    QgsApplication,
    QgsLayoutExporter,
    QgsLayoutItemLabel,
    QgsLayoutItemMap,
    QgsLayoutItemPicture,
    QgsPathResolver,
    QgsPrintLayout,
    QgsProject,
    QgsReadWriteContext,
    QgsVectorLayer,
)
from qgis.PyQt.QtXml import QDomDocument


def main() -> None:
    qpt = Path(sys.argv[1])
    ids = json.loads(sys.argv[2])
    app = QgsApplication([], False)
    app.initQgis()
    project = QgsProject()
    project.addMapLayer(QgsVectorLayer("Point?crs=EPSG:4326", "Existing layer", "memory"))
    layout = QgsPrintLayout(project)
    doc = QDomDocument()
    assert doc.setContent(qpt.read_text(encoding="utf-8"))[0]
    context = QgsReadWriteContext()
    context.setPathResolver(QgsPathResolver(str(qpt)))
    _, ok = layout.loadFromTemplate(doc, context)
    assert ok
    page = layout.pageCollection().page(0).pageSize()
    mm = 25.4 / 72
    assert math.isclose(page.width(), 360 * mm, abs_tol=0.01)
    assert math.isclose(page.height(), 240 * mm, abs_tol=0.01)
    frame = layout.itemById(ids["frame"])
    assert isinstance(frame, QgsLayoutItemMap)
    assert frame.keepLayerSet()
    assert frame.layers() == []
    assert frame.layersToRender() == []
    assert math.isclose(frame.sizeWithUnits().width(), 120 * mm, abs_tol=0.01)
    assert math.isclose(frame.positionWithUnits().y(), 160 * mm, abs_tol=0.01)
    label = layout.itemById(ids["label"])
    assert isinstance(label, QgsLayoutItemLabel)
    assert label.text() == "Sample"
    assert math.isclose(label.itemRotation() % 360, 270, abs_tol=0.01)
    assert label.textFormat().font().family() == "DejaVu Sans"
    picture = layout.itemById(ids["picture"])
    assert isinstance(picture, QgsLayoutItemPicture)
    assert not picture.isMissingImage()
    assert math.isclose(picture.sizeWithUnits().width(), 20 * mm, abs_tol=0.01)
    render = qpt.with_name("preview.pdf")
    result = QgsLayoutExporter(layout).exportToPdf(
        str(render), QgsLayoutExporter.PdfExportSettings()
    )
    assert result == QgsLayoutExporter.Success
    assert render.read_bytes().startswith(b"%PDF-")


if __name__ == "__main__":
    main()
