"""Qualify reconstruction of a TIN and its input sections through MCP stdio."""

import asyncio
from collections import Counter
from itertools import pairwise

import pytest

from .test_stdio import call, connect

TOOL = "cadmesh_profiles_surface"


def read_2dm(path):
    vertices, faces, sections = {}, [], []
    section = []
    for line in path.read_text(encoding="ascii").splitlines():
        card, *values = line.split()
        if card == "ND":
            vertices[int(values[0])] = tuple(map(float, values[1:]))
        elif card == "E3T":
            faces.append(tuple(map(int, values[1:4])))
        elif card == "NS":
            nodes = list(map(int, values))
            section.extend(map(abs, nodes))
            if nodes[-1] < 0:
                sections.append(section)
                section = []
    assert not section
    return vertices, faces, sections


def test_v_channel_surface(commands, tmp_path):
    options = {
        "axis": [[0, 0], [20, 0]],
        "station_start": 100,
        "station_direction": "increasing",
        "station_range": [104, 116],
        "profiles": [
            {"station": 116, "samples": [[-2, 8], [0, 6], [2, 8]]},
            {"station": 104, "samples": [[-2, 6], [0, 4], [2, 6]]},
        ],
        "output_name": "channel.2dm",
    }

    async def workflow():
        async with connect(commands, "mcp-mesh", tmp_path) as mesh:
            tools = {tool.name: tool for tool in (await mesh.list_tools()).tools}
            assert TOOL in tools
            assert tools[TOOL].inputSchema["additionalProperties"] is False
            assert tools[TOOL].outputSchema["type"] == "object"
            result = await call(mesh, TOOL, options)
            assert result["station_range"] == [104, 116]
            assert result["profile_count"] == 2
            assert result["vertex_count"] == 6
            assert result["triangle_count"] == 4
            summary = await call(mesh, "cadmesh_summary", {"mesh_path": result["output_path"]})
            assert summary["triangle_count"] == 4
            samples = await call(
                mesh,
                "cadmesh_sample_elevation",
                {
                    "mesh_path": result["output_path"],
                    "points": [[10, 0], [10, 1], [10, -1], [3, 0], [17, 0], [10, 2.1]],
                },
            )
            assert [row["z"] for row in samples["samples"]] == [5, 6, 6, None, None, None]
            await call(mesh, TOOL, options, "output_exists")
            await call(mesh, TOOL, {**options, "output_name": "../escape.2dm"}, "path_traversal")

    asyncio.run(workflow())
    vertices, _, sections = read_2dm(tmp_path / "outputs/channel.2dm")
    assert [[vertices[node] for node in section] for section in sections] == [
        [(4, 2, 6), (4, 0, 4), (4, -2, 6)],
        [(16, 2, 8), (16, 0, 6), (16, -2, 8)],
    ]


@pytest.mark.parametrize(
    ("origin", "offsets"),
    [
        ((500000, 5600000), ((-0.3, 0, 0.6), (-1, 0, 2))),
        ((0, 10), ((0, 0.1, 0.3), (0, 1, 3))),
        ((0, 0), ((-0.3, 0, 0.6), (-1, 0, 2))),
        ((0, 0), ((1, 1.2, 1.6), (1, 2, 4))),
    ],
)
def test_rounding_equivalent_knots_preserve_original_samples(commands, tmp_path, origin, offsets):
    x, y = origin
    options = {
        "axis": [list(origin), [x + 20, y]],
        "station_start": 0,
        "station_direction": "increasing",
        "station_range": [0, 20],
        "profiles": [
            {"station": 0, "samples": list(zip(offsets[0], (10, 8, 10), strict=True))},
            {"station": 20, "samples": list(zip(offsets[1], (11, 9, 11), strict=True))},
        ],
        "output_name": "channel.2dm",
    }

    async def workflow():
        async with connect(commands, "mcp-mesh", tmp_path) as mesh:
            result = await call(mesh, TOOL, options)
            assert result["vertex_count"] == 6
            assert result["triangle_count"] == 4
            summary = await call(mesh, "cadmesh_summary", {"mesh_path": result["output_path"]})
            assert summary["quality"]["degenerate_count"] == 0

    asyncio.run(workflow())
    vertices, _, sections = read_2dm(tmp_path / "outputs/channel.2dm")
    assert [[vertices[node] for node in section] for section in sections] == [
        [(x + profile["station"], y - offset, z) for offset, z in profile["samples"]]
        for profile in options["profiles"]
    ]


def test_validation_precedes_output_publication(commands, tmp_path):
    options = {
        "axis": [[0, 0], [20, 0]],
        "station_start": 0,
        "station_direction": "increasing",
        "station_range": [0, 20],
        "profiles": [{"station": station, "samples": [[-1, 0], [1, 0]]} for station in (0, 20)],
        "output_name": "channel.2dm",
    }
    outputs = tmp_path / "outputs"
    invalid = {**options, "station_range": [0, 21]}

    async def workflow():
        async with connect(commands, "mcp-mesh", tmp_path) as mesh:
            await call(mesh, TOOL, {**invalid, "output_name": "channel.obj"}, "unsupported_format")
            assert not outputs.exists()
            await call(mesh, TOOL, invalid, "invalid_input")
            assert not outputs.exists()
            await call(mesh, TOOL, options)
            mesh_file = outputs / "channel.2dm"
            original = mesh_file.read_bytes()
            unsupported_file = outputs / "channel.obj"
            unsupported_file.write_text("existing output\n", encoding="ascii")
            await call(mesh, TOOL, {**options, "output_name": "channel.obj"}, "unsupported_format")
            assert unsupported_file.read_text(encoding="ascii") == "existing output\n"
            await call(mesh, TOOL, invalid, "invalid_input")
            assert mesh_file.read_bytes() == original

    asyncio.run(workflow())


def test_asymmetric_profiles_have_conforming_seams(commands, tmp_path):
    options = {
        "axis": [[0, 0], [24, 0]],
        "station_start": 50,
        "station_direction": "decreasing",
        "station_range": [26, 50],
        "profiles": [
            {"station": 26, "samples": [[-4, 4], [-3, 2], [0, 0]]},
            {"station": 38, "samples": [[-2, 7], [0, 1], [3, 5]]},
            {"station": 50, "samples": [[-1, 6], [2, 3], [5, 10]]},
        ],
        "output_name": "asymmetric.2dm",
    }

    async def workflow():
        async with connect(commands, "mcp-mesh", tmp_path) as mesh:
            result = await call(mesh, TOOL, options)
            samples = await call(
                mesh,
                "cadmesh_sample_elevation",
                {"mesh_path": result["output_path"], "points": [[18, -1.875], [6, 1.25]]},
            )
            assert [row["z"] for row in samples["samples"]] == [2.625, round(7 / 3, 4)]
            for update in (
                {"station_range": [25, 50]},
                {"station_range": [27, 50]},
                {"station_range": [50, 26]},
                {"station_range": [26, 51]},
                {"axis": [[0, 0], [0, 0]]},
                {"profiles": [options["profiles"][0]]},
                {"profiles": [*options["profiles"], options["profiles"][0]]},
                {
                    "profiles": [
                        *options["profiles"][:2],
                        {"station": 50, "samples": [[0, 1], [0, 2]]},
                    ]
                },
                {"axis": [[0, 0], [12, 0], [0, 0]]},
            ):
                await call(
                    mesh, TOOL, {**options, "output_name": "invalid.2dm", **update}, "invalid_input"
                )
            await call(mesh, TOOL, {**options, "output_name": "invalid.obj"}, "unsupported_format")

    asyncio.run(workflow())
    assert sorted(p.name for p in (tmp_path / "outputs").iterdir()) == ["asymmetric.2dm"]
    vertices, faces, sections = read_2dm(tmp_path / "outputs/asymmetric.2dm")
    for x, profile, section in zip((24, 12, 0), options["profiles"], sections, strict=True):
        assert {(x, offset, z) for offset, z in profile["samples"]} <= {
            vertices[node] for node in section
        }

    edges = Counter()
    doubled_area = 0.0
    for a, b, c in faces:
        ax, ay, _ = vertices[a]
        bx, by, _ = vertices[b]
        cx, cy, _ = vertices[c]
        area = (bx - ax) * (cy - ay) - (by - ay) * (cx - ax)
        assert area > 0
        doubled_area += area
        edges.update(tuple(sorted(edge)) for edge in ((a, b), (b, c), (c, a)))
    assert doubled_area / 2 == pytest.approx(120)
    assert all(edges[tuple(sorted(pair))] == 2 for pair in pairwise(sections[1]))
    assert len(sections[1]) == 5
    assert max(edges.values()) == 2


@pytest.mark.parametrize("direction", ["increasing", "decreasing"])
def test_bent_axis_and_nonlocal_overlap(commands, tmp_path, direction):
    decreasing = direction == "decreasing"
    options = {
        "axis": [[0, 0], [10, 0], [10, 10]],
        "station_start": 20 if decreasing else 0,
        "station_direction": direction,
        "station_range": [0, 20],
        "profiles": [
            {"station": station, "samples": [[i / 10, i] for i in range(-5, 7)]}
            for station in (0, 10, 20)
        ],
        "output_name": "bend.2dm",
    }
    loop = {
        **options,
        "axis": [[0, 0], [10, 0], [10, 10], [0, 10], [0, 0]],
        "station_start": 40 if decreasing else 0,
        "station_range": [0, 40],
        "profiles": [
            {"station": station, "samples": [[-1, 0], [1, 0]]} for station in (0, 10, 20, 30, 40)
        ],
        "output_name": "loop.2dm",
    }

    async def workflow():
        async with connect(commands, "mcp-mesh", tmp_path) as mesh:
            result = await call(mesh, TOOL, options)
            assert result["profile_count"] == 3
            refusal = await mesh.call_tool(TOOL, loop)
            assert refusal.isError
            assert refusal.structuredContent["error"]["code"] == "invalid_input"
            assert "loft boundary" in refusal.structuredContent["error"]["message"]
            await call(mesh, TOOL, {**options, "station_range": None}, "invalid_input")
            await call(mesh, TOOL, {**options, "role": "unused"}, "invalid_input")

    asyncio.run(workflow())
    vertices, _, sections = read_2dm(tmp_path / "outputs/bend.2dm")
    assert [len(row) for row in sections] == [12, 12, 12]
    sign = -1 if decreasing else 1
    for node, offset, z in ((sections[1][0], -0.5, -5), (sections[1][-1], 0.6, 6)):
        delta = sign * offset / 2**0.5
        assert vertices[node] == pytest.approx((10 + delta, -delta, z))
    assert vertices[sections[0][5]][:2] == ((10, 10) if decreasing else (0, 0))
    assert vertices[sections[-1][5]][:2] == ((0, 0) if decreasing else (10, 10))
    assert not (tmp_path / "outputs/loop.2dm").exists()
