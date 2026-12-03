"""Qualify server startup, discovery, and legacy CAD workflows over stdio."""

import asyncio
import json
import os
import subprocess
from pathlib import Path

import pytest
from mcp import ClientSession

from mcp_cad_core import WORKSPACE_ROOT_ENV

from .test_stdio import connect, result_envelope

SERVERS = [
    ("mcp-ifc", "ifc_", "ifc_path", "model.ifc"),
    ("mcp-dxf", "dxf_", "dxf_path", "drawing.dxf"),
    ("mcp-gis", "gis_", "dataset_path", "features.geojson"),
    ("mcp-hdm", "hdm_", "hdm_path", "design.2dm"),
    ("mcp-mesh", "cadmesh_", "mesh_path", "design.2dm"),
]


async def _ok(client: ClientSession, tool: str, **arguments) -> dict:
    envelope = result_envelope(await client.call_tool(tool, arguments), success=True)
    assert isinstance(envelope["meta"], dict)
    assert isinstance(envelope["data"], dict)
    return envelope["data"]


async def _error(client: ClientSession, tool: str, code: str, **arguments) -> None:
    error = result_envelope(await client.call_tool(tool, arguments), success=False)["error"]
    assert error["code"] == code
    assert error["message"]
    assert error["retryable"] is False


def _write_dxf(path: Path, *entities: str) -> None:
    path.write_text(
        "0\nSECTION\n2\nENTITIES\n" + "".join(entities) + "0\nENDSEC\n0\nEOF\n",
        encoding="ascii",
    )


def _write_surface(path: Path, *, left_z: int, right_z: int) -> None:
    path.write_text(
        "MESH2D\nE3T 1 1 2 3 1\nE3T 2 1 3 4 1\n"
        f"ND 1 0 0 {left_z}\nND 2 2 0 {right_z}\n"
        f"ND 3 2 2 {right_z}\nND 4 0 2 {left_z}\n",
        encoding="ascii",
    )


@pytest.fixture
def fixtures(workspace: Path, ifc_path: Path) -> Path:
    """Create the small inputs used by the five stdio servers."""
    assert ifc_path.parent == workspace
    _write_surface(workspace / "design.2dm", left_z=-1, right_z=1)
    _write_dxf(
        workspace / "drawing.dxf",
        "0\nLINE\n5\nA\n8\nTEST\n10\n1\n20\n2\n30\n3\n11\n4\n21\n6\n31\n8\n",
        "0\nPOINT\n5\nB\n8\nTEST\n10\n20\n20\n20\n30\n0\n",
    )
    feature = {
        "type": "Feature",
        "properties": {"name": "sample"},
        "geometry": {"type": "Point", "coordinates": [2, 3]},
    }
    (workspace / "features.geojson").write_text(
        json.dumps({"type": "FeatureCollection", "features": [feature]}), encoding="utf-8"
    )
    return workspace


@pytest.mark.parametrize("server", [name for name, *_ in SERVERS])
@pytest.mark.parametrize("configure_workspace", [False, True], ids=["unset", "file"])
def test_invalid_workspace_refused(commands, server, configure_workspace, tmp_path) -> None:
    env = os.environ.copy()
    env.pop(WORKSPACE_ROOT_ENV, None)
    if configure_workspace:
        not_a_directory = tmp_path / "workspace-file"
        not_a_directory.touch()
        env[WORKSPACE_ROOT_ENV] = str(not_a_directory)
    result = subprocess.run(
        commands[server], env=env, input="", capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 2, result.stderr
    assert result.stdout == ""
    assert WORKSPACE_ROOT_ENV in result.stderr


@pytest.mark.parametrize("server,prefix,path_key,input_name", SERVERS)
def test_registry_summary_and_path_errors(commands, fixtures, server, prefix, path_key, input_name):
    async def run() -> None:
        async with connect(commands, server, fixtures) as client:
            tools = (await client.list_tools()).tools
            names = {tool.name for tool in tools}
            summary_tool = f"{prefix}summary"
            assert summary_tool in names
            for tool in tools:
                if server == "mcp-mesh" and tool.name.startswith("mesh_"):
                    assert f"cad{tool.name}" in names
                    assert (tool.description or "").startswith("DEPRECATED alias")
                else:
                    assert tool.name.startswith(prefix)

            data = await _ok(client, summary_tool, **{path_key: input_name})
            match server:
                case "mcp-ifc":
                    assert data["total_products"] == 4
                    assert {row["ifc_class"]: row["count"] for row in data["class_counts"]} == {
                        "IfcDoor": 1,
                        "IfcSite": 1,
                        "IfcWall": 2,
                    }
                case "mcp-dxf":
                    assert (data["total_entities"], data["total_layers"]) == (2, 1)
                case "mcp-gis":
                    assert data["layer_count"] == 1
                    assert data["layers"][0]["feature_count"] == 1
                case "mcp-hdm":
                    assert (data["node_count"], data["element_count"]) == (4, 2)
                case "mcp-mesh":
                    assert (data["vertex_count"], data["triangle_count"], data["part_count"]) == (
                        4,
                        2,
                        1,
                    )

            outside = fixtures.parent / input_name
            outside.write_bytes((fixtures / input_name).read_bytes())
            for path, code in [
                (f"../{input_name}", "path_traversal"),
                (str(outside.resolve()), "path_outside_workspace"),
                (f"missing-{input_name}", "file_not_found"),
            ]:
                await _error(client, summary_tool, code, **{path_key: path})

            if server == "mcp-ifc":
                (fixtures / "invalid.ifc").write_text("not IFC", encoding="ascii")
                await _error(client, summary_tool, "cannot_open_ifc", ifc_path="invalid.ifc")
            else:
                unsupported = "binary.dxf" if server == "mcp-dxf" else "unsupported.dat"
                (fixtures / unsupported).write_bytes(b"AutoCAD Binary DXF\r\n\x1a\0")
                await _error(client, summary_tool, "unsupported_format", **{path_key: unsupported})

    asyncio.run(run())


def test_dxf_slice_round_trip(commands, fixtures):
    async def run() -> None:
        source = "drawing.dxf"
        original = (fixtures / source).read_bytes()
        async with connect(commands, "mcp-dxf", fixtures) as client:
            await _ok(client, "dxf_summary", dxf_path=source)
            before = await _ok(client, "dxf_query_entities", dxf_path=source, entity_type="LINE")
            arguments = {"dxf_path": source, "bbox": [0, 0, 10, 10], "output_name": "slice.dxf"}
            assert not (fixtures / "outputs/slice.dxf").exists()
            exported = await _ok(client, "dxf_export_slice", **arguments)
            output = exported["output_path"]
            assert output == "outputs/slice.dxf"
            assert (exported["before_entities"], exported["after_entities"]) == (2, 1)
            assert (await _ok(client, "dxf_summary", dxf_path=output))["total_entities"] == 1
            after = await _ok(client, "dxf_query_entities", dxf_path=output)
            assert before["entities"] == after["entities"]
            (line,) = after["entities"]
            assert line["bbox"] == {"min": [1, 2, 3], "max": [4, 6, 8]}
            assert line["vertex_count"] == 2
            written = (fixtures / output).read_bytes()
            await _error(client, "dxf_export_slice", "output_exists", **arguments)
            assert (fixtures / output).read_bytes() == written
        assert (fixtures / source).read_bytes() == original

    asyncio.run(run())


def test_gis_geojson_round_trip(commands, fixtures):
    async def run() -> None:
        source = "features.geojson"
        original = (fixtures / source).read_bytes()
        async with connect(commands, "mcp-gis", fixtures) as client:
            await _ok(client, "gis_summary", dataset_path=source)
            before = await _ok(client, "gis_query_features", dataset_path=source)
            exported = await _ok(
                client,
                "gis_export_bbox",
                dataset_path=source,
                bbox=[1, 2, 3, 4],
                output_name="clip.geojson",
            )
            output = exported["output_path"]
            assert output == "outputs/clip.geojson"
            assert (exported["before_features"], exported["after_features"]) == (1, 1)
            await _ok(client, "gis_summary", dataset_path=output)
            after = await _ok(client, "gis_query_features", dataset_path=output)
            assert before["features"] == after["features"]
            (feature,) = after["features"]
            assert feature["bbox"] == {"min": [2, 3], "max": [2, 3]}
            assert feature["properties"] == {"name": "sample"}
        assert (fixtures / source).read_bytes() == original

    asyncio.run(run())


def test_mesh_analytic_surface(commands, fixtures):
    async def run() -> None:
        _write_surface(fixtures / "flat.2dm", left_z=0, right_z=0)
        async with connect(commands, "mcp-mesh", fixtures) as client:
            arguments = {"mesh_path": "design.2dm"}
            await _ok(client, "cadmesh_summary", **arguments)
            sampled = await _ok(
                client, "cadmesh_sample_elevation", **arguments, points=[[0.5, 1], [1.5, 1], [3, 1]]
            )
            assert sampled["hit_count"] == 2
            assert [sample["z"] for sample in sampled["samples"]] == [-0.5, 0.5, None]
            section = await _ok(
                client, "cadmesh_section_line", **arguments, start=[0, 1], end=[2, 1], samples=5
            )
            assert [sample["station"] for sample in section["profile"]] == [0, 0.5, 1, 1.5, 2]
            assert [sample["z"] for sample in section["profile"]] == [-1, -0.5, 0, 0.5, 1]
            assert section["stats"] == {
                "length": 2,
                "sample_count": 5,
                "hit_count": 5,
                "min_z": -1,
                "max_z": 1,
                "mean_z": 0,
            }
            await _ok(client, "cadmesh_summary", mesh_path="flat.2dm")
            surfaces = {
                "surface_a_path": "flat.2dm",
                "surface_b_path": "design.2dm",
                "height_tolerance": 0,
            }
            volumes = await _ok(client, "cadmesh_volumes_intersect", **surfaces)
            assert not (fixtures / "outputs").exists()
            # zB - zA = x - 1 on [0, 2]². Each half is a unit-height wedge of area 2.
            report = volumes["report"]
            for key, expected in {
                "common_area": 4,
                "fill_area": 2,
                "cut_area": 2,
                "coplanar_area": 0,
                "fill_volume": 1,
                "cut_volume": 1,
                "net_volume": 0,
                "dz_min": -1,
                "dz_max": 1,
                "zero_line_length_2d": 2,
            }.items():
                assert report[key] == pytest.approx(expected)
            intersection = await _ok(
                client, "cadmesh_volumes_intersect", **surfaces, output_dxf_name="zero.dxf"
            )
            assert intersection["output_path"] == "outputs/zero.dxf"
            assert intersection["report"] == report
            cut = await _ok(
                client,
                "cadmesh_cut_plane",
                **arguments,
                origin=[1, 0, 0],
                normal=[1, 0, 0],
                output_name="plane.dxf",
            )
            assert cut["output_path"] == "outputs/plane.dxf"
            assert cut["report"]["polyline_count"] == 1
            assert cut["report"]["total_length_3d"] == pytest.approx(2)
        async with connect(commands, "mcp-dxf", fixtures) as client:
            for output in (intersection["output_path"], cut["output_path"]):
                summary = await _ok(client, "dxf_summary", dxf_path=output)
                assert summary["total_entities"] > 0
                assert summary["extents"] == {"min": [1, 0, 0], "max": [1, 2, 0]}

    asyncio.run(run())


def test_dxf_mesh_round_trip(commands, workspace):
    async def run() -> None:
        source = workspace / "face.dxf"
        _write_dxf(
            source,
            "0\n3DFACE\n5\nA\n8\nTEST\n10\n0\n20\n0\n30\n1\n11\n2\n21\n0\n31\n3\n"
            "12\n0\n22\n2\n32\n5\n13\n0\n23\n2\n33\n5\n",
        )
        original = source.read_bytes()
        async with (
            connect(commands, "mcp-dxf", workspace) as dxf,
            connect(commands, "mcp-mesh", workspace) as mesh,
        ):
            assert (await _ok(dxf, "dxf_summary", dxf_path=source.name))["total_entities"] == 1
            converted = await _ok(dxf, "dxf_to_mesh", dxf_path=source.name, output_name="face.2dm")
            mesh_path = converted["output_path"]
            assert mesh_path == "outputs/face.2dm"
            mesh_bytes = (workspace / mesh_path).read_bytes()
            summary = await _ok(mesh, "cadmesh_summary", mesh_path=mesh_path)
            assert (summary["vertex_count"], summary["triangle_count"]) == (3, 1)
            samples = await _ok(
                mesh,
                "cadmesh_sample_elevation",
                mesh_path=mesh_path,
                points=[[0, 0], [2, 0], [0, 2], [0.5, 0.5]],
            )
            assert [sample["z"] for sample in samples["samples"]] == [1, 3, 5, 2.5]
            exported = await _ok(
                mesh,
                "cadmesh_to_dxf",
                mesh_path=mesh_path,
                output_name="roundtrip.dxf",
                include_boundary=False,
            )
            output = exported["output_path"]
            assert output == "outputs/roundtrip.dxf"
            assert (await _ok(dxf, "dxf_summary", dxf_path=output))["total_entities"] == 1
            for drawing in (source.name, output):
                (face,) = (await _ok(dxf, "dxf_query_entities", dxf_path=drawing))["entities"]
                assert face["entity_type"] == "3DFACE"
                assert face["bbox"] == {"min": [0, 0, 1], "max": [2, 2, 5]}
            reopened = await _ok(dxf, "dxf_to_mesh", dxf_path=output, output_name="reopened.2dm")
            reopened_path = reopened["output_path"]
            summary = await _ok(mesh, "cadmesh_summary", mesh_path=reopened_path)
            assert (summary["vertex_count"], summary["triangle_count"]) == (3, 1)
            reopened_samples = await _ok(
                mesh,
                "cadmesh_sample_elevation",
                mesh_path=reopened_path,
                points=[[0, 0], [2, 0], [0, 2], [0.5, 0.5]],
            )
            assert [sample["z"] for sample in reopened_samples["samples"]] == [1, 3, 5, 2.5]
            assert (workspace / mesh_path).read_bytes() == mesh_bytes
        assert source.read_bytes() == original

    asyncio.run(run())
