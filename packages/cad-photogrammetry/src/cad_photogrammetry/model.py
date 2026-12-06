# SPDX-License-Identifier: GPL-3.0-or-later
"""Check embedded COLMAP image names before handing a model to the undistorter."""

import os
import struct
from collections.abc import Iterator
from pathlib import Path
from typing import BinaryIO

from cad_photogrammetry.config import relative_path
from cad_photogrammetry.errors import CliError

# COLMAP 3.10 reconstruction_io.cc writes an image ID, pose, camera ID, NUL-terminated
# name and a list of (x, y, point3D ID) triples in little-endian order.
_IMAGE_HEADER_SIZE = struct.calcsize("<I7dI")
_POINT_SIZE = struct.calcsize("<ddQ")
_MAX_NAME_BYTES = 4096


def _uint64(stream: BinaryIO) -> int:
    return struct.unpack("<Q", stream.read(8))[0]


def _names(path: Path) -> Iterator[str]:
    with path.open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        count = _uint64(stream)
        if not 0 < count <= size // (_IMAGE_HEADER_SIZE + 9):
            raise ValueError("Invalid number of registered images.")
        for _ in range(count):
            stream.seek(_IMAGE_HEADER_SIZE, os.SEEK_CUR)
            name = bytearray()
            while (char := stream.read(1)) != b"\0":
                if not char or len(name) >= _MAX_NAME_BYTES:
                    raise ValueError("Invalid COLMAP image name.")
                name.extend(char)
            yield name.decode("utf-8")
            points = _uint64(stream)
            if points > (size - stream.tell()) // _POINT_SIZE:
                raise ValueError("Incomplete COLMAP observations.")
            stream.seek(points * _POINT_SIZE, os.SEEK_CUR)
        if stream.tell() != size:
            raise ValueError("Unexpected trailing bytes in the COLMAP image table.")


def validate_image_names(model: Path, photos: Path) -> None:
    """Ensure every registered image can only read and write a relative name."""
    try:
        for name in _names(model / "images.bin"):
            relative = relative_path(name)
            image = (photos / relative).resolve()
            if not image.is_relative_to(photos):
                raise CliError(
                    "E_PATH_TRAVERSAL", "An image in the COLMAP model escapes the photo tree."
                )
            if not image.is_file():
                raise CliError("E_NO_DATA", "A registered image is missing from the photo tree.")
    except (ValueError, struct.error) as exc:
        raise CliError("E_SCHEMA", "Provide a valid COLMAP binary images.bin file.") from exc
