# GIS server

The tool index and workspace setup are in the [agent guide](../../docs/agent-guide.md).

## DXF conversion

Call `gis_summary` before `gis_gpkg_to_dxf` to inspect the feature tables. Provide a
relative `dataset_path` to a standalone GeoPackage and a new `output_name` ending in
`.dxf`. Close dataset writers and checkpoint any pending writes before conversion.
The `layer_field` argument defaults to `layer`. If the column or its value is missing
or empty, the feature table name becomes the DXF layer name.

Points become DXF POINT entities. Lines and polygon boundaries become 3D POLYLINE entities.
DXF extended data links each polygon's boundaries so that
[`dxf_to_gpkg`](../mcp-dxf/README.md) can reconstruct the exterior and holes. Multipart
features and geometry collections become individual parts. Empty geometries are counted
and skipped. Existing XYZ values are preserved, and XY coordinates receive Z=0. CRS and
measure values are omitted from the drawing. Assign the source CRS when converting the
DXF back to GeoPackage.

The file is published under `outputs/` in the workspace. Use `dxf_summary` to inspect
the drawing.
