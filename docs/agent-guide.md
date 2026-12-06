# Agent guide

Detail moved out of AGENTS.md so that file stays short. Nothing here is new policy.

## Answers: one envelope, machine-readable codes

Every tool answers with the standard envelope:

- Success: `{"ok": true, "data": {...}, "meta": {"tool": ..., "pagination": {...}}}`
- Failure: `{"ok": false, "error": {"code", "message", "retryable", ...}}`

MCP behavior: a failed call (`"ok": false`) is returned with `isError: true`, and every result
carries the envelope as `structuredContent` (plus the same JSON as text). `cadctl sandbox-check`
exits 0 allowed, 2 not configured, 4 refused. The mesh tools use the `cadmesh_` prefix; the former `mesh_*`
names remain as deprecated aliases for at least one release and 90 days ([migration-v1.md](migration-v1.md)).

Base error codes: `workspace_not_configured`, `path_traversal`, `path_outside_workspace`,
`file_not_found`, `unsupported_format` (Rust format readers), `invalid_input`,
`cannot_open_ifc` (or format-specific equivalents),
`not_implemented` (scaffold tools), `internal_error` (`retryable: true`).

Lists are bounded (limit cap 200, `meta.limit_clamped_to` when clamped); long values are
truncated. Narrow the query or paginate instead of asking for raw dumps.

## Working rules in detail

1. Orient first: call the group's summary tool (`ifc_summary`, later `dxf_summary`,
   `gis_summary`, `hdm_summary`, `cadmesh_summary`) before any other call, and report counts
   before details.
2. Never pull raw geometry or full entity trees into your context. Use the paginated query
   tools; fetch more pages only when the task needs them.
3. Read-only tools are separate from mutating tools. Mutators (`dxf_export_slice`, `dxf_to_mesh`,
   `dxf_centerline`, `dxf_labels_to_3d`, `dxf_to_gpkg`, `gis_export_bbox`, `gis_gpkg_to_dxf`,
   `hdm_export_slice`, `cadmesh_slice_bbox`,
   `cadmesh_improve_flips`, `cadmesh_cut_plane` with `output_name`,
   `cadmesh_volumes_intersect` with `output_dxf_name` or `output_csv_name`,
   `cadmesh_daylight_line` with `output_name`, `cadmesh_to_dxf`, `cadmesh_clip_surface`,
   `cadmesh_constrained_tin`, `cadmesh_profiles_surface`, `cadmesh_solid_from_contours`,
   `cadmesh_solid_export`)
   always write a **new** file under `<workspace>/outputs` and return a structured
   diff - inputs are never modified.
4. All file arguments are relative to `MCP_CAD_WORKSPACE_ROOT`. `..` traversal,
   outside-absolute paths and symlink escapes are rejected; do not try to work around the
   sandbox, and do not loosen it to make a call pass.
5. Verify before claiming success: `uv run pytest`, `ruff check`, `cargo check`/`clippy`/`test`
   and the CI workflow must stay green after your change. Report failing checks honestly; do
   not "fix" a failing test by loosening it.
6. Keep the envelope vocabulary consistent across Python and Rust implementations
   (see [tool-design.md](tool-design.md)).
7. Do not guess file contents: IFC/DXF/GIS/HDM files can be hundreds of MB - always confirm
   through the summary/query tools, never by reading the raw file into the conversation.

## Tool index

| Group | Package | Language | Tools (bold = implemented) |
| --- | --- | --- | --- |
| BIM | `packages/mcp-ifc` | Python (ifcopenshell) | **ifc_summary**, **ifc_query_elements**, **ifc_get_psets**, **ifc_validate_required_props** |
| CAD | `packages/mcp-dxf` | Rust (rmcp + bundled SQLite for GeoPackage) | **dxf_summary**, **dxf_query_layers**, **dxf_query_entities**, **dxf_extract_text**, **dxf_export_slice**, **dxf_to_mesh**, **dxf_centerline**, **dxf_labels_to_3d**, [**dxf_to_gpkg**](../packages/mcp-dxf/README.md) |
| GIS | `packages/mcp-gis` | Rust (rusqlite + rmcp), optional Python PDF and QGIS workers | **gis_summary**, **gis_admin_lookup**, **gis_cadastre_lookup**, **gis_extract_schema**, **gis_query_features**, **gis_query_point**, **gis_export_bbox**, [**gis_gpkg_to_dxf**](../packages/mcp-gis/README.md), [**gis_inspect_template**](layout-template.md#run-the-inspector), [**gis_convert_template**](layout-template.md#generate-an-editable-qgis-template), [**gis_diff_template**](layout-template.md#compare-a-layout-with-a-reference-pdf), [**gis_list_elements**, **gis_adjust_element**](layout-template.md#adjust-elements-and-compare-revisions) |
| HDM | `packages/mcp-hdm` | Rust (pure Rust + rmcp) | **hdm_summary**, **hdm_query_timeseries**, **hdm_query_profiles**, **hdm_export_slice** |
| PDF drawing | `packages/mcp-gis` | Rust + Python PDF worker | [**gis_pdf_extract**](../packages/mcp-gis/README.md#pdf-drawings), `mcp-gis pdf-extract` |
| Point cloud | `packages/mcp-gis/las` | Rust GIS server + Python LAS/LAZ worker | [**gis_las_inspect**, **gis_las_summary**, **gis_las_repair_header**](../packages/mcp-gis/README.md#las-and-laz-point-clouds) |
| cadmesh | `packages/mcp-mesh` | Rust (rmcp + GDAL for GeoPackage) | **cadmesh_summary**, **cadmesh_query_parts**, **cadmesh_query_quality**, **cadmesh_sample_elevation**, **cadmesh_section_line**, **cadmesh_diff**, **cadmesh_slice_bbox**, **cadmesh_improve_flips**, **cadmesh_cut_plane**, **cadmesh_volumes_intersect**, **cadmesh_to_dxf**, [**cadmesh_clip_surface**, **cadmesh_sample_profile**, **cadmesh_profiles_surface**](../packages/mcp-mesh/README.md), [**cadmesh_daylight_line**](../packages/mcp-mesh/README.md#slope-daylight-lines), [**cadmesh_solid_from_contours**](../packages/mcp-mesh/README.md#build-a-solid-from-contours), [**cadmesh_solid_export**, **cadmesh_solid_export_qa**](../packages/mcp-mesh/README.md#export-and-reopen-solids) |
| CLI | `crates/cadctl` | Rust | inspect: IFC header + entity counts (no CAD libs) |
| Photogrammetry CLI | `packages/cad-photogrammetry` | Python | [`cad-photogrammetry`](photogrammetry.md) for metadata grouping and CPU COLMAP/OpenMVS phases |

Roadmaps for the scaffold groups: [architecture.md](architecture.md).

For inline XYZ polylines, start with [`cadmesh_check_polylines` before building
a constrained TIN](../packages/mcp-mesh/README.md#build-a-constrained-tin-from-xyz-polylines).

## Commit conventions

Development is AI-assisted. **Every AI agent signs its commits with its own trailer**, so the
history shows who did what:

```
Co-Authored-By: Mistral Vibe <the noreply address the tool emits>
```

Other agents use their equivalent trailer (e.g. `Co-Authored-By: Claude ...`,
`Co-Authored-By: GPT-6 Codex ...`); use every trailer of every agent that materially shaped the
commit. Human commits carry no trailer. Test and docs commits follow the same rule.

## Maintaining these docs

- New MCP tool: implement the plain function + tests first, then the FastMCP/rmcp wrapper with
  an identical name, then update this index, the package README and [tool-design.md](tool-design.md).
- New package: mirror the existing scaffold layout (Cargo.toml inheriting workspace fields,
  `src/main.rs` stdio entry, `src/server.rs` with tools), keep the section here in sync.
- The sandbox rules in [security.md](security.md) are binding: changes require
  reviewer attention in the PR description.

## Setup in detail


- Python side: uv workspace (Python 3.11+).
  ```bash
  uv sync --all-packages
  uv run pytest; uv run ruff check . && uv run ruff format --check .
  ```
- Rust side: cargo workspace (edition 2024, Rust 1.88+).
  ```bash
  cargo check --workspace; cargo test --workspace
  cargo run -p cadctl -- inspect path/to/model.ifc --top 10
  ```
- The pytest stdio qualification tests need Cargo to build the four Rust servers.
- Building the GIS and mesh servers requires GDAL development libraries.
  The GIS server also uses GDAL's PROJ and GEOS support.
- Every MCP server is stdio-only and refuses to start without `MCP_CAD_WORKSPACE_ROOT`.
  No tool can touch anything outside that root (see [security.md](security.md)).
- Client config (any MCP host): copy from [examples/mcp.json](../examples/mcp.json);
  sample agent prompts: [examples/prompts/agent-prompts.md](../examples/prompts/agent-prompts.md).

