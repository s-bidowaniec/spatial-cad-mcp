"""Qualify exact slope/terrain contacts through the mesh MCP stdio server."""

import asyncio
import json
from pathlib import Path

import pytest

from .test_stdio import call, connect

DAYLIGHT = "cadmesh_daylight_line"


def terrain_strip(path: Path, rows: list[tuple[float, float]]) -> bytes:
    """Make a triangulated strip, constant in X at each given (Y, Z)."""
    vertices = [f"v {x} {y} {z}" for y, z in rows for x in (0, 10)]
    faces = [
        face
        for i in range(1, len(vertices) - 1, 2)
        for face in (f"f {i} {i + 1} {i + 3}", f"f {i} {i + 3} {i + 2}")
    ]
    data = ("\n".join(vertices + faces) + "\n").encode("ascii")
    path.write_bytes(data)
    return data


def daylight_args() -> dict:
    return {
        "mesh_path": "terrain.obj",
        "start_polyline": [[0, 0, -1], [10, 0, 1]],
        "cut_ratio": 2,
        "fill_ratio": 3,
        "direction": "both",
    }


def _assert_geojson_export(tmp_path):
    result = json.loads((tmp_path / "outputs/catch.geojson").read_bytes())
    assert result["type"] == "FeatureCollection"
    assert [feature["properties"]["side"] for feature in result["features"]] == ["left", "right"]
    for feature in result["features"]:
        assert feature["geometry"]["type"] == "LineString"
        assert len(feature["geometry"]["coordinates"]) == len(feature["properties"]["distances"])


def test_daylight_cut_fill_and_exports(commands, tmp_path):
    source = tmp_path / "terrain.obj"
    original = terrain_strip(source, [(-10, 0), (10, 0)])

    async def workflow():
        async with (
            connect(commands, "mcp-mesh", tmp_path) as mesh,
            connect(commands, "mcp-dxf", tmp_path) as dxf,
        ):
            summary = await call(mesh, "cadmesh_summary", {"mesh_path": source.name})
            assert (summary["vertex_count"], summary["triangle_count"]) == (4, 2)
            tool = next(tool for tool in (await mesh.list_tools()).tools if tool.name == DAYLIGHT)
            assert (
                tool.inputSchema["additionalProperties"] is False
                and tool.outputSchema["type"] == "object"
            )
            args = daylight_args()
            result = await call(mesh, DAYLIGHT, {**args, "output_name": "catch.geojson"})
            assert result["no_contact_count"] == 0
            assert result["output_path"] == "outputs/catch.geojson"
            for piece in result["pieces"]:
                a, b = piece["vertices"]
                assert a["station"] < b["station"]
            for side, sign in (("left", 1), ("right", -1)):
                vertices = [
                    vertex
                    for piece in result["pieces"]
                    if piece["side"] == side
                    for vertex in piece["vertices"]
                ]
                assert {0, 5, 10} <= {round(vertex["station"], 10) for vertex in vertices}
                for vertex in vertices:
                    x = vertex["station"]
                    distance = max(2 * (1 - x / 5), 3 * (x / 5 - 1))
                    assert vertex["distance"] == pytest.approx(distance)
                    assert vertex["point"] == pytest.approx([x, sign * distance, 0])
            page = await mesh.call_tool(DAYLIGHT, {**args, "limit": 1})
            assert page.structuredContent["data"]["pieces"] == result["pieces"][:1]
            pagination = page.structuredContent["meta"]["pagination"]
            assert pagination["next_offset"] == 1
            assert pagination["total"] == len(result["pieces"])

            dxf_args = {**args, "output_name": "catch.dxf", "limit": 1}
            replies = await asyncio.gather(*(mesh.call_tool(DAYLIGHT, dxf_args) for _ in range(2)))
            assert sorted(reply.isError for reply in replies) == [False, True]
            failure = next(reply for reply in replies if reply.isError)
            assert failure.structuredContent["error"]["code"] == "output_exists"
            path = "outputs/catch.dxf"
            summary = await call(dxf, "dxf_summary", {"dxf_path": path})
            assert summary["total_entities"] == 2
            assert summary["insunits_code"] == 0
            assert summary["extents"]["min"] == pytest.approx([0, -3, 0])
            assert summary["extents"]["max"] == pytest.approx([10, 3, 0])
            await call(mesh, DAYLIGHT, {**args, "output_name": "catch.dxf"}, "output_exists")

    asyncio.run(workflow())
    assert source.read_bytes() == original
    _assert_geojson_export(tmp_path)


def test_daylight_narrow_ridge_and_search_limit(commands, tmp_path):
    terrain_strip(tmp_path / "terrain.obj", [(0, 0), (1, 0), (1.00001, 2), (1.00002, 0), (10, 0)])
    args = {
        **daylight_args(),
        "start_polyline": [[0, 0, 3], [10, 0, 3]],
        "fill_ratio": 1,
        "direction": "left",
    }

    async def workflow():
        async with connect(commands, "mcp-mesh", tmp_path) as mesh:
            await call(mesh, "cadmesh_summary", {"mesh_path": args["mesh_path"]})
            result = await call(mesh, DAYLIGHT, args)
            expected = 1 + 2 / 200001
            assert result["no_contact_count"] == 0
            for piece in result["pieces"]:
                for vertex in piece["vertices"]:
                    assert vertex["distance"] == pytest.approx(expected, abs=1e-10)
                    assert vertex["point"] == pytest.approx(
                        [vertex["station"], expected, 3 - expected]
                    )
            miss = await call(mesh, DAYLIGHT, {**args, "max_distance": 1})
            assert miss["contact_count"] == 0
            assert {piece["status"] for piece in miss["pieces"]} == {"search_limit"}
            miss = await call(mesh, DAYLIGHT, {**args, "direction": "right"})
            assert miss["contact_count"] == 0
            assert {piece["status"] for piece in miss["pieces"]} == {"terrain_gap"}

    asyncio.run(workflow())


def test_daylight_isolated_first_contact(commands, tmp_path):
    xs = [0, 4.99999, 5, 5.00001, 10]
    ys = [0, 1, 1.00001, 1.00002, 6]
    vertices = [f"v {x} {y} {3 - y if x == 5 and y == 1.00001 else 0}" for y in ys for x in xs]
    faces = [
        face
        for row in range(len(ys) - 1)
        for col in range(len(xs) - 1)
        for a in [row * len(xs) + col + 1]
        for b in [a + len(xs)]
        for face in (f"f {a} {a + 1} {b + 1}", f"f {a} {b + 1} {b}")
    ]
    (tmp_path / "terrain.obj").write_text("\n".join(vertices + faces), encoding="ascii")
    args = {
        **daylight_args(),
        "start_polyline": [[0, 0, 3], [10, 0, 3]],
        "fill_ratio": 1,
        "direction": "left",
        "output_name": "tangent.geojson",
    }

    async def workflow():
        async with connect(commands, "mcp-mesh", tmp_path) as mesh:
            await call(mesh, "cadmesh_summary", {"mesh_path": args["mesh_path"]})
            result = await call(mesh, DAYLIGHT, args)
            assert result["no_contact_count"] == 0
            points = [
                piece["vertices"][0] for piece in result["pieces"] if piece["kind"] == "point"
            ]
            assert len(points) == 1
            assert points[0]["point"] == pytest.approx([5, 1.00001, 1.99999])
            assert points[0]["distance"] == pytest.approx(1.00001)
            for piece in result["pieces"]:
                if piece["kind"] == "span":
                    for vertex, key in zip(
                        piece["vertices"], ["start_inclusive", "end_inclusive"], strict=True
                    ):
                        assert vertex["distance"] == pytest.approx(3)
                        assert piece[key] == (vertex["station"] != 5)

    asyncio.run(workflow())
    output = json.loads((tmp_path / "outputs/tangent.geojson").read_bytes())
    assert [feature["geometry"]["type"] for feature in output["features"]] == [
        "LineString",
        "Point",
        "LineString",
    ]


def test_daylight_stops_before_terrain_step(commands, tmp_path):
    terrain_strip(tmp_path / "terrain.obj", [(0, 0), (1, 0), (1, 1), (10, 1)])
    args = {
        **daylight_args(),
        "start_polyline": [[0, 0, 3], [10, 0, 3]],
        "fill_ratio": 1,
        "direction": "left",
    }

    async def workflow():
        async with connect(commands, "mcp-mesh", tmp_path) as mesh:
            await call(mesh, "cadmesh_summary", {"mesh_path": args["mesh_path"]})
            result = await call(mesh, DAYLIGHT, args)
            assert result["contact_count"] == 0
            assert {piece["status"] for piece in result["pieces"]} == {"terrain_step"}

    asyncio.run(workflow())


def test_daylight_bent_start_on_sloping_terrain(commands, tmp_path):
    corners = [(-6, -6), (12, -6), (12, 12), (-6, 12)]
    vertices = [f"v {x} {y} {0.1 * x + 0.2 * y}" for x, y in corners]
    (tmp_path / "terrain.obj").write_text(
        "\n".join([*vertices, "f 1 2 3", "f 1 3 4"]), encoding="ascii"
    )
    args = {
        **daylight_args(),
        "start_polyline": [[0, 0, 3], [6, 0, 3], [6, 6, 3]],
        "fill_ratio": 1,
        "direction": "left",
    }

    async def workflow():
        async with connect(commands, "mcp-mesh", tmp_path) as mesh:
            await call(mesh, "cadmesh_summary", {"mesh_path": args["mesh_path"]})
            result = await call(mesh, DAYLIGHT, args)
            assert result["no_contact_count"] == 0
            assert {piece["segment_index"] for piece in result["pieces"]} == {0, 1}
            for piece in result["pieces"]:
                for vertex in piece["vertices"]:
                    station = vertex["station"]
                    if piece["segment_index"] == 0:
                        distance = (3 - 0.1 * station) / 1.2
                        expected = [station, distance, 3 - distance]
                    else:
                        distance = (2.4 - 0.2 * station) / 0.9
                        expected = [6 - distance, station, 3 - distance]
                    assert vertex["distance"] == pytest.approx(distance)
                    assert vertex["point"] == pytest.approx(expected)

    asyncio.run(workflow())


def test_daylight_refusals(commands, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    original = terrain_strip(root / "terrain.obj", [(-10, 0), (10, 0)])
    outside = tmp_path / "outside.obj"
    outside.write_bytes(original)
    (root / "escape.obj").symlink_to(outside)
    args = daylight_args()

    async def workflow():
        async with connect(commands, "mcp-mesh", root) as mesh:
            await call(mesh, "cadmesh_summary", {"mesh_path": args["mesh_path"]})
            for overrides, code in (
                ({"cut_ratio": 0}, "invalid_input"),
                ({"direction": "up"}, "invalid_input"),
                ({"unexpected": True}, "invalid_input"),
                ({"max_distance": -1}, "invalid_input"),
                ({"start_polyline": [[0, 0, 0], [0, 0, 1]]}, "invalid_input"),
                ({"mesh_path": "missing.obj"}, "file_not_found"),
                ({"mesh_path": "../outside.obj"}, "path_traversal"),
                ({"mesh_path": str(outside)}, "path_outside_workspace"),
                ({"mesh_path": "escape.obj"}, "path_outside_workspace"),
                ({"output_name": "../escape.geojson"}, "path_traversal"),
                ({"output_name": "wrong.txt"}, "invalid_input"),
            ):
                await call(mesh, DAYLIGHT, {**args, **overrides}, code)
            outside_directory = tmp_path / "outside"
            outside_directory.mkdir()
            (root / "outputs").symlink_to(outside_directory, target_is_directory=True)
            await call(
                mesh,
                DAYLIGHT,
                {**args, "output_name": "catch.dxf"},
                "path_outside_workspace",
            )
            assert list(outside_directory.iterdir()) == []

    asyncio.run(workflow())
    assert (root / "terrain.obj").read_bytes() == original
