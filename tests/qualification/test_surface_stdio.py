"""Qualify TIN clipping and polyline profiles through the mesh stdio server."""

import asyncio
from collections import Counter

import pytest

from .test_stdio import call, connect


@pytest.fixture
def plane_mesh(tmp_path):
    path = tmp_path / "plane.2dm"
    path.write_text(
        "MESH2D\nE3T 1 1 2 3 7\nE3T 2 1 3 4 9\nND 1 0 0 3\nND 2 4 0 11\nND 3 4 4 15\nND 4 0 4 7\n",
        encoding="ascii",
    )
    return path


def test_surface_clip_preserves_plane_and_polygon_hole(commands, tmp_path, plane_mesh):
    original = plane_mesh.read_bytes()
    options = {
        "mesh_path": plane_mesh.name,
        "polygon": [[0, 0], [4, 0], [4, 4], [2, 4], [2, 2], [0, 2], [0, 0]],
        "holes": [[[2.5, 0.5], [3.5, 0.5], [3.5, 1.5], [2.5, 1.5]]],
        "output_name": "clipped.2dm",
    }

    async def workflow():
        async with connect(commands, "mcp-mesh", tmp_path) as mesh:
            summary = await call(mesh, "cadmesh_summary", {"mesh_path": plane_mesh.name})
            assert summary["triangle_count"] == 2
            result = await call(mesh, "cadmesh_clip_surface", options)
            assert result["before_faces"] == result["cut_faces"] == 2
            assert result["kept_faces"] == result["discarded_faces"] == 0
            summary = await call(mesh, "cadmesh_summary", {"mesh_path": result["output_path"]})
            assert summary["triangle_count"] == result["after_faces"]
            points = [[1, 3], [3, 1], [3, 3], [1, 1], [2, 3]]
            samples = await call(
                mesh,
                "cadmesh_sample_elevation",
                {"mesh_path": result["output_path"], "points": points},
            )
            assert [row["z"] for row in samples["samples"]] == [None, None, 12, 6, 10]
            await call(mesh, "cadmesh_clip_surface", options, "output_exists")
            retained = await call(
                mesh,
                "cadmesh_clip_surface",
                {
                    "mesh_path": plane_mesh.name,
                    "polygon": [[4, 4], [4, 0], [0, 0]],
                    "output_name": "retained.obj",
                },
            )
            assert retained["kept_faces"] == retained["discarded_faces"] == 1
            assert retained["cut_faces"] == 0
            assert retained["after_faces"] == 1

    asyncio.run(workflow())
    assert plane_mesh.read_bytes() == original
    lines = (tmp_path / "outputs/clipped.2dm").read_text(encoding="ascii").splitlines()
    vertices = {
        int(row[1]): tuple(map(float, row[2:])) for row in map(str.split, lines) if row[0] == "ND"
    }
    faces = [list(map(int, row[2:])) for row in map(str.split, lines) if row[0] == "E3T"]
    assert {face[-1] for face in faces} == {7, 9}
    for x, y, z in vertices.values():
        assert z == pytest.approx(3 + 2 * x + y)
    area = 0.0
    volume = 0.0
    edge_uses = Counter()
    for first, second, third, _material in faces:
        (ax, ay, az), (bx, by, bz), (cx, cy, cz) = (vertices[i] for i in (first, second, third))
        facet_area = abs((bx - ax) * (cy - ay) - (by - ay) * (cx - ax)) / 2
        area += facet_area
        volume += facet_area * (az + bz + cz) / 3
        edge_uses.update(
            tuple(sorted(edge)) for edge in ((first, second), (second, third), (third, first))
        )
    assert area == pytest.approx(11)
    assert volume == pytest.approx(102)
    assert [
        count
        for (a, b), count in edge_uses.items()
        if all(vertices[i][0] == vertices[i][1] for i in (a, b))
    ] == [2, 2]


def test_surface_profile_stations_offsets_and_gaps(commands, tmp_path, plane_mesh):
    async def workflow():
        async with connect(commands, "mcp-mesh", tmp_path) as mesh:
            await call(mesh, "cadmesh_summary", {"mesh_path": plane_mesh.name})
            options = {
                "mesh_path": plane_mesh.name,
                "axis": [[-1, 1], [2, 1], [2, 4.5]],
                "station_start": 100,
                "station_direction": "decreasing",
                "station_spacing": 3,
                "left_offsets": [1],
                "right_offsets": [0.5],
            }
            data = await call(mesh, "cadmesh_sample_profile", options)
            assert data["length"] == 6.5
            assert data["sample_count"] == 12
            assert [
                [row[key] for key in ("station", "offset", "x", "y", "z")]
                for row in data["samples"]
            ] == [
                [100, -1, -1, 0, None],
                [100, 0, -1, 1, None],
                [100, 0.5, -1, 1.5, None],
                [97, -1, 3, 1, 10],
                [97, 0, 2, 1, 8],
                [97, 0.5, 1.5, 1, 7],
                [94, -1, 3, 4, 13],
                [94, 0, 2, 4, 11],
                [94, 0.5, 1.5, 4, 10],
                [93.5, -1, 3, 4.5, None],
                [93.5, 0, 2, 4.5, None],
                [93.5, 0.5, 1.5, 4.5, None],
            ]
            page = await call(mesh, "cadmesh_sample_profile", {**options, "limit": 4, "offset": 2})
            assert page["samples"] == data["samples"][2:6]
            capped = await mesh.call_tool(
                "cadmesh_sample_profile", {**options, "station_spacing": 0.01, "limit": 500}
            )
            assert not capped.isError
            pagination = capped.structuredContent["meta"]["pagination"]
            assert pagination["returned"] == pagination["next_offset"] == 200
            assert pagination["total"] == 1953
            forward = await call(
                mesh, "cadmesh_sample_profile", {**options, "station_direction": "increasing"}
            )
            assert forward["samples"][3] == {"station": 103, "offset": -1, "x": 1, "y": 1, "z": 6}

    asyncio.run(workflow())
    assert not (tmp_path / "outputs").exists()


def test_surface_operation_refusals(commands, tmp_path, plane_mesh):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = workspace / plane_mesh.name
    source.write_bytes(plane_mesh.read_bytes())
    (workspace / "escape.2dm").symlink_to(plane_mesh)
    clip = {
        "mesh_path": source.name,
        "polygon": [[0, 0], [4, 0], [0, 4]],
        "output_name": "clip.obj",
    }
    profile = {
        "mesh_path": source.name,
        "axis": [[0, 0], [4, 4]],
        "station_start": 0,
        "station_direction": "increasing",
        "station_spacing": 1,
    }

    async def workflow():
        async with connect(commands, "mcp-mesh", workspace) as mesh:
            await call(mesh, "cadmesh_summary", {"mesh_path": source.name})
            tools = {tool.name for tool in (await mesh.list_tools()).tools}
            assert {"cadmesh_clip_surface", "cadmesh_sample_profile"} <= tools
            for name, options in (
                ("cadmesh_clip_surface", clip),
                ("cadmesh_sample_profile", profile),
            ):
                for path, code in (
                    ("missing.2dm", "file_not_found"),
                    ("../plane.2dm", "path_traversal"),
                    ("escape.2dm", "path_outside_workspace"),
                    (str(plane_mesh), "path_outside_workspace"),
                ):
                    await call(mesh, name, {**options, "mesh_path": path}, code)
            for update, code in (
                ({"polygon": [[0, 0], [4, 4], [0, 4], [4, 0]]}, "invalid_input"),
                ({"polygon": [[4, 0], [5, 0], [4, 4]]}, "invalid_input"),
                ({"output_name": "clip.stl"}, "unsupported_format"),
                ({"output_name": "../clip.obj"}, "path_traversal"),
            ):
                await call(mesh, "cadmesh_clip_surface", {**clip, **update}, code)
            for update in (
                {"station_spacing": 0},
                {"axis": [[0, 0], [0, 0]]},
                {"right_offsets": [-1]},
            ):
                await call(mesh, "cadmesh_sample_profile", {**profile, **update}, "invalid_input")
            output = workspace / "outputs"
            assert not output.exists() or not list(output.iterdir())
            output.mkdir(exist_ok=True)
            output.rmdir()
            output.symlink_to(tmp_path, target_is_directory=True)
            await call(mesh, "cadmesh_clip_surface", clip, "path_outside_workspace")

    asyncio.run(workflow())
    assert source.read_bytes() == plane_mesh.read_bytes()
    assert not (tmp_path / "clip.obj").exists()
