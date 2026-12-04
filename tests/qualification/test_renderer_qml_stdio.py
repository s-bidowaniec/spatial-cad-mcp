"""Qualify QML export over MCP with generated vector and raster layers."""

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest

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
    layout = {
        "schema_version": "layout-template/1",
        "sources": [{"id": "sample", "type": "manual", "sha256": "0" * 64}],
        "pages": [
            {
                "id": "page",
                "size_mm": [100, 100],
                "origin": "top_left",
                "source_box": {"source_id": "sample", "page": 1, "space": "mm", "rotation_deg": 0},
                "items": [
                    {
                        "id": "chip",
                        "type": "swatch",
                        "box_mm": [10, 10, 5, 5],
                        "rotation_deg": 0,
                        "anchor": "top_left",
                        "z_order": 0,
                        "fill": PAINT,
                        "provenance": SOURCE,
                    }
                ],
            }
        ],
        "assets": [],
        "styles": [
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
                        interval("Low", 0, 5, True, swatch_id="chip"),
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
                        interval("Low", 0, 5, True, symbol_layers=symbol("raster", PAINT)),
                        interval("High", 5, 10, False, symbol_layers=symbol("raster", BLUE)),
                    ],
                },
            ),
            style("unknown", {"type": "unsupported"}),
            style("incomplete", {"type": "graduated", "field": None}),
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
        ],
        "diagnostics": [],
    }
    source = tmp_path / "layout.json"
    source.write_text(json.dumps(layout), encoding="utf-8")

    async def verify():
        async with connect(commands, "mcp-gis", tmp_path) as gis:
            return await call(
                gis, "gis_convert_template", {"layout_path": source.name, "output_name": "sample"}
            )

    result = asyncio.run(verify())
    assert result["style_count"] == 3
    assert result["unsupported_style_count"] == 4
    manifest_path = tmp_path / result["manifest_path"]
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    styles = {entry["id"]: entry for entry in manifest["styles"]}
    assert list(styles) == [row["id"] for row in layout["styles"]]
    for name in ("unknown", "incomplete", "unsupported-symbol", "reversed-raster"):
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
    subprocess.run(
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
