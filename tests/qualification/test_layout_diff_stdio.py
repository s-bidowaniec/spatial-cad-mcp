"""Qualify physical-grid comparison with generated PDF controls."""

import asyncio
import json
import sys

import pytest
from PIL import Image
from reportlab.pdfgen.canvas import Canvas

from .test_pdf_layout_stdio import MM
from .test_pdf_layout_stdio import pdf_layout as pdf_layout
from .test_qgis_layout_stdio import INSPECT, QGIS_PYTHON, qgis_available
from .test_qgis_layout_stdio import TOOL as CONVERT
from .test_stdio import call, connect

TOOL = "gis_diff_template"


def draw(path, *, changed=False):
    pdf = Canvas(str(path), pagesize=(216 + 12 * changed, 144), invariant=True)
    shift = 0.5 / MM if changed else 0
    pdf.line(12, 72 - shift, 84, 72 - shift)
    pdf.drawString(15, 103, "Edited" if changed else "Sample")
    pdf.setFillColorRGB(0 if changed else 1, 0, 1 if changed else 0)
    pdf.rect(120, 24, 16, 10, stroke=0, fill=1)
    pdf.showPage()
    pdf.showPage()
    pdf.save()


def test_pdf_diff_controls(commands, tmp_path, monkeypatch):
    monkeypatch.setenv("MCP_CAD_PDF_PYTHON", sys.executable)
    draw(tmp_path / "reference.pdf")
    draw(tmp_path / "candidate.pdf", changed=True)

    async def verify():
        async with connect(commands, "mcp-gis", tmp_path) as gis:
            assert TOOL in {tool.name for tool in (await gis.list_tools()).tools}
            args = {
                "reference_pdf_path": "reference.pdf",
                "candidate_pdf_path": "reference.pdf",
                "dpi": 144,
            }
            identical = await call(gis, TOOL, args)
            assert identical["pixel"]["page"]["changed_pixels"] == 0
            assert identical["pixel"]["page"]["ink_pixels"] > 0
            assert identical["vector"]["changed"] == 0
            assert identical["vector"]["matched"] > 0
            assert not (tmp_path / "outputs").exists()

            blank = await call(gis, TOOL, {**args, "reference_page": 2, "candidate_page": 2})
            assert blank["pixel"]["page"]["ink_pixels"] == 0
            assert blank["pixel"]["page"]["ink_changed_fraction"] is None
            assert blank["vector"]["matched"] == 0
            assert blank["vector"]["changed"] == 0

            changed_args = {
                **args,
                "candidate_pdf_path": "candidate.pdf",
                "output_name": "comparison",
                "regions": [
                    {"id": "rule", "box_mm": [2, 22, 30, 7]},
                    {"id": "title", "box_mm": [2, 8, 30, 14]},
                    {"id": "chip", "box_mm": [39, 36, 12, 9]},
                ],
            }
            changed = await call(gis, TOOL, changed_args)
            assert changed["page"]["size_delta_mm"] == pytest.approx([12 * MM, 0])
            assert changed["pixel"]["size_px"] == [432, 288]
            assert changed["pixel"]["page"]["changed_pixels"] > 0
            assert changed["vector"]["changed"] == 3
            report = json.loads((tmp_path / changed["report_path"]).read_text())
            by_region = {record["region"]: record for record in report["vector"]["changes"]}
            assert by_region["rule"]["edge_delta_mm"] == pytest.approx(0.5, abs=1e-4)
            assert by_region["title"]["text_changed"]
            assert by_region["chip"]["fill_changed"]
            for field in ("overlay_path", "heatmap_path"):
                with Image.open(tmp_path / changed[field]) as picture:
                    assert picture.size == (432, 288)
                    assert picture.getbbox() is not None
            masked = await call(
                gis,
                TOOL,
                {
                    **changed_args,
                    "output_name": None,
                    "exclude_mm": [[0, 0, 38, 50]],
                },
            )
            assert masked["vector"]["changed"] == 1
            assert (
                0
                < masked["pixel"]["page"]["changed_pixels"]
                < (changed["pixel"]["page"]["changed_pixels"])
            )
            await call(gis, TOOL, changed_args, "output_exists")
            await call(
                gis, TOOL, {**args, "candidate_pdf_path": "../outside.pdf"}, "path_traversal"
            )

    asyncio.run(verify())


def test_rotated_crop_and_antialiasing(commands, tmp_path, pdf_layout, monkeypatch):
    monkeypatch.setenv("MCP_CAD_PDF_PYTHON", sys.executable)
    # The visible segment on fixture page two starts at (20, 20) mm-scaled PDF units.
    plain = Canvas(str(tmp_path / "plain.pdf"), pagesize=(300, 200), invariant=True)
    plain.line(20, 180, 20, 120)
    plain.save()

    async def verify():
        async with connect(commands, "mcp-gis", tmp_path) as gis:
            args = {
                "reference_pdf_path": pdf_layout.name,
                "reference_page": 2,
                "candidate_pdf_path": "plain.pdf",
                "dpi": 144,
            }
            oriented = await call(gis, TOOL, args)
            assert oriented["page"]["reference_box"]["rotation_deg"] == 90
            assert oriented["page"]["size_delta_mm"] == pytest.approx([0, 0])
            assert oriented["vector"]["changed"] == 0
            assert oriented["pixel"]["page"]["changed_pixels"] == 0

            draw(tmp_path / "reference.pdf")
            draw(tmp_path / "candidate.pdf", changed=True)
            args = {
                "reference_pdf_path": "reference.pdf",
                "candidate_pdf_path": "candidate.pdf",
                "regions": [{"id": "rule", "box_mm": [2, 22, 30, 7]}],
            }
            strict = await call(gis, TOOL, {**args, "pixel_threshold": 0})
            tolerant = await call(gis, TOOL, {**args, "pixel_threshold": 200})
            assert (
                strict["pixel"]["regions"][0]["changed_pixels"]
                > (tolerant["pixel"]["regions"][0]["changed_pixels"])
            )
            assert strict["vector"] == tolerant["vector"]

    asyncio.run(verify())


def test_diff_reloaded_qpt(commands, tmp_path, monkeypatch):
    monkeypatch.setenv("MCP_CAD_PDF_PYTHON", sys.executable)
    monkeypatch.setenv("MCP_CAD_QGIS_PYTHON", QGIS_PYTHON)
    draw(tmp_path / "reference.pdf")

    async def verify():
        async with connect(commands, "mcp-gis", tmp_path) as gis:
            args = {"reference_pdf_path": "reference.pdf", "qpt_path": "missing.qpt"}
            if not qgis_available():
                pytest.skip("System PyQGIS is unavailable")
            layout = await call(gis, INSPECT, {"pdf_path": "reference.pdf"})
            (tmp_path / "layout.json").write_text(json.dumps(layout["layout"]))
            bundle = await call(
                gis, CONVERT, {"layout_path": "layout.json", "output_name": "template"}
            )
            report = await call(
                gis, TOOL, {**args, "qpt_path": bundle["qpt_path"], "output_name": "diff"}
            )
            assert abs(report["page"]["size_delta_mm"][0]) < 0.4
            assert report["vector"]["matched"] == 3
            detailed = json.loads((tmp_path / report["report_path"]).read_text())
            assert not any(change.get("text_changed") for change in detailed["vector"]["changes"])
            assert report["pixel"]["page"]["ink_pixels"] > 0
            qpt = tmp_path / bundle["qpt_path"]
            invalid = qpt.read_text().replace('labelText="Sample"', 'labelText="[% 1+1 %]"')
            assert invalid != qpt.read_text()
            (tmp_path / "expression.qpt").write_text(invalid)
            await call(gis, TOOL, {**args, "qpt_path": "expression.qpt"}, "unsupported_qpt")

    asyncio.run(verify())
