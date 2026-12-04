"""Qualify editable QPT conversion from a generated PDF over MCP."""

import asyncio
import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest
from defusedxml.ElementTree import parse
from pypdfium2 import PdfDocument
from reportlab.pdfgen.canvas import Canvas

from .test_pdf_layout_stdio import MM
from .test_pdf_layout_stdio import TOOL as INSPECT
from .test_stdio import call, connect

TOOL = "gis_convert_template"
QGIS_PYTHON = os.environ.get("MCP_CAD_QGIS_PYTHON", "/usr/bin/python3")
OFFSCREEN = {**os.environ, "QT_QPA_PLATFORM": "offscreen"}


def qgis_available() -> bool:
    try:
        return (
            subprocess.run(  # noqa: S603 - configured Python and fixed import probe
                [QGIS_PYTHON, "-I", "-c", "from qgis.core import QgsPrintLayout"],
                env=OFFSCREEN,
                capture_output=True,
                check=False,
                timeout=10,
            ).returncode
            == 0
        )
    except FileNotFoundError:
        return False


def check_xml(qpt: Path, page: dict, family: str) -> bytes:
    root = parse(qpt).getroot()
    items = {item.attrib["id"]: item for item in root.iter("LayoutItem") if item.get("id")}
    assert {item["id"] for item in page["items"]} <= items.keys()
    label = next(items[item["id"]] for item in page["items"] if item["type"] == "label")
    assert label.get("labelText") == "Sample"
    assert float(label.attrib["itemRotation"]) % 360 == pytest.approx(270)
    width, height, _ = label.attrib["size"].split(",")
    assert float(height) < float(width) / 2
    assert label.find(".//text-style").get("fontFamily") == family
    assert str(qpt.parent) not in qpt.read_text(encoding="utf-8")
    picture = next(items[item["id"]] for item in page["items"] if item["type"] == "picture")
    prefix, data = picture.attrib["file"].split(":", 1)
    assert prefix == "base64"
    return base64.b64decode(data, validate=True)


def check_reload(qpt: Path, ids: dict[str, str]) -> None:
    probe = Path(__file__).with_name("qgis_layout_probe.py")
    subprocess.run(  # noqa: S603 - configured Python and local qualification probe
        [QGIS_PYTHON, "-I", str(probe), str(qpt), json.dumps(ids)],
        env=OFFSCREEN,
        check=True,
        timeout=30,
    )


def _assert_preview(moved):
    with PdfDocument(moved / "preview.pdf") as document, closing(document[0]) as rendered:
        bitmap = rendered.render(scale=1)
        pixels = bitmap.to_pil().convert("RGB")
        for position, expected in {
            (290, 190): (40, 100, 160),
            (205, 206): (255, 0, 0),
            (225, 206): (0, 0, 255),
            (100, 175): (255, 255, 255),
        }.items():
            assert pixels.getpixel(position) == pytest.approx(expected, abs=2)
        assert max(pixels.getpixel((100, 190))) < 180
        assert pixels.crop((170, 115, 181, 149)).getextrema()[0][0] < 128


async def _assert_fallback(gis, tmp_path, args, layout, label):
    label["text"]["font"] = "Missing Synthetic Family 9c8397"
    layout["sources"][0]["path"] = "missing.pdf"
    (tmp_path / "layout.json").write_text(json.dumps(layout), encoding="utf-8")
    fallback = await call(gis, TOOL, {**args, "font_substitutions": {}})
    info = json.loads((tmp_path / fallback["manifest_path"]).read_text(encoding="utf-8"))
    assert any(row["code"] == "font_missing" for row in info["diagnostics"])
    assert any(row["code"] == "asset_unavailable" for row in info["diagnostics"])
    assert any(row["code"] == "picture_placeholder" for row in info["diagnostics"])
    assert all({"code", "message", "provenance"} <= row.keys() for row in info["diagnostics"])
    await call(gis, TOOL, args, "output_exists")


def test_convert_generated_pdf(commands, tmp_path, pdf_layout, monkeypatch):
    monkeypatch.setenv("MCP_CAD_PDF_PYTHON", sys.executable)
    monkeypatch.setenv("MCP_CAD_QGIS_PYTHON", QGIS_PYTHON)

    async def verify():
        async with connect(commands, "mcp-gis", tmp_path) as gis:
            assert TOOL in {tool.name for tool in (await gis.list_tools()).tools}
            inspected = await call(gis, INSPECT, {"pdf_path": pdf_layout.name, "limit": 200})
            assert inspected["next_offset"] is None
            layout = inspected["layout"]
            (page,) = layout["pages"]
            label = next(item for item in page["items"] if item["type"] == "label")
            (tmp_path / "layout.json").write_text(json.dumps(layout), encoding="utf-8")
            args = {
                "layout_path": "layout.json",
                "output_name": "sample",
                "font_substitutions": {label["text"]["font"]: "DejaVu Sans"},
            }
            if not qgis_available():
                await call(gis, TOOL, args, "qgis_worker_unavailable")
                return

            report = await call(gis, TOOL, args)
            qpt = tmp_path / report["qpt_path"]
            assert qpt == tmp_path / "outputs/sample/layout.qpt"
            png = check_xml(qpt, page, "DejaVu Sans")
            manifest = tmp_path / report["manifest_path"]
            info = json.loads(manifest.read_text(encoding="utf-8"))
            (asset,) = info["assets"]
            assert asset["id"] == layout["assets"][0]["id"]
            assert asset["path"].startswith("assets/")
            assert png == (manifest.parent / asset["path"]).read_bytes()
            assert asset["sha256"] == hashlib.sha256(png).hexdigest()
            assert any(row["code"] == "font_substituted" for row in info["diagnostics"])
            assert all(
                {"code", "message", "provenance"} <= row.keys() for row in info["diagnostics"]
            )

            comparison = await call(
                gis,
                "gis_diff_template",
                {"qpt_path": report["qpt_path"], "reference_pdf_path": pdf_layout.name},
            )
            assert comparison["vector"]["matched"] >= 5

            moved = tmp_path / "relocated"
            shutil.move(qpt.parent, moved)
            ids = {item["type"]: item["id"] for item in page["items"]}
            check_reload(moved / qpt.name, ids)
            _assert_preview(moved)

            await _assert_fallback(gis, tmp_path, args, layout, label)

    asyncio.run(verify())


def test_conversion_paths_and_invalid_schema(commands, tmp_path):
    (tmp_path / "invalid.json").write_text("{}", encoding="utf-8")

    async def verify():
        async with connect(commands, "mcp-gis", tmp_path) as gis:
            args = {"layout_path": "invalid.json", "output_name": "sample"}
            await call(gis, TOOL, {**args, "layout_path": "../invalid.json"}, "path_traversal")
            await call(gis, TOOL, {**args, "output_name": "../sample"}, "path_traversal")
            await call(gis, TOOL, args, "invalid_layout_template")
            assert not (tmp_path / "outputs/sample").exists()

    asyncio.run(verify())


def test_conversion_rejects_indirect_asset_escape(commands, tmp_path, pdf_layout, monkeypatch):
    monkeypatch.setenv("MCP_CAD_PDF_PYTHON", sys.executable)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    pdf_layout.rename(workspace / pdf_layout.name)
    (workspace / "escape.pdf").symlink_to(tmp_path / "patch.png")

    async def verify():
        async with connect(commands, "mcp-gis", workspace) as gis:
            inspected = await call(gis, INSPECT, {"pdf_path": pdf_layout.name, "limit": 200})
            layout = inspected["layout"]
            assert layout["pages"][0]["size_mm"] == pytest.approx([360 * MM, 240 * MM])
            layout["sources"][0]["path"] = "escape.pdf"
            (workspace / "layout.json").write_text(json.dumps(layout), encoding="utf-8")
            await call(
                gis,
                TOOL,
                {"layout_path": "layout.json", "output_name": "sample"},
                "path_outside_workspace",
            )
            assert not (workspace / "outputs/sample").exists()

    asyncio.run(verify())


def test_convert_filled_compound_path(commands, tmp_path, monkeypatch):
    if not qgis_available():
        pytest.skip("System PyQGIS is unavailable")
    monkeypatch.setenv("MCP_CAD_PDF_PYTHON", sys.executable)
    monkeypatch.setenv("MCP_CAD_QGIS_PYTHON", QGIS_PYTHON)
    pdf = Canvas(str(tmp_path / "compound.pdf"), pagesize=(144, 144), invariant=True)
    path = pdf.beginPath()
    path.rect(10, 10, 80, 80)
    path.rect(30, 30, 40, 40)
    pdf.drawPath(path, stroke=0, fill=1, fillMode=0)
    pdf.save()

    async def verify():
        async with connect(commands, "mcp-gis", tmp_path) as gis:
            inspected = await call(gis, INSPECT, {"pdf_path": "compound.pdf"})
            layout = inspected["layout"]
            (item,) = layout["pages"][0]["items"]
            (tmp_path / "layout.json").write_text(json.dumps(layout))
            report = await call(
                gis, TOOL, {"layout_path": "layout.json", "output_name": "compound"}
            )
            root = parse(tmp_path / report["qpt_path"]).getroot()
            assert root.find(f'.//LayoutItem[@id="{item["id"]}"]') is not None
            comparison = await call(
                gis,
                "gis_diff_template",
                {
                    "qpt_path": report["qpt_path"],
                    "reference_pdf_path": "compound.pdf",
                    "regions": [
                        {"id": "hole", "box_mm": [13, 29, 8, 7]},
                        {"id": "fill", "box_mm": [6, 22, 3, 2]},
                    ],
                },
            )
            hole, fill = comparison["pixel"]["regions"]
            assert hole["ink_pixels"] == 0
            assert fill["ink_pixels"] == fill["compared_pixels"] > 0
            assert fill["changed_pixels"] == 0

    asyncio.run(verify())
