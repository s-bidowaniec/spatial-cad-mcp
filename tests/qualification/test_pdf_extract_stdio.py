"""Qualify drawing extraction over stdio and the command line."""

import asyncio
import hashlib
import json
import subprocess
import sys

import pytest
from reportlab.pdfgen.canvas import Canvas

from .test_stdio import call, connect

TOOL = "gis_pdf_extract"
MM_PER_PT = 25.4 / 72


@pytest.fixture
def section_pdf(tmp_path):
    path = tmp_path / "section.pdf"
    pdf = Canvas(str(path), pagesize=(320, 220), invariant=True)
    pdf.rect(20, 20, 280, 180)
    pdf.line(40, 60, 240, 60)
    pdf.setStrokeColorRGB(1, 0, 0)
    pdf.setLineWidth(1.5)
    terrain = pdf.beginPath()
    terrain.moveTo(40, 100)
    terrain.lineTo(140, 125)
    terrain.lineTo(240, 105)
    pdf.drawPath(terrain)
    pdf.drawString(40, 45, "0.00")
    pdf.translate(240, 45)
    pdf.rotate(90)
    pdf.drawString(0, 0, "3.53")
    pdf.showPage()
    pdf.drawString(40, 45, "Second page")
    long_path = pdf.beginPath()
    long_path.moveTo(20, 100)
    for index in range(1, 80):
        long_path.lineTo(20 + index, 100 + index % 2)
    pdf.drawPath(long_path)
    pdf.save()
    return path


async def extract_result(gis, params):
    result = await gis.call_tool(TOOL, params)
    assert not result.isError, result.structuredContent
    return result.structuredContent


def test_extract_section(commands, tmp_path, section_pdf, monkeypatch):
    monkeypatch.setenv("MCP_CAD_PDF_PYTHON", sys.executable)
    monkeypatch.setenv("MCP_CAD_WORKSPACE_ROOT", str(tmp_path))
    anchors = [[40 * MM_PER_PT, 160 * MM_PER_PT], [240 * MM_PER_PT, 160 * MM_PER_PT]]
    distance = 200 * MM_PER_PT * 0.05
    params = {
        "pdf_path": section_pdf.name,
        "scale": {"page_points_mm": anchors, "real_distance_m": distance},
    }

    async def verify():
        async with connect(commands, "mcp-gis", tmp_path) as gis:
            assert TOOL in {tool.name for tool in (await gis.list_tools()).tools}
            first = await extract_result(gis, {**params, "limit": 2})
            assert first["meta"]["pagination"]["next_offset"] == 2
            assert [item["type"] for item in first["data"]["items"]] == ["frame", "line"]
            assert first["data"]["items"][0]["box_mm"] == pytest.approx(
                [20 * MM_PER_PT, 20 * MM_PER_PT, 280 * MM_PER_PT, 180 * MM_PER_PT]
            )
            later = await extract_result(gis, {**params, "limit": 3, "offset": 2})
            assert later["meta"]["pagination"]["next_offset"] is None
            data = later["data"]
            assert data["size_mm"] == pytest.approx([320 * MM_PER_PT, 220 * MM_PER_PT])
            assert data["page_count"] == 2
            assert data["source_sha256"] == hashlib.sha256(section_pdf.read_bytes()).hexdigest()
            assert data["counts"] == {"frame": 1, "line": 1, "polyline": 1, "text": 2}
            assert data["scale"]["denominator"] == pytest.approx(50)
            terrain, zero, last = data["items"]
            assert terrain["type"] == "polyline"
            assert terrain["stroke"]["components"] == [1, 0, 0]
            assert terrain["stroke"]["width_mm"] == pytest.approx(1.5 * MM_PER_PT)
            for cmd, (x, y) in zip(
                terrain["path"], [(40, 120), (140, 95), (240, 115)], strict=True
            ):
                assert cmd["points_mm"][0] == pytest.approx([x * MM_PER_PT, y * MM_PER_PT])
            assert zero["text"]["literal"] == "0.00"
            assert last["text"]["literal"] == "3.53"
            assert last["text"]["baseline_mm"] == pytest.approx([240 * MM_PER_PT, 175 * MM_PER_PT])
            assert last["rotation_deg"] == pytest.approx(-90)
            assert all(value > 0 for value in last["box_mm"][2:])
            second_page = await call(gis, TOOL, {"pdf_path": section_pdf.name, "page": 2})
            assert second_page["items"][0]["text"]["literal"] == "Second page"
            assert second_page["items"][1]["type"] == "polyline"
            assert len(second_page["items"][1]["path"]) == 80
            assert second_page["scale"] is None
            return await call(gis, TOOL, params)

    expected = asyncio.run(verify())
    result = subprocess.run(  # noqa: S603 - qualification uses the locally built server
        [
            *commands["mcp-gis"],
            "pdf-extract",
            section_pdf.name,
            "--scale",
            *(str(value) for point in anchors for value in point),
            str(distance),
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    assert json.loads(result.stdout)["data"] == expected


def test_extract_rejections(commands, tmp_path, section_pdf, monkeypatch):
    monkeypatch.setenv("MCP_CAD_PDF_PYTHON", sys.executable)
    (tmp_path / "broken.pdf").write_text("missing PDF header", encoding="utf-8")
    outside = tmp_path.parent / f"{tmp_path.name}-outside.pdf"
    outside.write_bytes(section_pdf.read_bytes())
    (tmp_path / "outside.pdf").symlink_to(outside)

    async def verify():
        async with connect(commands, "mcp-gis", tmp_path) as gis:
            for overrides, code in [
                ({"pdf_path": "../section.pdf"}, "path_traversal"),
                ({"pdf_path": "outside.pdf"}, "path_outside_workspace"),
                ({"pdf_path": "broken.pdf"}, "cannot_open_pdf"),
                ({"page": 0}, "invalid_input"),
                ({"page": 3}, "invalid_input"),
                ({"limit": 0}, "invalid_input"),
                ({"offset": -1}, "invalid_input"),
                (
                    {"scale": {"page_points_mm": [[0, 0], [0, 0]], "real_distance_m": 1}},
                    "invalid_input",
                ),
                (
                    {"scale": {"page_points_mm": [[0, 0], [1, 1]], "real_distance_m": -1}},
                    "invalid_input",
                ),
            ]:
                response = await gis.call_tool(TOOL, {"pdf_path": section_pdf.name, **overrides})
                assert response.isError
                assert response.structuredContent["error"]["code"] == code

    asyncio.run(verify())
