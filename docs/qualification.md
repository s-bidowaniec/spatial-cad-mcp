# Stdio tool qualification

The [conversion](../tests/qualification/test_stdio.py) and
[surface](../tests/qualification/test_surface_stdio.py) stdio suites build the DXF, GIS and
mesh servers and use the Python MCP client to call the tools against synthetic files.
The conversion suite checks full XYZ values
independently through SQLite and WKB, including a nonuniform-Z polygon with a hole, a closed
line, and a big-endian 2D multipoint. It verifies CRS metadata, layer names, counts, unchanged
inputs, and the DXF → GeoPackage → DXF → GeoPackage round trip.

| Legacy command | MCP successor | Status | Verified scope |
| --- | --- | --- | --- |
| `cad_dxf2gpkg` | `dxf_to_gpkg` | Qualified for linear geometry | Points, lines, elevated polylines, closed boundaries and 3DFACEs become XYZ feature tables. The suite checks layer filtering, CRS assignment, and the count of skipped unsupported entities. |
| `cad_gpkg2dxf` | `gis_gpkg_to_dxf` | Qualified for linear geometry | Points, lines and polygon boundaries reopen as DXF. Multipart geometries become individual parts. The suite checks polygon ring grouping, layer attribute and table-name fallback, and zero elevation for XY input. |
| `cad_clip_surface` | `cadmesh_clip_surface` | Qualified for polygon clipping | A concave polygon with a hole cuts a sloping TIN. The suite independently checks area, the integral of elevation over the footprint, facet elevations, and material IDs. |
| Surface sampling along an axis | `cadmesh_sample_profile` | Qualified for polyline profiles | A bent axis exercises increasing and decreasing stationing, signed left and right offsets, endpoint inclusion, gaps and pagination. |

The suite checks `isError` and the standard envelope for malformed inputs, missing files,
traversal, symlink escapes, and existing mutator outputs. Simultaneous DXF conversions to the same
destination produce one complete file and one `output_exists` result.

Run both suites with `uv run pytest tests/qualification`.

The binary layout and entity conventions follow the public format specifications.
[OGC GeoPackage 1.3](https://www.geopackage.org/spec130/)
[Autodesk DXF POLYLINE reference](https://help.autodesk.com/cloudhelp/2016/ENU/AutoCAD-DXF/files/GUID-ABF6B778-BE20-4B49-9B58-A94E64CEFFF3.htm)
