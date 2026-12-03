# DXF and GeoPackage conversion qualification

The [stdio suite](../tests/qualification/test_stdio.py) builds both servers and uses the Python
MCP client to discover and call the tools against synthetic files. It checks full XYZ values
independently through SQLite and WKB, including a nonuniform-Z polygon with a hole, a closed
line, and a big-endian 2D multipoint. It verifies CRS metadata, layer names, counts, unchanged
inputs, and the DXF → GeoPackage → DXF → GeoPackage round trip.

| Legacy command | MCP successor | Status | Verified scope |
| --- | --- | --- | --- |
| `cad_dxf2gpkg` | `dxf_to_gpkg` | Qualified for linear geometry | Points, lines, elevated polylines, closed boundaries and 3DFACEs become XYZ feature tables. The suite checks layer filtering, CRS assignment, and the count of skipped unsupported entities. |
| `cad_gpkg2dxf` | `gis_gpkg_to_dxf` | Qualified for linear geometry | Points, lines and polygon boundaries reopen as DXF. Multipart geometries become individual parts. The suite checks polygon ring grouping, layer attribute and table-name fallback, and zero elevation for XY input. |

Both tools return `isError` and the standard envelope for malformed inputs, missing files,
traversal, symlink escapes, and existing outputs. Simultaneous DXF conversions to the same
destination produce one complete file and one `output_exists` result.

Run the suite with `uv run pytest tests/qualification/test_stdio.py`.

The binary layout and entity conventions follow the public format specifications.
[OGC GeoPackage 1.3](https://www.geopackage.org/spec130/)
[Autodesk DXF POLYLINE reference](https://help.autodesk.com/cloudhelp/2016/ENU/AutoCAD-DXF/files/GUID-ABF6B778-BE20-4B49-9B58-A94E64CEFFF3.htm)
