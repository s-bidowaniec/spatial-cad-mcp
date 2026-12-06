"""Analytical terrain and binary drawing parity over MCP stdio."""

import asyncio
import csv
import struct

import pytest

from .test_stdio import call, connect


def _mesh(path, vertices, faces, isolated=None):
    rows = ["MESH2D"]
    for index, face in enumerate(faces, 1):
        kind = "E3T" if len(face) == 3 else "E4Q"
        rows.append(f"{kind} {index} {' '.join(map(str, face))} 7")
    for index, point in enumerate(vertices, 1):
        rows.append(f"ND {index} {' '.join(map(str, point))}")
    if isolated:
        rows.append(f"ND {len(vertices) + 1} {' '.join(map(str, isolated))}")
    path.write_text("\n".join(rows) + "\n", encoding="ascii")


def test_terrain_summary_ignores_isolated_vertex(commands, tmp_path):
    _mesh(
        tmp_path / "tilted.2dm",
        [(0, 0, 50), (10, 0, 50), (10, 20, 70), (0, 20, 70)],
        [(1, 2, 3, 4)],
        (100, 100, 99),
    )

    async def workflow():
        async with connect(commands, "mcp-mesh", tmp_path) as mesh:
            tilted = await call(mesh, "cadmesh_summary", {"mesh_path": "tilted.2dm"})
            assert (tilted["vertex_count"], tilted["quad_count"], tilted["triangle_count"]) == (
                5,
                1,
                0,
            )
            assert tilted["bbox"]["max"] == [100, 100, 99]
            assert tilted["quality"]["total_area"] == pytest.approx(282.8427)
            assert tilted["terrain"] == {
                "vertex_count": 4,
                "triangle_count": 2,
                "bbox": {"min": [0, 0, 50], "max": [10, 20, 70]},
                "projected_area": 200,
            }

    asyncio.run(workflow())


@pytest.mark.parametrize(("rim_height", "fill_volume"), [(50.004, 100.2), (50, 100)])
def test_surface_quantities_and_equal_rim(commands, tmp_path, rim_height, fill_volume):
    a = [(x, y, 50) for y in (0, 20) for x in (0, 5, 10)]
    b = [(x, y, 52 if x == 10 else rim_height) for x, y, _ in a]
    faces = [(1, 2, 5, 4), (2, 3, 6, 5)]
    _mesh(tmp_path / "a.2dm", a, faces)
    _mesh(tmp_path / "b.2dm", b, faces)
    _mesh(
        tmp_path / "split.2dm",
        [*b, (5, 10, rim_height), (10, 10, 52)],
        [faces[0], (2, 3, 8, 7), (7, 8, 6, 5)],
    )
    for name, shift in [("partial", 5), ("touch", 10)]:
        _mesh(tmp_path / f"{name}.2dm", [(x + shift, y, 52) for x, y, _ in a], faces)

    async def workflow():
        async with connect(commands, "mcp-mesh", tmp_path) as mesh:
            await call(mesh, "cadmesh_summary", {"mesh_path": "a.2dm"})
            options = {"surface_a_path": "a.2dm", "surface_b_path": "b.2dm"}
            rim = await call(
                mesh, "cadmesh_volumes_intersect", {**options, "output_dxf_name": "rim.dxf"}
            )
            assert rim["report"]["zero_line_count"] == 1
            assert rim["report"]["zero_line_length_2d"] == 20
            assert rim["report"]["coplanar_area"] == 100
            assert rim["report"]["fill_volume"] == fill_volume
            split = await call(
                mesh,
                "cadmesh_volumes_intersect",
                {**options, "surface_b_path": "split.2dm", "output_dxf_name": "split-rim.dxf"},
            )
            for key in ("zero_line_count", "zero_line_length_2d", "coplanar_area", "fill_volume"):
                assert split["report"][key] == rim["report"][key]
            same = await call(
                mesh, "cadmesh_volumes_intersect", {**options, "surface_b_path": "a.2dm"}
            )
            assert same["report"]["zero_line_count"] == 0
            partial = await call(
                mesh,
                "cadmesh_volumes_intersect",
                {**options, "surface_b_path": "partial.2dm", "output_csv_name": "volumes.csv"},
            )
            assert partial["output_csv_path"] == "outputs/volumes.csv"
            expected = {
                "surface_a_area": 200,
                "surface_b_area": 200,
                "exclusive_a_area": 100,
                "exclusive_b_area": 100,
                "common_area": 100,
                "fill_area": 100,
                "cut_volume": 0,
                "fill_volume": 200,
                "net_volume": 200,
            }
            assert expected == {key: partial["report"][key] for key in expected}
            with (tmp_path / partial["output_csv_path"]).open(encoding="ascii") as output:
                (row,) = csv.DictReader(output)
            assert expected == {key: float(row[key]) for key in expected}
            await call(
                mesh,
                "cadmesh_volumes_intersect",
                {**options, "output_csv_name": "volumes.csv", "output_dxf_name": "unwritten.dxf"},
                "output_exists",
            )
            touch = await call(
                mesh, "cadmesh_volumes_intersect", {**options, "surface_b_path": "touch.2dm"}
            )
            assert touch["report"]["common_area"] == 0
            assert touch["report"]["exclusive_a_area"] == 200
            await call(
                mesh,
                "cadmesh_volumes_intersect",
                {
                    **options,
                    "surface_b_path": "touch.2dm",
                    "output_csv_name": "unwritten.csv",
                    "output_dxf_name": "unwritten.dxf",
                    "require_overlap": True,
                },
                "invalid_input",
            )
            assert not list((tmp_path / "outputs").glob("unwritten.*"))

        async with connect(commands, "mcp-dxf", tmp_path) as dxf:
            for result in (rim, split):
                drawing = await call(dxf, "dxf_summary", {"dxf_path": result["output_path"]})
                assert drawing["extents"] == {"min": [5, 0, 50], "max": [5, 20, 50]}

    asyncio.run(workflow())


def test_cut_terrain_inputs_and_empty_preview(commands, tmp_path):
    _mesh(tmp_path / "slope.2dm", [(0, 0, 0), (4, 0, 4), (0, 4, 0)], [(1, 2, 3)])
    (tmp_path / "slope.csv").write_text("x,y,z\n0,0,0\n4,0,4\n0,4,0\n", encoding="ascii")
    (tmp_path / "slope.asc").write_text(
        "ncols 3\nnrows 2\nxllcorner 0\nyllcorner 0\ncellsize 1\nNODATA_value -9999\n"
        "0 1 -9999\n0 1 2\n",
        encoding="ascii",
    )
    pairs = [(0, "SECTION"), (2, "ENTITIES")]
    for x, y, z in [(0, 0, 0), (4, 0, 4), (4, 4, 0), (0, 4, 4)]:
        pairs.extend([(0, "POINT"), (8, "Terrain"), (10, x), (20, y), (30, z)])
    pairs.extend(
        [
            (0, "LINE"),
            (8, "Terrain"),
            (10, 0),
            (20, 0),
            (30, 0),
            (11, 4),
            (21, 4),
            (31, 0),
            (0, "POINT"),
            (8, "Ignore"),
            (10, 2),
            (20, 2),
            (30, 10),
            (0, "ENDSEC"),
            (0, "EOF"),
        ]
    )
    (tmp_path / "slope.dxf").write_text(
        "".join(f"{code}\n{value}\n" for code, value in pairs), encoding="ascii"
    )

    async def workflow():
        async with connect(commands, "mcp-mesh", tmp_path) as mesh:
            await call(mesh, "cadmesh_summary", {"mesh_path": "slope.2dm"})
            options = {"mesh_path": "slope.csv", "z_level": 2}
            preview = await call(mesh, "cadmesh_cut_plane", options)
            assert "output_path" not in preview
            assert preview["report"]["total_length_3d"] == 2
            assert not (tmp_path / "outputs").exists()
            cut = await call(mesh, "cadmesh_cut_plane", {**options, "output_name": "cut.dxf"})
            assert cut["report"] == preview["report"]
            empty = {"mesh_path": "slope.2dm", "z_level": 5}
            assert (await call(mesh, "cadmesh_cut_plane", empty))["report"]["polyline_count"] == 0
            await call(
                mesh,
                "cadmesh_cut_plane",
                {**empty, "require_nonempty": True, "output_name": "miss.dxf"},
                "invalid_input",
            )
            assert not (tmp_path / "outputs/miss.dxf").exists()
            raster = await call(
                mesh, "cadmesh_cut_plane", {"mesh_path": "slope.asc", "z_level": 1.5}
            )
            assert raster["report"]["total_length_3d"] == 0.5
            raster = await call(
                mesh, "cadmesh_cut_plane", {"mesh_path": "slope.asc", "z_level": 0.5}
            )
            assert raster["report"]["total_length_3d"] == 1
            terrain = await call(
                mesh,
                "cadmesh_cut_plane",
                {
                    "mesh_path": "slope.dxf",
                    "source_layer": "Terrain",
                    "z_level": 0,
                    "require_nonempty": True,
                },
            )
            assert terrain["report"]["polyline_count"] == 1
            assert terrain["report"]["total_length_3d"] == 5.657

        async with connect(commands, "mcp-dxf", tmp_path) as dxf:
            drawing = await call(dxf, "dxf_summary", {"dxf_path": cut["output_path"]})
            assert drawing["extents"] == {"min": [2, 0, 2], "max": [2, 2, 2]}

    asyncio.run(workflow())


@pytest.mark.parametrize("missing", range(4), ids=["nw", "ne", "sw", "se"])
def test_raster_retains_triangle_at_nodata_corner(commands, tmp_path, missing):
    cells = [1, 2, 3, 4]
    cells[missing] = -9999
    (tmp_path / "corner.asc").write_text(
        "ncols 2\nnrows 2\nxllcorner 0\nyllcorner 0\ncellsize 1\nNODATA_value -9999\n"
        f"{cells[0]} {cells[1]}\n{cells[2]} {cells[3]}\n",
        encoding="ascii",
    )

    async def workflow():
        async with connect(commands, "mcp-mesh", tmp_path) as mesh:
            data = await call(mesh, "cadmesh_summary", {"mesh_path": "corner.asc"})
            terrain = data["terrain"]
            assert terrain["vertex_count"] == 3
            assert terrain["triangle_count"] == 1
            assert terrain["projected_area"] == 0.5

    asyncio.run(workflow())


def test_dxf_terrain_mesh_with_proxy_graphics(commands, tmp_path):
    pairs = [
        (0, "SECTION"),
        (2, "ENTITIES"),
        (0, "MESH"),
        (100, "AcDbEntity"),
        (8, "Terrain"),
        (92, 4),
        (310, "DEADBEEF"),
        (100, "AcDbSubDMesh"),
        (71, 2),
        (72, 0),
        (91, 0),
        (92, 3),
    ]
    for x, y, z in [(0, 0, 0), (4, 0, 1), (0, 4, 2)]:
        pairs.extend([(10, x), (20, y), (30, z)])
    pairs.extend(
        [
            (93, 4),
            (90, 3),
            (90, 0),
            (90, 1),
            (90, 2),
            (94, 0),
            (95, 0),
            (90, 0),
            (0, "ENDSEC"),
            (0, "EOF"),
        ]
    )
    (tmp_path / "proxy.dxf").write_text(
        "".join(f"{code}\n{value}\n" for code, value in pairs), encoding="ascii"
    )

    async def workflow():
        async with connect(commands, "mcp-mesh", tmp_path) as mesh:
            data = await call(mesh, "cadmesh_summary", {"mesh_path": "proxy.dxf"})
            assert data["terrain"]["triangle_count"] == 1
            assert data["terrain"]["projected_area"] == 8
            assert data["terrain"]["bbox"] == {"min": [0, 0, 0], "max": [4, 4, 2]}

    asyncio.run(workflow())


@pytest.mark.parametrize(("release", "group_format"), [("AC1009", "<B"), ("AC1027", "<H")])
@pytest.mark.parametrize("leading_comment", [False, True])
def test_binary_dxf_matches_ascii_summary(
    commands, tmp_path, release, group_format, leading_comment
):
    pairs = [
        (0, "SECTION"),
        (2, "HEADER"),
        (9, "$ACADVER"),
        (1, release),
        (9, "$INSUNITS"),
        (70, 6),
        (0, "ENDSEC"),
        (0, "SECTION"),
        (2, "ENTITIES"),
        (0, "LINE"),
        (8, "LINES"),
        (10, 0.0),
        (20, 0.0),
        (30, 0.0),
        (11, 2.0),
        (21, 1.0),
        (31, 3.0),
        (0, "ENDSEC"),
        (0, "EOF"),
    ]
    if leading_comment:
        pairs.insert(0, (999, "leading comment"))
    binary = bytearray(b"AutoCAD Binary DXF\r\n\x1a\0")
    for code, value in pairs:
        if group_format == "<B" and code >= 255:
            binary += struct.pack("<BH", 255, code)
        else:
            binary += struct.pack(group_format, code)
        if isinstance(value, str):
            binary += value.encode("ascii") + b"\0"
        else:
            binary += struct.pack("<d" if isinstance(value, float) else "<h", value)
    (tmp_path / "binary.dxf").write_bytes(binary)
    (tmp_path / "ascii.dxf").write_text(
        "".join(f"{code}\n{value}\n" for code, value in pairs), encoding="ascii"
    )

    async def workflow():
        async with connect(commands, "mcp-dxf", tmp_path) as dxf:
            ascii_summary = await call(dxf, "dxf_summary", {"dxf_path": "ascii.dxf"})
            binary_summary = await call(dxf, "dxf_summary", {"dxf_path": "binary.dxf"})
            assert binary_summary.pop("dxf_path") == "binary.dxf"
            ascii_summary.pop("dxf_path")
            assert binary_summary == ascii_summary
            assert binary_summary["extents"] == {"min": [0, 0, 0], "max": [2, 1, 3]}

    asyncio.run(workflow())
