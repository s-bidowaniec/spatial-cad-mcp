"""Validate point-data boundaries before exposing native laspy records."""

from __future__ import annotations

import io
import os
import struct
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING

import laspy
import lazrs
import numpy as np

from mcp_cad_core.responses import ToolError

if TYPE_CHECKING:
    from collections.abc import Iterator
    from typing import BinaryIO

LEGACY_MAX = (1 << 32) - 1
WAVEFORM_VERSION = 3
EXTENDED_COUNT_VERSION = 4
LASZIP_HEADER_SIZE = 34
LAYERED_COMPRESSION = 3
LAYER_COUNTS = {10: 9, 11: 1, 12: 2, 13: 1}
BYTE14_ITEM = 14
MAX_COMPRESSED_CHUNK_BYTES = 64 * 1024**2
DEFAULT_CHUNK_SIZE = 100_000
MAX_CHUNK_BYTES = 16 * 1024**2
MAX_METADATA_BYTES = 16 * 1024**2
HEADER_SIZES = {0: 227, 1: 227, 2: 227, 3: 235, 4: 375}
LAST_POINT_FORMAT = {0: 1, 1: 1, 2: 3, 3: 5, 4: 10}
MAX_LAZ_CHUNKS = 2_000_000


@dataclass(frozen=True)
class Layout:
    """LAS public header fields used to establish trusted byte ranges."""

    minor: int
    header_size: int
    offset: int
    record_size: int
    point_format: int
    compressed: bool
    stored_count: int
    waveform_start: int
    evlr_start: int
    evlr_count: int
    point_end: int

    @property
    def saturated(self) -> bool:
        """Whether the authoritative point count is a saturated legacy field."""
        return self.minor < EXTENDED_COUNT_VERSION and self.stored_count == LEGACY_MAX


def _malformed(message: str) -> ToolError:
    return ToolError("malformed_las_header", message)


def _truncated(message: str) -> ToolError:
    return ToolError("truncated_las", message)


def _layout(source: BinaryIO) -> Layout:
    size = os.fstat(source.fileno()).st_size
    source.seek(0)
    prefix = source.read(HEADER_SIZES[4])
    if len(prefix) < HEADER_SIZES[0]:
        raise _truncated("The public LAS header is incomplete.")
    if prefix[:4] != b"LASF":
        raise ToolError("unsupported_format", "Supply a LAS or LAZ point cloud.")
    major, minor = prefix[24:26]
    if major != 1 or minor not in HEADER_SIZES:
        raise ToolError("unsupported_format", "Use LAS version 1.0 through 1.4.")
    header_size, offset = struct.unpack_from("<HI", prefix, 94)
    if header_size < HEADER_SIZES[minor] or offset < header_size:
        raise _malformed("The public header size or point-data offset is invalid.")
    if offset > size:
        raise _truncated("The point-data offset is beyond the end of the file.")
    if offset > MAX_METADATA_BYTES:
        raise ToolError("las_limit_exceeded", "The header and VLRs exceed the metadata limit.")
    format_flags, record_size, legacy_count = struct.unpack_from("<BHI", prefix, 104)
    point_format = format_flags & 0x3F
    if format_flags & 0x40 or point_format > LAST_POINT_FORMAT[minor]:
        raise _malformed("The point format is invalid for this LAS version.")
    waveform_start = struct.unpack_from("<Q", prefix, 227)[0] if minor >= WAVEFORM_VERSION else 0
    evlr_start, evlr_count, extended_count = (
        struct.unpack_from("<QIQ", prefix, 235) if minor >= EXTENDED_COUNT_VERSION else (0, 0, 0)
    )
    point_end = _point_end(offset, size, waveform_start, evlr_start, evlr_count)
    return Layout(
        minor,
        header_size,
        offset,
        record_size,
        point_format,
        bool(format_flags & 0x80),
        extended_count if minor >= EXTENDED_COUNT_VERSION else legacy_count,
        waveform_start,
        evlr_start,
        evlr_count,
        point_end,
    )


def _point_end(offset: int, size: int, waveform: int, evlr: int, evlr_count: int) -> int:
    if bool(evlr) != bool(evlr_count):
        raise _malformed("The EVLR offset and count disagree.")
    for boundary in (waveform, evlr):
        if boundary and boundary < offset:
            raise _malformed("A waveform or EVLR offset precedes the point data.")
        if boundary > size:
            raise _truncated("A waveform or EVLR offset is beyond the end of the file.")
    return min(waveform or size, evlr or size)


@dataclass(frozen=True)
class ProjectionRecord:
    """Unmodified projection VLR or EVLR payload."""

    storage: str
    record_id: int
    payload: bytes


def _validate_records(
    source: BinaryIO, start: int, end: int, count: int, *, extended: bool
) -> list[ProjectionRecord]:
    header_size, length_offset, field = (60, 20, "<Q") if extended else (54, 20, "<H")
    if extended and end - start > MAX_METADATA_BYTES:
        raise ToolError("las_limit_exceeded", "The extended metadata exceeds the metadata limit.")
    source.seek(start)
    projection = []
    for _ in range(count):
        if source.tell() + header_size > end:
            raise _truncated("A variable-length record header is incomplete.")
        record = source.read(header_size)
        length = struct.unpack_from(field, record, length_offset)[0]
        if source.tell() + length > end:
            raise _truncated("A variable-length record payload exceeds its data region.")
        if record[2:18].split(b"\0", 1)[0] == b"LASF_Projection":
            (record_id,) = struct.unpack_from("<H", record, 18)
            projection.append(
                ProjectionRecord("evlr" if extended else "vlr", record_id, source.read(length))
            )
        else:
            source.seek(length, os.SEEK_CUR)
    return projection


def _open_reader(
    source: BinaryIO, layout: Layout
) -> tuple[laspy.LasReader, list[ProjectionRecord]]:
    if layout.record_size < laspy.PointFormat(layout.point_format).size:
        raise ToolError(
            "las_record_length_mismatch", "The record is shorter than its point format."
        )
    source.seek(100)
    vlr_count = struct.unpack("<I", source.read(4))[0]
    projection = _validate_records(
        source, layout.header_size, layout.offset, vlr_count, extended=False
    )
    if layout.evlr_count:
        projection += _validate_records(
            source,
            layout.evlr_start,
            os.fstat(source.fileno()).st_size,
            layout.evlr_count,
            extended=True,
        )
    source.seek(0)
    try:
        reader = laspy.open(
            source, closefd=False, read_evlrs=True, laz_backend=laspy.LazBackend.Lazrs
        )
    except laspy.LaspyException as exc:
        if str(exc).startswith("Incoherent point size"):
            raise ToolError(
                "las_record_length_mismatch", "Extra dimensions exceed the point record length."
            ) from exc
        raise _malformed("The LAS header or variable-length records could not be decoded.") from exc
    except (ValueError, KeyError, OverflowError, TypeError, struct.error) as exc:
        raise _malformed("The LAS header or variable-length records could not be decoded.") from exc
    header = reader.header
    if not np.all(np.isfinite([header.scales, header.offsets, header.mins, header.maxs])):
        raise _malformed("The coordinate transform and bounds must be finite.")
    if np.any(header.scales <= 0) or not np.all(
        np.isfinite(np.abs(header.offsets) + header.scales * (1 << 31))
    ):
        raise _malformed("The coordinate scales must be positive and yield finite coordinates.")
    return reader, projection


def _las_count(layout: Layout) -> int:
    if layout.saturated and layout.waveform_start:
        raise ToolError(
            "las_repair_unsupported",
            "A saturated legacy count cannot be inferred from file size with internal waveforms.",
        )
    count, partial = divmod(layout.point_end - layout.offset, layout.record_size)
    if partial:
        raise ToolError(
            "las_record_length_mismatch", "The point-data region ends with a partial record."
        )
    if layout.saturated:
        return count
    if count < layout.stored_count:
        raise _truncated("The point-data region contains fewer records than the header declares.")
    if count > layout.stored_count:
        raise ToolError(
            "las_count_mismatch", "The point-data region contains more records than declared."
        )
    return count


@contextmanager
def _laz_errors() -> Iterator[None]:
    try:
        yield
    except (lazrs.LazrsError, laspy.LaspyException, OSError, ValueError, OverflowError) as exc:
        raise ToolError(
            "invalid_laz_data", "The compressed point data or chunk table is invalid."
        ) from exc


def _laz_table_offset(source: BinaryIO, layout: Layout) -> tuple[int, int]:
    end = layout.point_end
    source.seek(layout.offset)
    pointer = source.read(8)
    if layout.offset + 8 > end:
        raise _truncated("The LAZ chunk-table pointer is incomplete.")
    (table,) = struct.unpack("<q", pointer)
    if table == -1:
        end -= 8  # Streamed LAZ stores the pointer at EOF.
        if end != os.fstat(source.fileno()).st_size - 8 or end < layout.offset + 8:
            raise ToolError(
                "unsupported_format", "The streamed LAZ chunk-table layout is unsupported."
            )
        source.seek(end)
        (table,) = struct.unpack("<q", source.read(8))
    if table == layout.offset:
        raise ToolError("unsupported_format", "The LAZ stream has no finalized chunk table.")
    if table < layout.offset + 8 or table + 8 > end:
        raise _truncated("The LAZ chunk-table offset is outside the compressed data region.")
    return table, end


def _check_laz(source: BinaryIO, reader: laspy.LasReader, layout: Layout) -> None:
    if layout.saturated:
        raise ToolError(
            "las_repair_unsupported",
            "The saturated legacy LAZ count cannot be inferred losslessly.",
        )
    records = reader.header.vlrs.get("LasZipVlr")
    if len(records) != 1 or len(records[0].record_data) < LASZIP_HEADER_SIZE:
        raise _malformed("LAZ requires one complete LASzip VLR.")
    record_data = records[0].record_data
    compressor = struct.unpack_from("<H", record_data)[0]
    if compressor not in (2, LAYERED_COMPRESSION):
        raise ToolError("unsupported_format", "Use a LAZ file with chunked compression.")
    if len(record_data) != LASZIP_HEADER_SIZE + 6 * struct.unpack_from("<H", record_data, 32)[0]:
        raise _malformed("The LASzip item list has an invalid length.")
    with _laz_errors():
        vlr = lazrs.LazVlr(record_data)
        if vlr.item_size() != layout.record_size:
            raise ToolError(
                "las_record_length_mismatch", "LASzip items disagree with the point record length."
            )
        entries = _check_laz_table(source, layout, vlr)
        if compressor == LAYERED_COMPRESSION:
            items = struct.iter_unpack("<HHH", record_data[LASZIP_HEADER_SIZE:])
            try:
                layers = sum(
                    size if item == BYTE14_ITEM else LAYER_COUNTS[item] for item, size, _ in items
                )
            except KeyError as exc:
                raise _malformed("The layered LASzip item list contains an invalid type.") from exc
            _check_laz_layers(source, layout, entries, vlr, layers)
    source.seek(layout.offset)


def _check_laz_table(source: BinaryIO, layout: Layout, vlr: lazrs.LazVlr) -> list[tuple[int, int]]:
    table, end = _laz_table_offset(source, layout)
    if end - table > MAX_METADATA_BYTES:
        raise ToolError("las_limit_exceeded", "The LAZ chunk table exceeds the metadata limit.")
    source.seek(table)
    encoded = source.read(end - table)
    version, chunks = struct.unpack_from("<II", encoded)
    if version != 0:
        raise _malformed("The LAZ chunk table has an unsupported version.")
    if chunks > MAX_LAZ_CHUNKS:
        raise ToolError("las_limit_exceeded", "The LAZ chunk table exceeds the entry limit.")
    entries = lazrs.read_chunk_table_only(io.BytesIO(encoded), vlr)
    if (
        len(entries) != chunks
        or any(size == 0 for _, size in entries)
        or sum(size for _, size in entries) != table - layout.offset - 8
    ):
        raise ToolError("invalid_laz_data", "The LAZ chunk table does not match the data region.")
    chunk_size = vlr.chunk_size()
    if vlr.uses_variable_size_chunks():
        count_matches = sum(count for count, _ in entries) == layout.stored_count
    else:
        count_matches = chunk_size > 0 and (
            chunks == (layout.stored_count + chunk_size - 1) // chunk_size
        )
    if not count_matches:
        raise ToolError("las_count_mismatch", "The LAZ chunk table disagrees with the point count.")
    return entries


def _check_laz_layers(
    source: BinaryIO,
    layout: Layout,
    entries: list[tuple[int, int]],
    vlr: lazrs.LazVlr,
    layers: int,
) -> None:
    # Each chunk starts with a raw point, its count, and a byte length for each layer.
    start = layout.offset + 8
    remaining = layout.stored_count
    prefix_size = layout.record_size + 4 * (layers + 1)
    for count, size in entries:
        if size > MAX_COMPRESSED_CHUNK_BYTES:
            raise ToolError("las_limit_exceeded", "A compressed LAZ chunk exceeds the byte limit.")
        if size < prefix_size:
            raise _truncated("A layered LAZ chunk header is incomplete.")
        source.seek(start + layout.record_size)
        actual, *lengths = struct.unpack(f"<{layers + 1}I", source.read(4 * (layers + 1)))
        expected = count if vlr.uses_variable_size_chunks() else min(remaining, vlr.chunk_size())
        if actual != expected:
            raise ToolError(
                "las_count_mismatch", "A layered LAZ chunk has an unexpected point count."
            )
        if sum(lengths) != size - prefix_size:
            raise ToolError("invalid_laz_data", "Layer lengths disagree with the LAZ chunk size.")
        remaining -= actual
        start += size


@dataclass
class Cloud:
    """An open point cloud. Iterate once with native fields, scales and offsets intact."""

    reader: laspy.LasReader
    layout: Layout
    projection: list[ProjectionRecord]

    @property
    def header(self) -> laspy.LasHeader:
        """Decoded metadata with the validated or recovered point count."""
        return self.reader.header

    def chunks(self, chunk_size: int = DEFAULT_CHUNK_SIZE) -> Iterator[laspy.ScaleAwarePointRecord]:
        """Yield up to chunk_size records at a time, subject to a byte cap."""
        if chunk_size < 1:
            raise ToolError("invalid_input", "chunk_size must be at least 1.")
        limit = min(chunk_size, MAX_CHUNK_BYTES // self.layout.record_size)
        remaining = self.header.point_count - self.reader.points_read
        iterator = self.reader.chunk_iterator(limit)
        while remaining:
            with _laz_errors() if self.layout.compressed else _las_errors():
                points = next(iterator, None)
            if points is None or len(points) != min(remaining, limit):
                raise _truncated("A point chunk ended before its expected record count.")
            remaining -= len(points)
            yield points


@contextmanager
def _las_errors() -> Iterator[None]:
    try:
        yield
    except (OSError, ValueError) as exc:
        raise _truncated("The point records could not be read completely.") from exc


@contextmanager
def open_cloud(source: BinaryIO) -> Iterator[Cloud]:
    """Open a caller-owned seekable binary file without loading its points."""
    layout = _layout(source)
    reader, projection = _open_reader(source, layout)
    with reader:
        if layout.compressed:
            _check_laz(source, reader, layout)
        else:
            reader.header.point_count = _las_count(layout)
        yield Cloud(reader, layout, projection)
