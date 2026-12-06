# Changelog

All notable changes to this project are documented here.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Added

- `gis_las_inspect`, `gis_las_summary` and `gis_las_repair_header` with matching
  `mcp-gis las-*` commands and a reusable Python reader. Preserves native LAS/LAZ
  point attributes and CRS metadata, and verifies legacy LAS count repairs byte
  for byte before publishing a new file (#58).

- `cadmesh_check_polylines` and `cadmesh_constrained_tin` validate hard XYZ lines
  for shared elevations, un-noded crossings, and elevation spikes, then build
  a 2DM with enforced edges and explicit permission for new crossing nodes (#62).

- `cadmesh_solid_from_contours` closes paired XYZ contours into a watertight OBJ,
  checks thickness and edge incidence, and reports enclosed volume (#64).

- `cadmesh_solid_export` publishes named closed solids as DXF, 3D GeoPackage, OBJ
  or GLB. `cadmesh_solid_export_qa` checks reopened topology, winding, volume and
  coordinate fidelity, and returns optional vertical sections (#67).

- `gis_pdf_extract` and `mcp-gis pdf-extract` extract styled paths, frames, and
  positioned text from one PDF page with optional two-point scale calibration (#54).

- `cad-photogrammetry` CLI for photo metadata grouping and CPU sparse, alignment and dense
  phases with external COLMAP/OpenMVS executables, isolated outputs and stage receipts.
  Output QA rejects missing, empty or linked required artifacts with `E_QA_FAIL`.

- `cadmesh_summary` reports usable terrain facet counts and bounds and projected XY area.
- `cadmesh_cut_plane` accepts XYZ CSV, standalone north-up rasters and DXF terrain,
  supports report-only previews, and can require a nonempty cut.
- `cadmesh_volumes_intersect` accepts the same terrain sources, reports total and
  exclusive footprint areas, and can export CSV or require positive-area overlap.
- `dxf_summary` and drawing queries accept binary DXF.
- `gis_inspect_template` for read-only PDF layout inspection with paginated neutral
  `layout-template/1` records and source-linked diagnostics.
- `gis_convert_template` for editable QGIS templates with relocatable assets,
  configurable font substitutions, and diagnostics for unresolved layout elements.
- `gis_convert_template` also emits QML for supported neutral vector and raster
  renderers, including explicitly bound PDF swatches and unsupported style results.

- `gis_diff_template` for physical-grid pixel and vector comparison of a QGIS
  layout or rendered PDF against a reference PDF, with overlay and heatmap output.
- `gis_list_elements` and `gis_adjust_element` for paginated inspection and
  hash-checked revisions of standalone QGIS layouts, with a typed patch per revision.
- Tighter editable bounds for rotated QGIS labels, preserved filled-only compound
  paths, consistent conversion diagnostics, and platform-gated atomic publication.

- `gis_admin_lookup` and `gis_cadastre_lookup` for Germany and Poland, with CRS
  transformation, intersection shares, a provider registry and source attribution.
  Public-service failures return retryable `E_EXTERNAL`.
- `cadmesh_clip_surface` for clipping TINs to XY polygons with optional holes while
  preserving source facet elevations, and `cadmesh_sample_profile` for paginated elevations
  along polylines with explicit stationing, lateral offsets, and gaps.
- `cadmesh_profiles_surface` reconstructs a TIN and 3D cross-section polylines in one
  2DM from station/offset/elevation profiles over an explicit range (#60).
- `cadmesh_daylight_line` for exact first cut and fill contact against triangulated terrain,
  with per-vertex offset distances and optional 3D DXF or GeoJSON export.
- `dxf_to_gpkg` and `gis_gpkg_to_dxf` for XYZ point, line and polygon conversion, with DXF
  layer names and configurable GeoPackage CRS assignment.
- `cadmesh_*` tool names for the mesh server; see [docs/migration-v1.md](docs/migration-v1.md).
- `structuredContent` on every MCP tool result (Rust servers and `mcp-ifc`).
- Tests: tool registry snapshot, alias behavior, `isError`, `cadctl sandbox-check` exit codes.
- Stdio qualification tests for all five servers and a [legacy CAD parity matrix](docs/qualification.md).

### Fixed

- `cadmesh_volumes_intersect` preserves zero crossings where they meet the rim of
  an equal-height region and traces shared rim edges across T-junctions in either direction.
- Raster terrain retains the triangle around any single NoData or masked corner.
- DXF terrain reads subdivision meshes with proxy graphics, and binary DXF accepts
  leading comments.
- `cadmesh_profiles_surface` pairs normalized offsets within floating-point roundoff
  while preserving source samples, uses the bisector at rounded interior vertex
  stations, and validates geometry and format before creating outputs.
- PDF layout conversion accepts a full selected PDF page directly. It groups
  adjacent glyphs into editable QGIS labels with their observed weight and style,
  aligns labels to the printed baseline, and replaces XML 1.0-forbidden label
  characters with a recorded diagnostic.
- PDF layout inspection extracts filled swatches inside nested, rectangularly
  clipped forms, with inherited optional-content names and object locators.
- PDF layout inspection tolerates rounding at rectangular clip boundaries,
  reports unsupported text-only clips, and preserves valid PDF font weights.
- Standalone QPT comparison names XML syntax failures with the parser location.
- `gis_adjust_element` accepts a batch of edits under one parent digest and
  publishes a reversible patch with the exact parent snapshot.

- `gis_diff_template` uses exact-scale PDF rasterization, detects missing straight
  edges through densified geometry comparison, and matches nearby rules and rotated
  text fragments more reliably.
- Layout comparison avoids adding a second word space after PDF text extraction and
  favors same-type matches for rules with nearly identical bounds.
- Rust MCP servers return the documented exit code 2 for missing or invalid workspace configuration.

### Changed

- Failed tool calls set `isError: true`.
- `cadctl sandbox-check` exits non-zero when the path is refused.
- `mcp-ifc` requires `mcp>=1.20` (earlier SDKs drop `isError` from returned results).
- `cadctl sandbox-check` exit codes: 0 allowed, 2 workspace not configured, 4 policy refusal.

### Deprecated

- `mesh_*` tool names (aliases of `cadmesh_*`); kept for at least one release and 90 days.
