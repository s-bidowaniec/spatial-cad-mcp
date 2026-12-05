"""Qualify the LAS worker through the GIS server and CLI."""

import asyncio
import json
import subprocess
import sys

import laspy

from .las_fixtures import make_cloud, patch
from .test_stdio import call, connect


def test_las_mcp_and_cli(commands, tmp_path, monkeypatch):
    legacy = tmp_path / "legacy.las"
    compressed = tmp_path / "points.laz"
    make_cloud(legacy=True).write(legacy)
    make_cloud().write(compressed)
    patch(legacy, 107, "<I", (1 << 32) - 1)
    original = legacy.read_bytes()
    monkeypatch.setenv("MCP_CAD_LAS_PYTHON", sys.executable)
    monkeypatch.setenv("MCP_CAD_WORKSPACE_ROOT", str(tmp_path))
    (tmp_path / "truncated.las").write_bytes(original[:-1])

    async def workflow():
        async with connect(commands, "mcp-gis", tmp_path) as gis:
            tools = {tool.name: tool.inputSchema for tool in (await gis.list_tools()).tools}
            for name in ("gis_las_inspect", "gis_las_summary", "gis_las_repair_header"):
                assert tools[name]["additionalProperties"] is False
            args = {"las_path": legacy.name}
            inspected = await call(gis, "gis_las_inspect", args)
            assert inspected["point_count"] == 5
            assert inspected["legacy_count_saturated"] is True
            assert inspected["crs"]["epsg"] == 32632
            assert (await call(gis, "gis_las_inspect", {"las_path": compressed.name}))[
                "format"
            ] == "laz"
            summary = await call(gis, "gis_las_summary", {**args, "chunk_size": 2})
            assert summary["classification_counts"] == {"1": 1, "2": 2, "3": 1, "5": 1}
            assert summary["return_number_counts"] == {"1": 3, "2": 2}
            assert summary == await call(
                gis, "gis_las_summary", {"las_path": compressed.name, "chunk_size": 1}
            )
            await call(gis, "gis_las_summary", {**args, "chunk_size": 0}, "invalid_input")
            await call(gis, "gis_las_inspect", {"las_path": "../legacy.las"}, "path_traversal")
            await call(
                gis,
                "gis_las_repair_header",
                {"las_path": compressed.name, "output_name": "compressed.las"},
                "las_repair_unsupported",
            )
            await call(
                gis,
                "gis_las_repair_header",
                {"las_path": "truncated.las", "output_name": "partial.las"},
                "las_record_length_mismatch",
            )

            repair_args = {**args, "output_name": "fixed.las", "chunk_size": 2}
            copies = await asyncio.gather(
                *(gis.call_tool("gis_las_repair_header", repair_args) for _ in range(2))
            )
            (repaired,) = [
                result.structuredContent["data"] for result in copies if not result.isError
            ]
            (failed,) = [result.structuredContent["error"] for result in copies if result.isError]
            assert failed["code"] == "output_exists"
            assert repaired["verified_point_records"] == 5
            assert repaired["output_path"] == "outputs/fixed.las"
            assert legacy.read_bytes() == original
            assert sorted(path.name for path in (tmp_path / "outputs").iterdir()) == ["fixed.las"]
            assert laspy.read(tmp_path / repaired["output_path"]).header.point_count == 5
            return summary

    expected = asyncio.run(workflow())
    result = subprocess.run(  # noqa: S603 - qualification uses the locally built server
        [*commands["mcp-gis"], "las-summary", compressed.name, "--chunk-size", "8"],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    assert json.loads(result.stdout)["data"] == expected


def test_las_repair_refuses_output_symlink(commands, tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (workspace / "outputs").symlink_to(outside, target_is_directory=True)
    file = workspace / "legacy.las"
    make_cloud(legacy=True).write(file)
    patch(file, 107, "<I", (1 << 32) - 1)
    monkeypatch.setenv("MCP_CAD_LAS_PYTHON", sys.executable)
    monkeypatch.setenv("MCP_CAD_WORKSPACE_ROOT", str(workspace))
    result = subprocess.run(  # noqa: S603 - qualification uses the locally built server
        [*commands["mcp-gis"], "las-repair-header", file.name, "fixed.las"],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert result.returncode == 1
    assert json.loads(result.stdout)["error"]["code"] == "path_outside_workspace"
    assert not list(outside.iterdir())
