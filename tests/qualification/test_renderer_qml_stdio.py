"""Qualify QML export over MCP with generated vector and raster layers."""

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest
from reportlab.pdfgen.canvas import Canvas

from .test_qgis_layout_stdio import OFFSCREEN, QGIS_PYTHON, qgis_available
from .test_stdio import call, connect

PAINT = {"space": "srgb", "components": [1, 0, 0], "alpha": 0.5}
BLUE = {"space": "srgb", "components": [0, 0, 1], "alpha": 1}
SOURCE = {"source_id": "sample", "locator": {"record": "styles"}, "status": "observed"}


def style(name, renderer):
    return {"id": name, "layer_role": name, "renderer": renderer, "provenance": SOURCE}


def symbol(kind, paint):
    return [{"type": kind, "color": paint}]


def interval(label, lower, upper, first, **appearance):
    return {
        "label": label,
        "lower": lower,
        "upper": upper,
        "lower_inclusive": first,
        "upper_inclusive": True,
        **appearance,
    }


def test_renderer_qml(commands, tmp_path, monkeypatch):
    if not qgis_available():
        pytest.skip("System PyQGIS is required")
    monkeypatch.setenv("MCP_CAD_PDF_PYTHON", sys.executable)
    monkeypatch.setenv("MCP_CAD_QGIS_PYTHON", QGIS_PYTHON)
    pdf = Canvas(str(tmp_path / "legend.pdf"), pagesize=(100, 100), invariant=True)
    pdf.setFillColorRGB(1, 0, 0, alpha=0.5)
    pdf.rect(20, 20, 10, 10, fill=1, stroke=0)
    pdf.save()

    def renderer_styles(chip):
        return [
            style(
                "categories",
                {
                    "type": "unique_value",
                    "field": "kind",
                    "opacity": 0.5,
                    "classes": [
                        {"label": "Second", "value": "b", "symbol_layers": symbol("fill", BLUE)},
                        {"label": "First", "value": "a", "symbol_layers": symbol("fill", PAINT)},
                    ],
                },
            ),
            style(
                "graduated",
                {
                    "type": "graduated",
                    "field": "level",
                    "classes": [
                        interval("High", 5, 10, False, symbol_layers=symbol("fill", BLUE)),
                        interval("Low", 0, 5, True, swatch_id=chip),
                    ],
                },
            ),
            style(
                "raster",
                {
                    "type": "classified_raster",
                    "band": 2,
                    "opacity": 0.5,
                    "no_data": {"behavior": "transparent", "value": 4},
                    "classes": [
                        interval("Low", 0, 5.000000000000001, True, swatch_id=chip),
                        interval(
                            "High",
                            5.000000000000001,
                            10,
                            False,
                            symbol_layers=symbol("raster", BLUE),
                        ),
                    ],
                },
            ),
            style("unknown", {"type": "unsupported"}),
            style("incomplete", {"type": "graduated", "field": None}),
            style(
                "missing-swatch",
                {
                    "type": "unique_value",
                    "field": "kind",
                    "classes": [{"label": "Missing", "value": "a", "swatch_id": "absent"}],
                },
            ),
            style(
                "unsupported-symbol",
                {
                    "type": "single_symbol",
                    "symbol_layers": symbol("fill", BLUE) + symbol("line", BLUE),
                },
            ),
            style(
                "reversed-raster",
                {
                    "type": "classified_raster",
                    "band": 1,
                    "classes": [
                        interval("High", 5, 10, False, symbol_layers=symbol("raster", BLUE)),
                        interval("Low", 0, 5, True, symbol_layers=symbol("raster", PAINT)),
                    ],
                },
            ),
        ]

    async def verify():
        async with connect(commands, "mcp-gis", tmp_path) as gis:
            direct = await call(
                gis, "gis_convert_template", {"pdf_path": "legend.pdf", "output_name": "pdf"}
            )
            assert direct["style_count"] == direct["unsupported_style_count"] == 0
            inspected = await call(gis, "gis_inspect_template", {"pdf_path": "legend.pdf"})
            layout = inspected["layout"]
            (chip,) = [item for item in layout["pages"][0]["items"] if item["type"] == "swatch"]
            assert chip["fill"]["alpha"] == pytest.approx(0.5, abs=1 / 255)
            layout["sources"].append({"id": "sample", "type": "manual", "sha256": "0" * 64})
            layout["styles"] = renderer_styles(chip["id"])
            source = tmp_path / "layout.json"
            source.write_text(json.dumps(layout), encoding="utf-8")
            result = await call(
                gis, "gis_convert_template", {"layout_path": source.name, "output_name": "sample"}
            )
            return result, [row["id"] for row in layout["styles"]]

    result, style_ids = asyncio.run(verify())
    assert result["style_count"] == 3
    assert result["unsupported_style_count"] == 5
    manifest_path = tmp_path / result["manifest_path"]
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    styles = {entry["id"]: entry for entry in manifest["styles"]}
    assert list(styles) == style_ids
    for name in (
        "unknown",
        "incomplete",
        "missing-swatch",
        "unsupported-symbol",
        "reversed-raster",
    ):
        assert styles[name]["status"] == "unsupported"
        assert "path" not in styles[name]
        assert any(
            row["target_id"] == name and row["code"] == "unsupported_renderer"
            for row in manifest["diagnostics"]
        )
    paths = [
        manifest_path.parent / styles[name]["path"]
        for name in ("categories", "graduated", "raster")
    ]
    assert set(paths) == set(manifest_path.parent.glob("styles/*.qml"))
    assert all(str(tmp_path) not in path.read_text(encoding="utf-8") for path in paths)
    subprocess.run(  # noqa: S603 - configured Python and local qualification probe
        [
            QGIS_PYTHON,
            "-I",
            str(Path(__file__).with_name("qgis_renderer_probe.py")),
            *map(str, paths),
        ],
        env={**OFFSCREEN, "QGIS_CUSTOM_CONFIG_PATH": str(tmp_path / "config")},
        check=True,
        timeout=30,
    )
