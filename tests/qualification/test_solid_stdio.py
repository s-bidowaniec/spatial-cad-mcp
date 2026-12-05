"""Qualify closed contour solids and their sandboxed OBJ output."""

import asyncio
from collections import Counter

import pytest

from .test_stdio import call, connect


@pytest.mark.parametrize(
    ("lower", "upper", "volume"),
    [
        (
            [[0, 0, 0], [4, 0, 2], [4, 3, 2], [0, 3, 0]],
            [[0, 0, 1], [4, 0, 3], [4, 3, 3], [0, 3, 1]],
            12,
        ),
        (
            [[0, 0, 0], [4, 0, 1], [4, 3, 1], [0, 3, 0]],
            [[1, 0, 2.25], [5, 0, 3.25], [4.5, 3, 3.125], [1.5, 3, 2.375]],
            22.5,
        ),
        pytest.param(
            [[0, 0, 0], [5e-5, 0, 0], [5e-5, 5e-5, 0], [0, 5e-5, 0]],
            [[0, 0, 1e-4], [5e-5, 0, 1e-4], [5e-5, 5e-5, 1e-4], [0, 5e-5, 1e-4]],
            2.5e-13,
            id="vertices-closer-than-default-snap-radius",
        ),
    ],
)
def test_closed_contour_solid(commands, tmp_path, lower, upper, volume):
    async def workflow():
        async with connect(commands, "mcp-mesh", tmp_path) as mesh:
            options = {"lower": lower, "upper": [*upper, upper[0]], "output_name": "solid.obj"}
            result = await call(mesh, "cadmesh_solid_from_contours", options)
            assert result["volume"] == pytest.approx(volume, abs=0)
            assert result["triangle_count"] == 12
            assert result["min_thickness"] > 0
            summary = await call(mesh, "cadmesh_summary", {"mesh_path": result["output_path"]})
            assert summary["topology"]["watertight"]
            assert summary["topology"]["non_manifold_edges"] == 0
            await call(mesh, "cadmesh_solid_from_contours", options, "output_exists")
            await call(
                mesh,
                "cadmesh_solid_from_contours",
                {**options, "output_name": "../escape.obj"},
                "path_traversal",
            )

    asyncio.run(workflow())
    vertices = []
    edge_uses = Counter()
    for line in (tmp_path / "outputs/solid.obj").read_text(encoding="ascii").splitlines():
        if line.startswith("v "):
            vertices.append(list(map(float, line.split()[1:])))
        elif line.startswith("f "):
            a, b, c = map(int, line.split()[1:])
            edge_uses.update(((a, b), (b, c), (c, a)))
    assert vertices == lower + upper
    assert len(edge_uses) == 36
    assert all(count == edge_uses[b, a] == 1 for (a, b), count in edge_uses.items())


def test_negative_thickness_reports_location(commands, tmp_path):
    async def workflow():
        async with connect(commands, "mcp-mesh", tmp_path) as mesh:
            result = await mesh.call_tool(
                "cadmesh_solid_from_contours",
                {
                    "lower": [[0, 0, 0], [4, 0, 2], [4, 3, 2], [0, 3, 0]],
                    "upper": [[0, 0, 1], [4, 0, 1.5], [4, 3, 3], [0, 3, 1]],
                    "output_name": "invalid.obj",
                },
            )
            assert result.isError
            error = result.structuredContent["error"]
            assert error["code"] == "invalid_input"
            assert "XY (4, 0)" in error["message"]
            assert "-0.5" in error["message"]

    asyncio.run(workflow())
    assert not (tmp_path / "outputs/invalid.obj").exists()


@pytest.mark.parametrize(
    ("lower", "upper", "message"),
    [
        (
            [[0, 0, 0], [4, 0, 8], [4, 3, 8], [0, 3, 0]],
            [[1, 0, 1], [5, 0, 9], [5, 3, 9], [1, 3, 1]],
            "thickness -1 at XY",
        ),
        # The lower high diagonal and upper low diagonal meet at (1.5, 2).
        pytest.param(
            [[0, 0, 4], [4, 0, 0], [3, 4, 4], [0, 4, 0]],
            [[-1, 0, 7], [3, 0, 2], [4, 4, 7], [0, 4, 2]],
            "thickness -2 at XY (1.5, 2)",
            id="opposing-saddle-diagonals",
        ),
        # Disjoint XY projections require the mantle to detect the crossing.
        pytest.param(
            [[0, 0, 0], [4, 0, 4], [4, 4, 4], [0, 4, 0]],
            [[0, 5, 1], [2, 5, 1], [4, 5, 5], [4, 9, 5], [0, 9, 1]],
            "thickness -1 at XY (2, 0)",
            id="unequal-rings-interpolated-thickness",
        ),
        (
            [[0, 0, 0], [4, 0, 0], [4, 4, 0], [0, 4, 0]],
            [[4, 4, 2], [0, 4, 2], [0, 0, 2], [4, 0, 2]],
            "intersect beyond their shared boundary",
        ),
        (
            [[0, 0, 0], [4, 0, 0], [4, 4, 0], [0, 4, 0]],
            [[0, 0, 0], [4, 0, 2], [4, 4, 2], [0, 4, 2]],
            "thickness 0 at XY (0, 0)",
        ),
        (
            [[0, 0, 0], [4, 0, 0], [4, 4, 0], [0, 4, 0]],
            [[0, 0, 2], [0, 4, 2], [4, 4, 2], [4, 0, 2]],
            "same winding",
        ),
        (
            [[0, 0, 0], [4, 0, 0], [0, 4, 0], [4, 4, 0]],
            [[0, 0, 2], [4, 0, 2], [4, 4, 2], [0, 4, 2]],
            "simple lower XY ring",
        ),
    ],
)
def test_invalid_shells_are_not_published(commands, tmp_path, lower, upper, message):
    async def workflow():
        async with connect(commands, "mcp-mesh", tmp_path) as mesh:
            result = await mesh.call_tool(
                "cadmesh_solid_from_contours",
                {"lower": lower, "upper": upper, "output_name": "invalid.obj"},
            )
            assert result.isError
            error = result.structuredContent["error"]
            assert error["code"] == "invalid_input"
            assert message in error["message"]

    asyncio.run(workflow())
    assert not (tmp_path / "outputs/invalid.obj").exists()


def test_unequal_clockwise_rings_keep_all_vertices(commands, tmp_path):
    lower = [[0, 0, 0], [0, 4, 0], [4, 4, 0], [4, 0, 0]]
    upper = [[0, 0, 2], [0, 1, 2], [0, 4, 2], [4, 4, 2], [4, 0, 2]]

    async def workflow():
        async with connect(commands, "mcp-mesh", tmp_path) as mesh:
            options = {"lower": lower, "upper": upper, "output_name": "unequal.obj"}
            result = await call(mesh, "cadmesh_solid_from_contours", options)
            assert result["volume"] == pytest.approx(32)
            assert result["min_thickness"] == pytest.approx(2)
            assert result["vertex_count"] == 9
            assert result["cap_triangles"] == [2, 3]
            assert result["mantle_triangles"] == 9
            assert result["unique_edges"] == 21
            await call(
                mesh,
                "cadmesh_solid_from_contours",
                {**options, "output_name": "solid.2dm"},
                "unsupported_format",
            )

    asyncio.run(workflow())
    assert not (tmp_path / "outputs/solid.2dm").exists()


def stepped_sill_contours():
    """A synthetic sill with three treads and short beveled risers."""
    stages = [(0, 1), (2, 1), (2.18, 1.8), (4.8, 1.8), (4.98, 2.7), (7.4, 2.7)]
    upper = [[x, 0, z] for x, z in stages] + [[x, 3.2, z] for x, z in reversed(stages)]
    lower = [[x, y, 0] for x, y, _ in upper]
    return {"lower": lower, "upper": upper, "output_name": "stepped-sill.obj"}


def test_stepped_sill_volume(commands, tmp_path):
    async def workflow():
        async with connect(commands, "mcp-mesh", tmp_path) as mesh:
            result = await call(mesh, "cadmesh_solid_from_contours", stepped_sill_contours())
            assert result["volume"] == pytest.approx(
                3.2 * (2 * 1 + 0.18 * 1.4 + 2.62 * 1.8 + 0.18 * 2.25 + 2.42 * 2.7)
            )
            assert result["triangle_count"] == 44
            assert result["unique_edges"] == 66
            assert result["cap_triangles"] == [10, 10]
            assert result["mantle_triangles"] == 24
            assert result["watertight"]

    asyncio.run(workflow())
