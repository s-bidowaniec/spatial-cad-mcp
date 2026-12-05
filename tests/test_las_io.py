"""Exercise the reusable reader and repair using generated LAS and LAZ."""

import laspy
import numpy as np
import pytest
from pyproj import CRS

from mcp_cad_core.responses import ToolError
from mcp_gis_las.operations import Statistics, _repair_prefix, inspect_cloud, repair_cloud
from mcp_gis_las.reader import LEGACY_MAX, open_cloud
from qualification.las_fixtures import make_cloud, patch


@pytest.mark.parametrize("chunk_size,expected_sizes", [(1, [1] * 5), (2, [2, 2, 1]), (8, [5])])
def test_las_laz_equivalence(tmp_path, chunk_size, expected_sizes):
    original = make_cloud()
    for extension in ("las", "laz"):
        path = tmp_path / f"source.{extension}"
        original.write(path)
        with path.open("rb") as source, open_cloud(source) as cloud:
            report = inspect_cloud(cloud)
            assert report["point_count"] == 5
            assert report["xyz_scale"] == original.header.scales.tolist()
            assert report["xyz_offset"] == original.header.offsets.tolist()
            assert report["crs"]["epsg"] == 32632
            assert CRS.from_wkt(report["crs"]["wkt"]) == CRS.from_epsg(32632)
            assert report["crs"]["projection_records"][0]["record_id"] == 2112
            assert any(
                dim["name"] == "signal_score" and dim["extra"] for dim in report["dimensions"]
            )
            sizes = []
            offset = 0
            for points in cloud.chunks(chunk_size):
                assert (
                    points.array.tobytes()
                    == original.points.array[offset : offset + len(points)].tobytes()
                )
                for axis in ("x", "y", "z"):
                    np.testing.assert_array_equal(
                        np.asarray(points[axis]),
                        np.asarray(original[axis])[offset : offset + len(points)],
                    )
                offset += len(points)
                sizes.append(len(points))
            assert sizes == expected_sizes


@pytest.mark.parametrize("extension", ["las", "laz"])
def test_wkt_evlr(tmp_path, extension):
    path = tmp_path / f"source.{extension}"
    make_cloud(evlr=True).write(path)
    with path.open("rb") as source, open_cloud(source) as cloud:
        report = inspect_cloud(cloud)
        assert report["crs"]["epsg"] == 32632
        assert report["crs"]["projection_records"][0]["storage"] == "evlr"
        assert sum(len(points) for points in cloud.chunks(2)) == 5


def test_saturated_count_repair(tmp_path):
    original = make_cloud(legacy=True)
    path, output = tmp_path / "source.las", tmp_path / "repaired.las"
    original.write(path)
    patch(path, 107, "<I", LEGACY_MAX)
    before = path.read_bytes()
    with path.open("rb") as source, open_cloud(source) as cloud:
        report = inspect_cloud(cloud)
        assert report["stored_point_count"] == LEGACY_MAX
        assert report["point_count"] == 5
        assert report["count_source"] == "file_size"
        assert report["crs"]["epsg"] == 32632
        assert report["crs"]["projection_records"][0]["record_id"] == 34735
    with path.open("rb") as source, output.open("x+b") as staged:
        assert repair_cloud(source, staged, 2)["verified_point_records"] == 5
    repaired = laspy.read(output)
    assert repaired.header.point_count == 5
    assert repaired.header.number_of_points_by_return[:5].tolist() == [3, 2, 0, 0, 0]
    assert repaired.header.parse_crs() == original.header.parse_crs()
    assert repaired.points.array.tobytes() == original.points.array.tobytes()
    assert path.read_bytes() == before


def test_large_count_conversion_header(tmp_path):
    path = tmp_path / "legacy.las"
    make_cloud(legacy=True).write(path)
    patch(path, 107, "<I", LEGACY_MAX)
    with path.open("r+b") as source:
        with open_cloud(source) as cloud:
            layout = cloud.layout
        count = LEGACY_MAX + 42
        source.truncate(layout.offset + count * layout.record_size)
        with open_cloud(source) as cloud:
            assert cloud.header.point_count == count
        source.seek(0)
        prefix = bytearray(source.read(layout.offset))
    stats = Statistics()
    stats.count = count
    stats.maxs = stats.mins = np.zeros(3)
    upgraded = _repair_prefix(prefix, layout, stats)
    with path.open("wb") as target:
        target.write(upgraded)
        target.truncate(len(upgraded) + count * layout.record_size)
    with path.open("rb") as source, open_cloud(source) as cloud:
        assert cloud.header.point_count == cloud.layout.stored_count == count
        assert str(cloud.header.version) == "1.4"
        assert cloud.header.parse_crs().to_epsg() == 32632


@pytest.mark.parametrize(
    "change,code",
    [
        ("short_header", "truncated_las"),
        ("offset", "truncated_las"),
        ("record_size", "las_record_length_mismatch"),
        ("whole_record", "truncated_las"),
        ("partial_record", "las_record_length_mismatch"),
        ("saturated_partial", "las_record_length_mismatch"),
        ("count_mismatch", "las_count_mismatch"),
        ("truncated_laz", "invalid_laz_data"),
        ("layered_count_laz", "las_count_mismatch"),
        ("saturated_laz", "las_repair_unsupported"),
    ],
)
def test_malformed_inputs(tmp_path, change, code):
    original = make_cloud(legacy=change != "layered_count_laz")
    extension = "laz" if change.endswith("laz") else "las"
    path = tmp_path / f"source.{extension}"
    original.write(path)
    if change == "offset":
        patch(path, 96, "<I", path.stat().st_size + 1)
    if change == "record_size":
        patch(path, 105, "<H", 1)
    if change.startswith("saturated"):
        patch(path, 107, "<I", LEGACY_MAX)
    if change == "count_mismatch":
        patch(path, 107, "<I", 4)
    if change == "layered_count_laz":
        patch(path, 247, "<Q", 4)
    truncation = {
        "short_header": 100,
        "whole_record": path.stat().st_size - original.point_format.size,
        "partial_record": path.stat().st_size - 1,
        "saturated_partial": path.stat().st_size - 1,
        "truncated_laz": path.stat().st_size - 1,
    }
    if change in truncation:
        with path.open("r+b") as stream:
            stream.truncate(truncation[change])
    with path.open("rb") as source, pytest.raises(ToolError) as error, open_cloud(source):
        pytest.fail("A malformed point cloud was accepted")
    assert error.value.code == code


def test_empty_stream_and_unsupported_repair(tmp_path):
    for extension in ("las", "laz"):
        path = tmp_path / f"empty.{extension}"
        laspy.create().write(path)
        with path.open("rb") as source, open_cloud(source) as cloud:
            assert cloud.header.point_count == 0
            assert list(cloud.chunks(1)) == []
        with (
            path.open("rb") as source,
            (tmp_path / f"staged.{extension}").open("x+b") as staged,
            pytest.raises(ToolError) as error,
        ):
            repair_cloud(source, staged, 1)
        assert error.value.code == (
            "las_repair_not_needed" if extension == "las" else "las_repair_unsupported"
        )
