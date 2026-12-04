"""Reload a validated QPT and export an isolated, unbound QGIS layout to PDF."""

import resource
import sys
from pathlib import Path

try:
    from qgis.core import (
        Qgis,
        QgsApplication,
        QgsLayoutExporter,
        QgsPrintLayout,
        QgsProject,
        QgsReadWriteContext,
    )
    from qgis.PyQt.QtXml import QDomDocument
except ImportError:
    sys.exit(2)


def main() -> int:
    """Load a staged QGIS layout and export its PDF under a size limit."""
    resource.setrlimit(resource.RLIMIT_FSIZE, (32 * 1024**2, 32 * 1024**2))
    job = Path(sys.argv[1])
    app = QgsApplication([], False)
    app.initQgis()
    project = QgsProject()
    layout = QgsPrintLayout(project)
    doc = QDomDocument()
    if not doc.setContent(job.read_text(encoding="utf-8"))[0]:
        return 1
    _, loaded = layout.loadFromTemplate(doc, QgsReadWriteContext())
    if not loaded:
        return 1
    settings = QgsLayoutExporter.PdfExportSettings()
    settings.dpi = int((job.parent / "dpi.txt").read_text(encoding="ascii"))
    settings.textRenderFormat = Qgis.TextRenderFormat.AlwaysText
    settings.forceVectorOutput = True
    settings.exportMetadata = False
    settings.appendGeoreference = False
    settings.simplifyGeometries = False
    result = QgsLayoutExporter(layout).exportToPdf(str(job.parent / "candidate.pdf"), settings)
    if result != QgsLayoutExporter.Success:
        return 1
    (job.parent / "qgis-version.txt").write_text(Qgis.version(), encoding="ascii")
    return 0


if __name__ == "__main__":
    sys.exit(main())
