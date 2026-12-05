"""Metadata, streaming statistics and lossless legacy header repair."""

from __future__ import annotations

import base64
import os
import struct
from contextlib import suppress
from itertools import zip_longest
from typing import TYPE_CHECKING

import numpy as np
from pyproj.exceptions import CRSError

from mcp_cad_core.responses import ToolError

from .reader import HEADER_SIZES, LEGACY_MAX, open_cloud

if TYPE_CHECKING:
    from typing import BinaryIO

    import laspy

    from .reader import Cloud, Layout


MAX_HEADER_SIZE = (1 << 16) - 1


def inspect_cloud(cloud: Cloud) -> dict:
    """Describe the validated file, including its dimension layout and CRS records."""
    header = cloud.header
    crs = None
    # The source projection records are available even if conversion fails.
    with suppress(CRSError, ValueError):
        crs = header.parse_crs()
    return {
        "version": str(header.version),
        "format": "laz" if cloud.layout.compressed else "las",
        "point_format": header.point_format.id,
        "point_record_length": cloud.layout.record_size,
        "point_data_offset": cloud.layout.offset,
        "stored_point_count": cloud.layout.stored_count,
        "point_count": header.point_count,
        "count_source": (
            "file_size" if cloud.layout.saturated and not cloud.layout.compressed else "header"
        ),
        "legacy_count_saturated": cloud.layout.saturated,
        "header_return_counts": header.number_of_points_by_return.tolist(),
        "xyz_scale": header.scales.tolist(),
        "xyz_offset": header.offsets.tolist(),
        "header_bounds": [header.mins.tolist(), header.maxs.tolist()],
        "dimensions": [
            {
                "name": dim.name,
                "kind": dim.kind.name,
                "bits": dim.num_bits,
                "elements": dim.num_elements,
                "extra": not dim.is_standard,
            }
            for dim in header.point_format.dimensions
        ],
        "crs": {
            "epsg": crs.to_epsg() if crs is not None else None,
            "wkt": crs.to_wkt() if crs is not None else None,
            "projection_records": [
                {
                    "storage": record.storage,
                    "record_id": record.record_id,
                    "payload_base64": base64.b64encode(record.payload).decode("ascii"),
                }
                for record in cloud.projection
            ],
        },
    }


class Statistics:
    """Fixed-size accumulators for a stream of native point records."""

    def __init__(self, *, las_1_0: bool = False) -> None:
        self.mins = np.full(3, np.inf)
        self.maxs = np.full(3, -np.inf)
        self.returns = np.zeros(16, dtype=np.uint64)
        self.classes = np.zeros(256, dtype=np.uint64)
        self.count = 0
        self.las_1_0 = las_1_0

    def add(self, points: laspy.ScaleAwarePointRecord) -> None:
        """Accumulate scaled bounds and discrete attributes."""
        self.count += len(points)
        for axis, name in enumerate(("x", "y", "z")):
            values = np.asarray(points[name])
            self.mins[axis] = min(self.mins[axis], values.min())
            self.maxs[axis] = max(self.maxs[axis], values.max())
        self.returns += np.bincount(np.asarray(points.return_number), minlength=16).astype(
            np.uint64
        )
        classes = points.array["raw_classification"] if self.las_1_0 else points.classification
        self.classes += np.bincount(np.asarray(classes), minlength=256).astype(np.uint64)

    def as_dict(self) -> dict:
        """Summarize decoded points without returning raw geometry."""
        return {
            "point_count": self.count,
            "bounds": [self.mins.tolist(), self.maxs.tolist()] if self.count else None,
            "classification_counts": {
                str(code): int(count) for code, count in enumerate(self.classes) if count
            },
            "return_number_counts": {
                str(code): int(count) for code, count in enumerate(self.returns) if count
            },
        }


def summarize_cloud(cloud: Cloud, chunk_size: int) -> dict:
    """Read the whole stream once and summarize its decoded points."""
    stats = Statistics(las_1_0=cloud.layout.minor == 0)
    for points in cloud.chunks(chunk_size):
        stats.add(points)
    return stats.as_dict()


def _repair_prefix(prefix: bytearray, layout: Layout, stats: Statistics) -> bytearray:
    returns = stats.returns.tolist()
    count = stats.count
    if count > LEGACY_MAX:
        # Keep the original point format, public-header extensions and VLR bytes.
        # Upgrade only the public header and shift the point-data address.
        insert = HEADER_SIZES[layout.minor]
        growth = HEADER_SIZES[4] - insert
        if layout.header_size + growth > MAX_HEADER_SIZE:
            raise ToolError("las_repair_unsupported", "The expanded public header would overflow.")
        prefix[insert:insert] = bytes(growth)
        prefix[25] = 4
        struct.pack_into("<HI", prefix, 94, layout.header_size + growth, layout.offset + growth)
        struct.pack_into("<6I", prefix, 107, *([0] * 6))
        struct.pack_into("<16Q", prefix, 247, count, *returns[1:])
    else:
        struct.pack_into("<6I", prefix, 107, count, *returns[1:6])
    for axis, (maximum, minimum) in enumerate(zip(stats.maxs, stats.mins, strict=True)):
        struct.pack_into(
            "<2d", prefix, 179 + axis * 16, maximum if count else 0, minimum if count else 0
        )
    return prefix


def _verify(source: BinaryIO, staged: BinaryIO, chunk_size: int) -> None:
    with open_cloud(source) as original, open_cloud(staged) as repaired:
        expected, actual = original.header, repaired.header
        if (
            repaired.layout.stored_count != expected.point_count
            or actual.point_format != expected.point_format
            or not np.array_equal(actual.scales, expected.scales)
            or not np.array_equal(actual.offsets, expected.offsets)
            or repaired.projection != original.projection
        ):
            raise ToolError(
                "las_verification_failed", "The repaired header changed point decoding."
            )
        for before, after in zip_longest(original.chunks(chunk_size), repaired.chunks(chunk_size)):
            if (
                before is None
                or after is None
                or (memoryview(before.array).cast("B") != memoryview(after.array).cast("B"))
            ):
                raise ToolError(
                    "las_verification_failed", "A repaired point record differs from the source."
                )


def repair_cloud(source: BinaryIO, staged: BinaryIO, chunk_size: int) -> dict:
    """Write a new LAS copy to an empty staging file and verify every point record."""
    initial = os.fstat(source.fileno())
    with open_cloud(source) as cloud:
        layout = cloud.layout
        if layout.compressed:
            raise ToolError(
                "las_repair_unsupported", "Header repair requires an uncompressed LAS file."
            )
        if cloud.header.global_encoding.waveform_data_packets_external:
            raise ToolError(
                "las_repair_unsupported",
                "Header repair cannot publish an external waveform companion.",
            )
        if not layout.saturated or layout.stored_count == cloud.header.point_count:
            raise ToolError(
                "las_repair_not_needed", "The LAS header has no recoverable count discrepancy."
            )
        promote = cloud.header.point_count > LEGACY_MAX
        if promote and layout.minor == 0:
            raise ToolError(
                "las_repair_unsupported",
                "LAS 1.0 uses different point-field semantics and cannot be promoted by header repair.",
            )
        source.seek(0)
        prefix = bytearray(source.read(layout.offset))
        if promote:
            staged.seek(HEADER_SIZES[4] - HEADER_SIZES[layout.minor])
        staged.write(prefix)
        stats = Statistics(las_1_0=layout.minor == 0)
        for points in cloud.chunks(chunk_size):
            staged.write(memoryview(points.array).cast("B"))
            stats.add(points)
        staged.seek(0)
        staged.write(_repair_prefix(prefix, layout, stats))
        staged.flush()
    _verify(source, staged, chunk_size)
    final = os.fstat(source.fileno())
    if (initial.st_size, initial.st_mtime_ns, initial.st_ctime_ns) != (
        final.st_size,
        final.st_mtime_ns,
        final.st_ctime_ns,
    ):
        raise ToolError("las_verification_failed", "The source changed during header repair.")
    return {
        "point_count_before": layout.stored_count,
        "point_count_after": stats.count,
        "version_before": f"1.{layout.minor}",
        "version_after": f"1.{prefix[25]}",
        "verified_point_records": stats.count,
    }
