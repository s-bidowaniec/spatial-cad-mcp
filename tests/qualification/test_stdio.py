"""Qualify DXF and GeoPackage conversion through the shipped MCP stdio servers."""

import asyncio
import json
import os
import sqlite3
import struct
import subprocess
from contextlib import asynccontextmanager, closing
from datetime import timedelta
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="session")
def commands() -> dict[str, str]:
    build = subprocess.run(
        [
            "cargo",
            "build",
            "--locked",
            "--message-format=json",
            "--bin",
            "mcp-dxf",
            "--bin",
            "mcp-gis",
        ],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        text=True,
        check=True,
        timeout=600,
    )
    return {
        item["target"]["name"]: item["executable"]
        for item in map(json.loads, build.stdout.splitlines())
        if item["reason"] == "compiler-artifact" and item["executable"]
    }


@asynccontextmanager
async def connect(commands: dict[str, str], server: str, root: Path):
    params = StdioServerParameters(
        command=commands[server], env={**os.environ, "MCP_CAD_WORKSPACE_ROOT": str(root)}
    )
    async with (
        stdio_client(params) as streams,
        ClientSession(*streams, read_timeout_seconds=timedelta(seconds=30)) as session,
    ):
        await session.initialize()
        yield session


async def call(session: ClientSession, name: str, arguments: dict, error: str | None = None):
    result = await session.call_tool(name, arguments)
    assert result.isError == (error is not None), result
    envelope = result.structuredContent
    assert envelope == json.loads(result.content[0].text)
    assert envelope["ok"] == (error is None)
    if error:
        assert envelope["error"]["code"] == error, envelope
        assert envelope["error"]["retryable"] is False
        return None
    assert envelope["meta"]["tool"] == name
    return envelope["data"]


def drawing(path: Path) -> bytes:
    data = (
        "0\nSECTION\n2\nENTITIES\n"
        "0\nPOINT\n8\nbenchmarks\n10\n2\n20\n3\n30\n-4.125\n"
        "0\nLINE\n8\naxis\n10\n1\n20\n2\n30\n3.123456789012345\n11\n5\n21\n7\n31\n9\n"
        "0\nLWPOLYLINE\n8\naxis\n90\n2\n70\n0\n38\n2.5\n10\n2\n20\n3\n10\n4\n20\n5\n"
        "0\n3DFACE\n8\nparcel\n10\n0\n20\n0\n30\n1\n11\n4\n21\n0\n31\n2\n"
        "12\n0\n22\n4\n32\n3\n13\n0\n23\n4\n33\n3\n"
        "0\nENDSEC\n0\nEOF\n"
    ).encode("ascii")
    path.write_bytes(data)
    return data


def geometries(path: Path) -> dict:
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert db.execute("PRAGMA application_id").fetchone() == (0x47504B47,)
        return {
            table: db.execute(f"SELECT layer, geom FROM {table} ORDER BY fid").fetchall()
            for table in ("points", "lines", "polygons")
        }


def test_xyz_round_trip(commands, tmp_path):
    original = drawing(tmp_path / "input.dxf")
    output = tmp_path / "outputs"

    async def workflow():
        async with (
            connect(commands, "mcp-dxf", tmp_path) as dxf,
            connect(commands, "mcp-gis", tmp_path) as gis,
        ):
            summary = await call(dxf, "dxf_summary", {"dxf_path": "input.dxf"})
            assert summary["total_entities"] == 4
            assert "dxf_to_gpkg" in {tool.name for tool in (await dxf.list_tools()).tools}
            assert "gis_gpkg_to_dxf" in {tool.name for tool in (await gis.list_tools()).tools}
            converted = await call(
                dxf,
                "dxf_to_gpkg",
                {"dxf_path": "input.dxf", "output_name": "converted.gpkg", "epsg": 4326},
            )
            assert converted["feature_count"] == 4
            assert converted["output_path"] == "outputs/converted.gpkg"
            summary = await call(gis, "gis_summary", {"dataset_path": converted["output_path"]})
            assert {layer["layer"]: layer["feature_count"] for layer in summary["layers"]} == {
                "points": 1,
                "lines": 2,
                "polygons": 1,
            }
            input_bytes = (output / "converted.gpkg").read_bytes()
            options = {"dataset_path": converted["output_path"], "output_name": "roundtrip.dxf"}
            dxf_output = await call(gis, "gis_gpkg_to_dxf", options)
            assert dxf_output["entity_count"] == 4
            dxf_bytes = (output / "roundtrip.dxf").read_bytes()
            await call(gis, "gis_gpkg_to_dxf", options, "output_exists")
            assert (output / "roundtrip.dxf").read_bytes() == dxf_bytes
            assert (output / "converted.gpkg").read_bytes() == input_bytes
            summary = await call(dxf, "dxf_summary", {"dxf_path": dxf_output["output_path"]})
            assert summary["total_entities"] == 4
            await call(
                dxf,
                "dxf_to_gpkg",
                {
                    "dxf_path": dxf_output["output_path"],
                    "output_name": "roundtrip.gpkg",
                    "epsg": 4326,
                },
            )

    asyncio.run(workflow())
    assert (tmp_path / "input.dxf").read_bytes() == original
    first = geometries(output / "converted.gpkg")
    assert geometries(output / "roundtrip.gpkg") == first
    header = b"GP\x00\x01" + struct.pack("<i", 4326)
    assert first["points"] == [
        ("benchmarks", header + struct.pack("<BIddd", 1, 1001, 2, 3, -4.125))
    ]
    assert first["lines"][0] == (
        "axis",
        header + struct.pack("<BII6d", 1, 1002, 2, 1, 2, 3.123456789012345, 5, 7, 9),
    )
    assert first["polygons"] == [
        (
            "parcel",
            header + struct.pack("<BIII12d", 1, 1003, 1, 4, 0, 0, 1, 4, 0, 2, 0, 4, 3, 0, 0, 1),
        )
    ]


def gpkg_header(srs_id: int = -1) -> bytes:
    return b"GP\x00\x01" + struct.pack("<i", srs_id)


def wkb_polygon(*rings: tuple) -> bytes:
    return (
        struct.pack("<BI", 1, 1003)
        + struct.pack("<I", len(rings))
        + b"".join(
            struct.pack("<I", len(ring)) + b"".join(struct.pack("<ddd", *point) for point in ring)
            for ring in rings
        )
    )


def test_external_gpkg_polygon_hole_and_2d_multipart(commands, tmp_path):
    source = tmp_path / "input #1.gpkg"
    outer = ((0, 0, 1), (6, 0, 2), (6, 6, 3), (0, 6, 4), (0, 0, 1))
    hole = ((2, 2, 8), (2, 4, 9), (4, 4, 10), (4, 2, 11), (2, 2, 8))
    polygon = gpkg_header() + wkb_polygon(outer, hole)
    points = (
        gpkg_header()
        + struct.pack(">BII", 0, 4, 2)
        + b"".join(struct.pack(">BIdd", 0, 1, x, y) for x, y in ((1.5, 1.25), (4.5, 4.25)))
    )
    closed_line = gpkg_header() + struct.pack(
        "<BII12d", 1, 1002, 4, 0, 0, 5, 2, 0, 6, 2, 2, 7, 0, 0, 5
    )
    with closing(sqlite3.connect(source)) as db, db:
        db.executescript(
            """
            PRAGMA application_id = 1196444487;
            PRAGMA user_version = 10300;
            CREATE TABLE gpkg_contents
                (table_name TEXT PRIMARY KEY, data_type TEXT, identifier TEXT,
                 description TEXT, last_change DATETIME, srs_id INTEGER,
                 min_x REAL, min_y REAL, max_x REAL, max_y REAL);
            CREATE TABLE gpkg_geometry_columns
                (table_name TEXT, column_name TEXT, geometry_type_name TEXT,
                 srs_id INTEGER, z TINYINT, m TINYINT);
            CREATE TABLE gpkg_spatial_ref_sys
                (srs_name TEXT, srs_id INTEGER PRIMARY KEY, organization TEXT,
                 organization_coordsys_id INTEGER, definition TEXT, description TEXT);
            INSERT INTO gpkg_spatial_ref_sys VALUES ('Undefined', -1, 'NONE', -1, 'undefined', '');
            CREATE TABLE features (fid INTEGER PRIMARY KEY, "cad name" TEXT, shape GEOMETRY);
            INSERT INTO gpkg_contents (table_name, data_type, identifier, srs_id)
                VALUES ('features', 'features', 'features', -1);
            INSERT INTO gpkg_geometry_columns VALUES ('features', 'shape', 'GEOMETRY', -1, 2, 0);
            """
        )
        db.executemany(
            'INSERT INTO features ("cad name", shape) VALUES (?, ?)',
            [("Périmètre", polygon), (None, points), ("route", closed_line), (None, None)],
        )
    original = source.read_bytes()

    async def workflow():
        async with (
            connect(commands, "mcp-gis", tmp_path) as gis,
            connect(commands, "mcp-dxf", tmp_path) as dxf,
        ):
            summary = await call(gis, "gis_summary", {"dataset_path": source.name})
            assert summary["layers"][0]["feature_count"] == 4
            output = await call(
                gis,
                "gis_gpkg_to_dxf",
                {"dataset_path": source.name, "output_name": "out.dxf", "layer_field": "cad name"},
            )
            assert output["feature_count"] == 3
            assert output["entity_count"] == 5
            assert output["layer_count"] == 3
            assert output["coordinates_without_z"] == 2
            assert output["skipped_empty_features"] == 1
            await call(dxf, "dxf_summary", {"dxf_path": output["output_path"]})
            await call(
                dxf,
                "dxf_to_gpkg",
                {"dxf_path": output["output_path"], "output_name": "restored.gpkg"},
            )

    asyncio.run(workflow())
    assert source.read_bytes() == original
    restored = geometries(tmp_path / "outputs/restored.gpkg")
    assert restored["polygons"] == [("Périmètre", polygon)]
    assert restored["lines"] == [("route", closed_line)]
    assert restored["points"] == [
        ("features", gpkg_header() + struct.pack("<BIddd", 1, 1001, x, y, 0))
        for x, y in ((1.5, 1.25), (4.5, 4.25))
    ]


@pytest.mark.parametrize("epsg", [3857, 32631])
def test_dxf_layer_filter_and_projected_crs(commands, tmp_path, epsg):
    (tmp_path / "input.dxf").write_text(
        "0\nSECTION\n2\nENTITIES\n"
        "0\nLWPOLYLINE\n8\narea\n90\n3\n70\n1\n38\n12.25\n"
        "10\n0\n20\n0\n10\n4\n20\n0\n10\n4\n20\n6\n"
        "0\nPOLYLINE\n8\narea\n70\n0\n10\n0\n20\n0\n30\n5.5\n"
        "0\nVERTEX\n8\narea\n10\n1\n20\n2\n30\n0\n"
        "0\nVERTEX\n8\narea\n10\n3\n20\n7\n30\n0\n"
        "0\nSEQEND\n8\narea\n"
        "0\nLWPOLYLINE\n8\narea\n90\n2\n10\n1\n20\n1\n42\n0.5\n10\n2\n20\n3\n"
        "0\nPOINT\n8\nother\n10\n1\n20\n2\n"
        "0\nENDSEC\n0\nEOF\n",
        encoding="ascii",
    )

    async def workflow():
        async with connect(commands, "mcp-dxf", tmp_path) as dxf:
            await call(dxf, "dxf_summary", {"dxf_path": "input.dxf"})
            data = await call(
                dxf,
                "dxf_to_gpkg",
                {
                    "dxf_path": "input.dxf",
                    "output_name": "selected.gpkg",
                    "layers": ["AREA"],
                    "epsg": epsg,
                },
            )
            assert data["srs_id"] == epsg
            assert data["skipped_entities"] == 1
            assert data["point_count"] == 0
            assert data["line_count"] == data["polygon_count"] == 1

    asyncio.run(workflow())
    with closing(sqlite3.connect(tmp_path / "outputs/selected.gpkg")) as db:
        assert db.execute(
            "SELECT table_name, srs_id, z, m FROM gpkg_geometry_columns ORDER BY 1"
        ).fetchall() == [("lines", epsg, 1, 0), ("polygons", epsg, 1, 0)]
        (definition,) = db.execute(
            "SELECT definition FROM gpkg_spatial_ref_sys WHERE srs_id=?", (epsg,)
        ).fetchone()
        assert f'AUTHORITY["EPSG","{epsg}"]' in definition
        assert db.execute("SELECT geom FROM polygons").fetchone() == (
            gpkg_header(epsg)
            + wkb_polygon(((0, 0, 12.25), (4, 0, 12.25), (4, 6, 12.25), (0, 0, 12.25))),
        )
        assert db.execute("SELECT geom FROM lines").fetchone() == (
            gpkg_header(epsg) + struct.pack("<BII6d", 1, 1002, 2, 1, 2, 5.5, 3, 7, 5.5),
        )


@pytest.mark.parametrize(
    "server,tool,path_key,extension,invalid_code",
    [
        ("mcp-dxf", "dxf_to_gpkg", "dxf_path", "gpkg", "cannot_open_dxf"),
        ("mcp-gis", "gis_gpkg_to_dxf", "dataset_path", "dxf", "cannot_open_gis"),
    ],
)
def test_conversion_refusals(commands, tmp_path, server, tool, path_key, extension, invalid_code):
    root = tmp_path / "workspace"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    input_name = "bad.dxf" if server == "mcp-dxf" else "bad.gpkg"
    (root / input_name).write_bytes(b"malformed input")
    (outside / input_name).write_bytes(b"outside")
    (root / "escape").symlink_to(outside, target_is_directory=True)
    (root / "outputs").symlink_to(outside, target_is_directory=True)
    output_name = f"result.{extension}"
    args = {path_key: input_name, "output_name": output_name}

    async def workflow():
        async with connect(commands, server, root) as session:
            await call(session, tool, {**args, path_key: r"..\outside"}, "path_traversal")
            await call(session, tool, {**args, path_key: "missing.file"}, "file_not_found")
            await call(
                session,
                tool,
                {**args, path_key: str(outside / input_name)},
                "path_outside_workspace",
            )
            await call(
                session, tool, {**args, path_key: f"escape/{input_name}"}, "path_outside_workspace"
            )
            await call(
                session, tool, {**args, "output_name": f"../{output_name}"}, "path_traversal"
            )
            await call(session, tool, args, "path_outside_workspace")
            (root / "outputs").unlink()
            (root / "outputs").mkdir()
            (root / "outputs" / output_name).symlink_to(outside / output_name)
            await call(session, tool, args, "output_exists")
            (root / "outputs" / output_name).unlink()
            await call(session, tool, args, invalid_code)

    asyncio.run(workflow())
    assert list((root / "outputs").iterdir()) == []
    assert list(outside.iterdir()) == [outside / input_name]
    assert (root / input_name).read_bytes() == b"malformed input"


def test_invalid_crs_empty_selection_and_concurrent_collision(commands, tmp_path):
    drawing(tmp_path / "input.dxf")
    args = {"dxf_path": "input.dxf", "output_name": "output.gpkg"}

    async def workflow():
        async with connect(commands, "mcp-dxf", tmp_path) as dxf:
            await call(dxf, "dxf_summary", {"dxf_path": "input.dxf"})
            await call(dxf, "dxf_to_gpkg", {**args, "epsg": 999999}, "invalid_input")
            await call(dxf, "dxf_to_gpkg", {**args, "layers": ["missing"]}, "invalid_input")
            assert list((tmp_path / "outputs").iterdir()) == []
            result = await asyncio.gather(*(dxf.call_tool("dxf_to_gpkg", args) for _ in range(2)))
            assert sorted(reply.isError for reply in result) == [False, True]
            failure = next(reply for reply in result if reply.isError)
            assert failure.structuredContent["error"]["code"] == "output_exists"

    asyncio.run(workflow())
    assert [path.name for path in (tmp_path / "outputs").iterdir()] == ["output.gpkg"]
    assert len(geometries(tmp_path / "outputs/output.gpkg")["points"]) == 1
