# DXF server

`dxf_summary`, layer and entity queries, and text extraction read ASCII and binary
DXF, including pre-R13 single-byte group codes. Both encodings share the same drawing
units, extent and elevation audit logic. Malformed or truncated binary data returns
`cannot_open_dxf`.

The tool index and workspace setup are in the [agent guide](../../docs/agent-guide.md).

## GeoPackage conversion

Call `dxf_summary` before `dxf_to_gpkg` to inspect the drawing. The converter reads
UTF-8 text DXF. It writes XYZ geometries to the nonempty `points`, `lines` and `polygons`
tables and stores each original DXF layer in the `layer` attribute. Open linear polylines
and LINE entities become lines. Closed linear polylines with at least three boundary
vertices and 3DFACE entities become polygons. LWPOLYLINE and 2D POLYLINE elevations become
vertex Z values. Entities outside this scope are counted in `skipped_entities`. Examples
include curves, polylines in tilted object coordinate systems, text and block inserts.

Provide a relative `dxf_path` and a new `output_name` ending in `.gpkg`. An optional
`layers` list selects DXF layers by exact, case-insensitive name. Use `epsg` to assign a CRS
to the existing coordinates. Definitions are looked up in the bundled EPSG catalog.
Supply `crs_wkt` in WKT1 if a positive EPSG code is absent from that catalog. With the CRS
omitted, the tool uses the GeoPackage undefined Cartesian CRS (SRS ID −1).

The file is published under `outputs/` in the workspace. Use `gis_summary` to inspect the
feature tables and [`gis_gpkg_to_dxf`](../mcp-gis/README.md) to convert them back.
