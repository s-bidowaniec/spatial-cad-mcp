"""Qualify hard-polyline QA and constrained 2DM output over stdio."""

import asyncio
from collections import Counter
from itertools import pairwise

import pytest

from .test_stdio import call, connect, result_envelope

CHECK = "cadmesh_check_polylines"
BUILD = "cadmesh_constrained_tin"


async def refusal(mesh, name, options, code, location):
    envelope = result_envelope(await mesh.call_tool(name, options), success=False)
    assert envelope["error"]["code"] == code, envelope
    assert location in envelope["error"]["message"], envelope


def read_2dm(path):
    rows = [line.split() for line in path.read_text(encoding="ascii").splitlines()]
    nodes = {int(row[1]): tuple(map(float, row[2:])) for row in rows if row[0] == "ND"}
    edges = Counter()
    area = 0.0
    for row in rows:
        if row[0] != "E3T":
            continue
        a, b, c = map(int, row[2:5])
        for i, j in ((a, b), (b, c), (c, a)):
            edges[frozenset((nodes[i], nodes[j]))] += 1
        (ax, ay, _), (bx, by, _), (cx, cy, _) = (nodes[i] for i in (a, b, c))
        twice_area = (bx - ax) * (cy - ay) - (by - ay) * (cx - ax)
        assert twice_area > 0
        area += twice_area / 2
    return set(nodes.values()), edges, area


def test_irregular_tin_preserves_hard_edges_and_concave_boundary(commands, tmp_path):
    boundary = [(0, 0, 3), (9, 0, 12), (9, 2, 14), (3, 2, 8), (3, 7, 13), (0, 7, 10), (0, 0, 3)]
    hard = [(0, 0, 3), (2.99, 0.003, 5), (3, 2, 8), (0.01, 6.95, 10), (0, 7, 10)]
    stub = [hard[1], (7, 0.6, 11)]
    lines = [hard, boundary, stub]
    options = {"polylines": lines, "boundary_index": 1}
    request = {**options, "output_name": "terrain.2dm"}

    async def workflow():
        async with connect(commands, "mcp-mesh", tmp_path) as mesh:
            qa = await call(mesh, CHECK, options)
            assert qa["source_segment_count"] == 11
            assert qa["steiner_vertex_count"] == 0
            assert not (tmp_path / "outputs").exists()
            result = await call(mesh, BUILD, request)
            assert result["constraint_edge_count"] == 11
            summary = await call(mesh, "cadmesh_summary", {"mesh_path": result["output_path"]})
            assert summary["triangle_count"] == result["triangle_count"]
            await call(mesh, BUILD, request, "output_exists")

    asyncio.run(workflow())
    nodes, edges, area = read_2dm(tmp_path / "outputs/terrain.2dm")
    assert nodes == {point for line in lines for point in line}
    assert area == pytest.approx(33)
    for line in lines:
        for a, b in pairwise(line):
            assert edges[frozenset((a, b))] == (1 if line == boundary else 2)


def test_crossing_conflict_and_explicit_steiner_permission(commands, tmp_path):
    grade = [(0, 0, 1), (6, 6, 7)]
    crossing = [(0, 6, 4), (6, 0, 4)]
    options = {"polylines": [grade, crossing]}

    async def workflow():
        async with connect(commands, "mcp-mesh", tmp_path) as mesh:
            conflicting = {
                "polylines": [grade, [(0, 6, 5), (6, 0, 5)]],
                "allow_steiner": True,
            }
            await refusal(mesh, CHECK, conflicting, "E_Z_CONFLICT", "[3, 3]")
            await refusal(
                mesh, BUILD, {**conflicting, "output_name": "bad.2dm"}, "E_Z_CONFLICT", "[3, 3]"
            )
            await refusal(mesh, CHECK, options, "E_STEINER_REQUIRED", "[3, 3]")
            assert not (tmp_path / "outputs").exists()
            allowed = {**options, "allow_steiner": True}
            qa = await call(mesh, CHECK, allowed)
            assert qa["steiner_vertex_count"] == 1
            result = await call(mesh, BUILD, {**allowed, "output_name": "split.2dm"})
            assert result["triangle_count"] == 4

    asyncio.run(workflow())
    nodes, edges, _ = read_2dm(tmp_path / "outputs/split.2dm")
    assert nodes == {*grade, *crossing, (3, 3, 4)}
    for endpoint in grade + crossing:
        assert edges[frozenset((endpoint, (3, 3, 4)))] == 2


def test_polyline_qa_flags_spikes_and_conflicting_endpoint_elevations(commands, tmp_path):
    async def workflow():
        async with connect(commands, "mcp-mesh", tmp_path) as mesh:
            spike = {"polylines": [[(0, 0, 1), (0.2, 0, 2), (1, 0, 1)]]}
            await refusal(mesh, CHECK, spike, "E_POLYLINE_SPIKE", "[0.2, 0]")
            await refusal(
                mesh, BUILD, {**spike, "output_name": "bad.2dm"}, "E_POLYLINE_SPIKE", "[0.2, 0]"
            )
            await refusal(
                mesh,
                CHECK,
                {"polylines": [[(0, 0, 1), (1, 0, 1)], [(1, 0, 2), (1, 1, 2)]]},
                "E_Z_CONFLICT",
                "[1, 0]",
            )
            assert not (tmp_path / "outputs").exists()

    asyncio.run(workflow())


def test_existing_junctions_split_hard_edges_without_steiner_nodes(commands, tmp_path):
    a, b, c, d = (0, 0, 1), (2, 0, 3), (4, 0, 5), (2, 3, 6)
    options = {"polylines": [[a, c], [b, d], [c, b]]}

    async def workflow():
        async with connect(commands, "mcp-mesh", tmp_path) as mesh:
            result = await call(mesh, BUILD, {**options, "output_name": "junction.2dm"})
            assert result["constraint_edge_count"] == 3
            assert result["steiner_vertex_count"] == 0
            assert result["triangle_count"] == 2
            await refusal(
                mesh,
                CHECK,
                {"polylines": [[a, c], [c, (2, 0, 4)]]},
                "E_Z_CONFLICT",
                "[2, 0]",
            )

    asyncio.run(workflow())
    nodes, edges, _ = read_2dm(tmp_path / "outputs/junction.2dm")
    assert nodes == {a, b, c, d}
    assert edges[frozenset((a, b))] == edges[frozenset((b, c))] == 1
    assert edges[frozenset((b, d))] == 2


def test_tin_refuses_degenerate_or_outside_geometry(commands, tmp_path):
    options = {"output_name": "bad.2dm"}
    ring = [(0, 0, 0), (4, 0, 0), (4, 4, 0), (0, 4, 0), (0, 0, 0)]

    async def workflow():
        async with connect(commands, "mcp-mesh", tmp_path) as mesh:
            await refusal(
                mesh,
                BUILD,
                {**options, "polylines": [[(1, 0, 0), (3, 0, 0), (5, 0, 0)]]},
                "invalid_input",
                "[1, 0]",
            )
            await refusal(
                mesh,
                BUILD,
                {**options, "polylines": [ring, [(1, 0, 0), (1, -3, 0)]], "boundary_index": 0},
                "invalid_input",
                "polyline 1 segment 0",
            )
            await refusal(
                mesh,
                CHECK,
                {"polylines": [[ring[i] for i in [0, 2, 1, 3, 0]]], "boundary_index": 0},
                "invalid_input",
                "[2, 2]",
            )
            await call(
                mesh,
                BUILD,
                {"polylines": [ring], "boundary_index": 0, "output_name": "../escape.2dm"},
                "path_traversal",
            )
            assert not (tmp_path / "outputs/bad.2dm").exists()

    asyncio.run(workflow())
