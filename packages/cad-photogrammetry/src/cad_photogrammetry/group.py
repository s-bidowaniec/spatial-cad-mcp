# SPDX-License-Identifier: GPL-3.0-or-later
"""Group supplied photo metadata into capture sessions."""

import math
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cad_photogrammetry.config import read_json
from cad_photogrammetry.errors import CliError

_MAX_PAGE = 200
_MAX_NAME_BYTES = 4096
_EARTH_RADIUS_METRES = 6_371_008.8


@dataclass(frozen=True)
class Photo:
    """A name, timestamp and optional geographic coordinates."""

    name: str
    time: datetime
    latitude: float | None = None
    longitude: float | None = None


def _coordinate(value: Any, maximum: float) -> float | None:
    if value is None:
        return None
    if type(value) not in (int, float) or not -maximum <= value <= maximum:
        raise ValueError("Invalid geographic coordinate.")
    return float(value)


def _photo(row: Any) -> Photo:
    if not isinstance(row, dict) or row.keys() - {"name", "time", "latitude", "longitude"}:
        raise ValueError("Invalid photo row.")
    name = row["name"]
    if not isinstance(name, str) or not name or len(name.encode("utf-8")) > _MAX_NAME_BYTES:
        raise ValueError("Invalid photo name.")
    timestamp = datetime.fromisoformat(row["time"])
    if timestamp.utcoffset() is not None:
        timestamp = timestamp.astimezone(UTC)
    return Photo(
        name,
        timestamp,
        _coordinate(row.get("latitude"), 90),
        _coordinate(row.get("longitude"), 180),
    )


def _distance_metres(first: Photo, second: Photo) -> float:
    if (
        first.latitude is None
        or first.longitude is None
        or second.latitude is None
        or second.longitude is None
    ):
        return 0
    lat1, lat2 = math.radians(first.latitude), math.radians(second.latitude)
    dlat = lat2 - lat1
    dlon = math.radians(second.longitude - first.longitude)
    haversine = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 2 * _EARTH_RADIUS_METRES * math.asin(math.sqrt(min(1, max(0, haversine))))


def _connected(first: Photo, second: Photo, time_gap: float, gps_gap: float) -> bool:
    return (second.time - first.time).total_seconds() <= time_gap and _distance_metres(
        first, second
    ) <= gps_gap


def groups(
    metadata: Path, time_gap: float, gps_gap: float, offset: int, limit: int
) -> dict[str, Any]:
    """Build a bounded page of sorted photo groups."""
    if not all(math.isfinite(gap) and gap > 0 for gap in (time_gap, gps_gap)):
        raise CliError("E_PARAM", "Use positive, finite grouping thresholds.")
    if offset < 0 or not 1 <= limit <= _MAX_PAGE:
        raise CliError("E_PARAM", "Use a nonnegative offset and a limit between 1 and 200.")
    rows = read_json(metadata, "E_SCHEMA")
    if not isinstance(rows, list):
        raise CliError("E_SCHEMA", "Provide a JSON array of photo metadata rows.")
    try:
        photos = sorted(map(_photo, rows), key=lambda photo: (photo.time, photo.name))
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise CliError(
            "E_SCHEMA", "Check photo names, ISO timestamps, timezone consistency and coordinates."
        ) from exc
    page: list[list[str]] = []
    group_index = -1
    group_offset = 0
    end = offset + limit
    for index, photo in enumerate(photos):
        new_group = index == 0 or not _connected(photos[index - 1], photo, time_gap, gps_gap)
        group_index += new_group
        if offset <= index < end:
            if not page:
                group_offset = group_index
            if new_group or not page:
                page.append([])
            page[-1].append(photo.name)
    return {
        "groups": page,
        "group_offset": group_offset,
        "group_count": group_index + 1,
        "photo_count": len(photos),
        "next_cursor": end if end < len(photos) else None,
    }
