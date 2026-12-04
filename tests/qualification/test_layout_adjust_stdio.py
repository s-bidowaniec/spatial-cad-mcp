"""Qualify QPT revision and visual comparison using a generated reference PDF."""

import asyncio
import hashlib
import json
import sys
import xml.etree.ElementTree as ET

import pytest

from .test_pdf_layout_stdio import TOOL as INSPECT
from .test_pdf_layout_stdio import pdf_layout as pdf_layout
from .test_qgis_layout_stdio import QGIS_PYTHON, qgis_available
from .test_stdio import call, connect

LIST = "gis_list_elements"
ADJUST = "gis_adjust_element"


def test_adjust_generated_layout(commands, tmp_path, pdf_layout, monkeypatch):
    monkeypatch.setenv("MCP_CAD_PDF_PYTHON", sys.executable)
    monkeypatch.setenv("MCP_CAD_QGIS_PYTHON", QGIS_PYTHON)

    async def verify():
        async with connect(commands, "mcp-gis", tmp_path) as gis:
            names = {tool.name for tool in (await gis.list_tools()).tools}
            assert {LIST, ADJUST, "gis_diff_template"} <= names
            await call(gis, LIST, {"qpt_path": "../layout.qpt"}, "path_traversal")
            if not qgis_available():
                pytest.skip("System PyQGIS is unavailable")

            inspected = await call(gis, INSPECT, {"pdf_path": pdf_layout.name, "limit": 200})
            layout = inspected["layout"]
            (tmp_path / "layout.json").write_text(json.dumps(layout), encoding="utf-8")
            converted = await call(
                gis, "gis_convert_template", {"layout_path": "layout.json", "output_name": "base"}
            )
            source_path = converted["qpt_path"]
            source = tmp_path / source_path
            original = source.read_bytes()
            listing = await call(gis, LIST, {"qpt_path": source_path})
            items = {item["id"]: item for item in listing["items"]}
            assert listing["qpt_sha256"] == hashlib.sha256(original).hexdigest()
            assert len(items) == listing["total"]
            first = await call(gis, LIST, {"qpt_path": source_path, "limit": 1})
            second = await call(
                gis, LIST, {"qpt_path": source_path, "limit": 1, "offset": first["next_offset"]}
            )
            assert first["items"] != second["items"]
            label = next(item for item in items.values() if item["type"] == "label")
            assert label["text"] == "Sample"
            assert label["page"] == 1
            x, y, w, h = label["box_mm"]
            args = {
                "qpt_path": source_path,
                "expected_sha256": listing["qpt_sha256"],
                "element_id": label["id"],
                "box_mm": [x + 1, y + 1, w + 1, h + 1],
                "text": "Updated",
                "style": {"text_color": "#1a4d80", "font_size_pt": 11},
                "output_name": "revision",
            }
            for patch, error in (
                ({"expected_sha256": "0" * 64}, "stale_layout_revision"),
                ({"element_id": "missing"}, "layout_element_not_found"),
                ({"box_mm": [0, 0, 0, 10]}, "invalid_input"),
                ({"box_mm": [1000, 1000, 5, 5]}, "layout_element_out_of_bounds"),
                ({"style": {"stroke_width_mm": 1}}, "invalid_input"),
                ({"text": "[% expression %]"}, "invalid_input"),
                ({"output_name": "../revision"}, "path_traversal"),
            ):
                await call(gis, ADJUST, {**args, **patch}, error)
                assert not (tmp_path / "outputs/revision").exists()

            report = await call(gis, ADJUST, args)
            revised_path = report["qpt_path"]
            assert revised_path == "outputs/revision/layout.qpt"
            patch = json.loads((tmp_path / report["patch_path"]).read_text(encoding="utf-8"))
            assert patch["parent_sha256"] == listing["qpt_sha256"]
            assert patch["element_id"] == label["id"]
            assert patch["qpt_sha256"] == report["qpt_sha256"]
            revised = await call(gis, LIST, {"qpt_path": revised_path})
            assert revised["qpt_sha256"] == report["qpt_sha256"] != listing["qpt_sha256"]
            revised_items = {item["id"]: item for item in revised["items"]}
            changed = revised_items.pop(label["id"])
            items.pop(label["id"])
            assert revised_items == items
            assert changed["box_mm"] == pytest.approx(args["box_mm"], abs=1e-4)
            assert changed["text"] == "Updated"
            assert changed["style"]["font_size_pt"] == 11
            assert changed["style"]["text_color"] == "#1a4d80"
            await call(gis, ADJUST, args, "output_exists")
            repeated = await call(gis, ADJUST, {**args, "output_name": "same-revision"})
            assert repeated["qpt_sha256"] == report["qpt_sha256"]

            async def compare(path):
                return await call(
                    gis,
                    "gis_diff_template",
                    {"qpt_path": path, "reference_pdf_path": pdf_layout.name},
                )

            before = await compare(source_path)
            after = await compare(revised_path)
            assert before["pixel"] != after["pixel"]
            assert source.read_bytes() == original
            assert (await compare(source_path))["pixel"] == before["pixel"]

            rule = next(item for item in items.values() if item["type"] == "polyline")
            x, y, w, h = rule["box_mm"]
            moved = [x + 1, y + 1, w * 0.9, h * 0.9]
            styled = await call(
                gis,
                ADJUST,
                {
                    "qpt_path": revised_path,
                    "expected_sha256": revised["qpt_sha256"],
                    "element_id": rule["id"],
                    "box_mm": moved,
                    "style": {"stroke_color": "#4488cc", "stroke_width_mm": 0.7},
                    "output_name": "rule",
                },
            )
            listed = await call(gis, LIST, {"qpt_path": styled["qpt_path"]})
            saved = next(item for item in listed["items"] if item["id"] == rule["id"])
            assert saved["box_mm"] == pytest.approx(moved, abs=1e-4)
            assert saved["style"] == {"stroke_color": "#4488cc", "stroke_width_mm": 0.7}
            assert (await compare(styled["qpt_path"]))["pixel"] != after["pixel"]

            picture = next(item for item in items.values() if item["type"] == "picture")
            x, y, w, h = picture["box_mm"]
            moved = [x + 1, y - 1, w + 1, h + 1]
            result = await call(
                gis,
                ADJUST,
                {
                    "qpt_path": source_path,
                    "expected_sha256": listing["qpt_sha256"],
                    "element_id": picture["id"],
                    "box_mm": moved,
                    "output_name": "picture",
                },
            )
            assert result["item"]["box_mm"] == pytest.approx(moved, abs=1e-4)
            selector = f'.//LayoutItem[@id="{picture["id"]}"]'
            originals = ET.fromstring(original)
            adjusted = ET.parse(tmp_path / result["qpt_path"])
            assert adjusted.find(selector).get("file") == originals.find(selector).get("file")
            assert (await compare(result["qpt_path"]))["pixel"] != before["pixel"]

    asyncio.run(verify())
