"""Qualify named closed shells through the shipped mesh stdio server."""

import asyncio
import json
import sqlite3
import struct
from contextlib import closing

import pytest

from .test_stdio import call, connect


async def build_sources(mesh, offset=(0, 0), *, two_solids=True):
    x, y = offset
    # Binary-inexact increments on a small object in a projected coordinate frame.
    lower = [[x, y, 0.125], [x + 4.1234, y, 1], [x + 4.1234, y + 3.2345, 1], [x, y + 3.2345, 0.125]]
    upper = [[a, b, z + 1.2345] for a, b, z in lower]
    result = await call(
        mesh,
        "cadmesh_solid_from_contours",
        {"lower": lower, "upper": upper, "output_name": "a.obj"},
    )
    sources = [{"obj_path": result["output_path"], "name": "block_a"}]
    expected = {"block_a": result["volume"]}
    if two_solids:
        result = await call(
            mesh,
            "cadmesh_solid_from_contours",
            {
                "lower": [
                    [x + a, y + b, z] for a, b, z in [[8, 0, 0], [12, 0, 1], [12, 3, 1], [8, 3, 0]]
                ],
                "upper": [
                    [x + a, y + b, z]
                    for a, b, z in [[9, 0, 2.25], [13, 0, 3.25], [12.5, 3, 3.125], [9.5, 3, 2.375]]
                ],
                "output_name": "b.obj",
            },
        )
        sources.append({"obj_path": result["output_path"], "name": "block_b"})
        expected["block_b"] = result["volume"]
    for source in sources:
        await call(mesh, "cadmesh_summary", {"mesh_path": source["obj_path"]})
    return sources, expected


def assert_metrics(record, volume):
    expected = record["source"]
    got = record["reopened"]
    assert got["edge_incidence"] == 2
    assert got["unique_edges"] == 18
    assert got["watertight"] and got["outward"]
    assert got["vertex_count"] == expected["vertex_count"] == 8
    assert got["face_count"] == expected["face_count"] == 12
    assert got["volume"] == pytest.approx(volume, rel=1e-6)
    for bound in ("min", "max"):
        assert got["bbox"][bound] == pytest.approx(expected["bbox"][bound], abs=1e-5, rel=0)
    assert max(record["max_xyz_error"]) <= 1e-5


def test_solid_exchange_all_formats_and_sections(commands, tmp_path):
    async def workflow():
        async with connect(commands, "mcp-mesh", tmp_path) as mesh:
            assert {"cadmesh_solid_export", "cadmesh_solid_export_qa"} <= {
                tool.name for tool in (await mesh.list_tools()).tools
            }
            sources, volumes = await build_sources(mesh)
            params = {
                "sources": sources,
                "output_names": ["shells.obj", "shells.dxf", "shells.gpkg", "shells.glb"],
                "epsg": 3857,
            }
            report = await call(mesh, "cadmesh_solid_export", params)
            assert report["solid_count"] == 2
            assert report["face_count"] == 24
            assert report["vertex_count"] == 16
            assert {item["format"] for item in report["files"]} == {"obj", "dxf", "gpkg", "glb"}
            for file in report["files"]:
                path = file["output_path"]
                original = (tmp_path / path).read_bytes()
                qa = await call(
                    mesh,
                    "cadmesh_solid_export_qa",
                    {"sources": sources, "export_path": path, "section_plane": [[-1, 1], [14, 1]]},
                )
                assert qa["solid_count"] == 2
                assert {solid["name"] for solid in qa["solids"]} == volumes.keys()
                for solid in qa["solids"]:
                    assert_metrics(solid, volumes[solid["name"]])
                    (line,) = solid["section"]["polylines"]
                    assert line["closed"]
                    assert len(line["points"]) >= 4
                    assert all(p[1] == pytest.approx(1, abs=1e-7) for p in line["points"])
                    assert max(p[2] for p in line["points"]) > min(p[2] for p in line["points"])
                assert (tmp_path / path).read_bytes() == original
            finite = await call(
                mesh,
                "cadmesh_solid_export_qa",
                {
                    "sources": [{"obj_path": "outputs/shells.obj"}],
                    "export_path": "outputs/shells.gpkg",
                    "section_polyline": [[1, 1], [3, 1], [3, 2]],
                },
            )
            a, b = finite["solids"]
            lines = a["section"]["polylines"]
            assert {line["segment_index"] for line in lines} == {0, 1}
            assert b["section"]["polylines"] == []
            for line in lines:
                assert not line["closed"]
                for x, y, _ in line["points"]:
                    if line["segment_index"] == 0:
                        assert 1 <= x <= 3
                        assert y == pytest.approx(1)
                    else:
                        assert x == pytest.approx(3)
                        assert 1 <= y <= 2
            await call(mesh, "cadmesh_solid_export", params, "output_exists")

            with closing(sqlite3.connect(tmp_path / "outputs/shells.gpkg")) as db:
                assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
                assert db.execute(
                    "SELECT geometry_type_name, srs_id, z FROM gpkg_geometry_columns"
                ).fetchone() == ("POLYHEDRALSURFACE", 3857, 1)
                assert db.execute("SELECT COUNT(*) FROM solids").fetchone() == (2,)

    asyncio.run(workflow())


def test_glb_projected_origin_preserves_precision(commands, tmp_path):
    offset = (500_000.123456, 5_600_000.234567)

    async def workflow():
        async with connect(commands, "mcp-mesh", tmp_path) as mesh:
            sources, volumes = await build_sources(mesh, offset)
            await call(
                mesh, "cadmesh_solid_export", {"sources": sources, "output_names": ["local.glb"]}
            )
            report = await call(
                mesh,
                "cadmesh_solid_export_qa",
                {"sources": sources, "export_path": "outputs/local.glb"},
            )
            for solid in report["solids"]:
                assert_metrics(solid, volumes[solid["name"]])
                assert solid["reopened"]["bbox"]["min"][1] == pytest.approx(
                    offset[1], abs=1e-6, rel=0
                )

    asyncio.run(workflow())
    raw = (tmp_path / "outputs/local.glb").read_bytes()
    assert struct.unpack_from("<4sII", raw) == (b"glTF", 2, len(raw))
    size, kind = struct.unpack_from("<I4s", raw, 12)
    assert kind == b"JSON"
    doc = json.loads(raw[20 : 20 + size])
    origin = doc["extras"]["source_origin_xyz"]
    assert origin[:2] == pytest.approx(offset, abs=1e-7, rel=0)
    bin_start = 28 + size
    primitive = doc["meshes"][0]["primitives"][0]
    accessor = doc["accessors"][primitive["attributes"]["POSITION"]]
    view = doc["bufferViews"][accessor["bufferView"]]
    assert accessor["componentType"] == 5126
    gltf_points = list(
        struct.iter_unpack(
            "<fff",
            raw[
                bin_start + view["byteOffset"] : bin_start + view["byteOffset"] + view["byteLength"]
            ],
        )
    )
    assert max(abs(p[2]) for p in gltf_points) < 4
    assert max(p[1] for p in gltf_points) == pytest.approx(2.2345 - origin[2], abs=1e-6)
    assert min(p[2] for p in gltf_points) == pytest.approx(-3.2345, abs=1e-6)


def test_solid_exchange_reports_failures_without_publishing_partial_batch(commands, tmp_path):
    async def workflow():
        async with connect(commands, "mcp-mesh", tmp_path) as mesh:
            sources, _ = await build_sources(mesh, two_solids=False)
            await call(
                mesh,
                "cadmesh_solid_export",
                {
                    "sources": sources,
                    "output_names": ["unpublished.obj", "invalid.gpkg"],
                    "epsg": 0,
                },
                "invalid_input",
            )
            assert not (tmp_path / "outputs/unpublished.obj").exists()
            assert not (tmp_path / "outputs/invalid.gpkg").exists()
            await call(
                mesh,
                "cadmesh_solid_export",
                {"sources": sources, "output_names": ["../escape.obj"]},
                "path_traversal",
            )
            await call(
                mesh,
                "cadmesh_solid_export",
                {"sources": sources, "output_names": ["copy.obj", "copy.glb"]},
            )
            output = tmp_path / "outputs"
            original = (output / "copy.obj").read_text().splitlines()
            first_face = next(i for i, line in enumerate(original) if line.startswith("f "))
            (output / "open.obj").write_text(
                "\n".join(original[:first_face] + original[first_face + 1 :])
            )
            reversed_faces = [
                "f " + " ".join(line.split()[1:][::-1]) if line.startswith("f ") else line
                for line in original
            ]
            (output / "inward.obj").write_text("\n".join(reversed_faces))
            raw = (output / "copy.glb").read_bytes()
            (output / "broken.glb").write_bytes(raw[:-1])
            for name, code in [
                ("open.obj", "solid_qa_failed"),
                ("inward.obj", "solid_qa_failed"),
                ("broken.glb", "cannot_open_solid_export"),
            ]:
                await call(
                    mesh,
                    "cadmesh_solid_export_qa",
                    {"sources": sources, "export_path": f"outputs/{name}"},
                    code,
                )
            await call(
                mesh,
                "cadmesh_solid_export_qa",
                {"sources": sources, "export_path": "outputs/copy.glb", "coordinate_tolerance": 0},
                "solid_qa_failed",
            )

    asyncio.run(workflow())
