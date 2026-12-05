"""Synthetic LAS and LAZ fixtures shared by the reader and stdio tests."""

import struct

import laspy
import numpy as np
from pyproj import CRS


def make_cloud(*, legacy=False, evlr=False):
    cloud = laspy.create(point_format=3 if legacy else 7, file_version="1.2" if legacy else "1.4")
    cloud.header.scales = np.array([0.125, 0.03125, 0.2])
    cloud.header.offsets = np.array([231.4, -312.1, 21.3])
    cloud.add_extra_dim(laspy.ExtraBytesParams("signal_score", "3i2"))
    cloud.X = [-5, -2, 0, 4, 8]
    cloud.Y = [13, -1, 0, 8, 41]
    cloud.Z = [0, -4, 8, 6, 3]
    cloud.classification = [2, 3, 5, 2, 1]
    cloud.intensity = [65535, 40, 4, 1, 2]
    cloud.return_number = [1, 1, 2, 2, 1]
    cloud.number_of_returns = [1, 1, 2, 2, 1]
    cloud.gps_time = [110.3, 101.0, 0.0, 4.0, 6.0]
    cloud.red = [1, 2, 3, 4, 5]
    cloud.signal_score = np.arange(15, dtype=np.int16).reshape(5, 3) - 7
    cloud.header.add_crs(CRS.from_epsg(32632))
    if evlr:
        cloud.evlrs = laspy.vlrs.vlrlist.VLRList(
            cloud.header.vlrs.extract("WktCoordinateSystemVlr")
        )
    return cloud


def patch(path, byte_offset, fmt, value):
    with path.open("r+b") as output:
        output.seek(byte_offset)
        output.write(struct.pack(fmt, value))
