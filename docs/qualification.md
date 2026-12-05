# Stdio tool qualification and legacy CAD parity

The stdio suite starts all five shipped servers with a temporary workspace and uses the Python
MCP SDK for initialization, discovery and tool calls. Each server rejects an unset workspace
and a file supplied as the workspace root with exit code 2 and empty stdout. The suite verifies
the `ifc_`, `dxf_`, `gis_`, `hdm_` and `cadmesh_` namespaces, including the deprecated
`mesh_*` aliases. Summaries return the expected counts for synthetic fixtures.
The [startup and legacy workflow tests](../tests/qualification/test_successor_stdio.py) share
server builds with the [conversion](../tests/qualification/test_stdio.py),
[surface](../tests/qualification/test_surface_stdio.py), and
[daylight](../tests/qualification/test_daylight_stdio.py) and
[surface reconstruction](../tests/qualification/test_profiles_surface_stdio.py) tests.

The DXF slice and GeoJSON export reopen through MCP with matching entity or feature metadata,
including coordinate bounds. The DXF slice also checks that a second write to the same output
name is refused. The DXF → 2DM → DXF test checks face counts, 3D bounds and vertex elevations
after reconversion. These file workflows verify that the source bytes are preserved.

The mesh tests sample a two-triangle square with elevation `z = x - 1` on `[0, 2]²`.
The section follows `y = 1` and crosses both triangles. Against a flat surface at `z = 0`,
the common area is 4, cut and fill volumes are each 1, and the zero-line has length 2 at
`x = 1`. The plane cut and intersection outputs reopen as DXF with the expected extents.

The DXF → GeoPackage → DXF → GeoPackage tests check XYZ values independently through SQLite
and WKB, including a nonuniform-Z polygon with a hole, a closed line, and a big-endian XY
multipoint. They also verify CRS metadata, layer names, counts, and unchanged inputs.

The suite checks `path_traversal`, `path_outside_workspace` and `file_not_found` on every
summary tool. The Rust servers return `unsupported_format` for unsupported extensions.
Malformed binary DXF returns `cannot_open_dxf`, and malformed IFC returns `cannot_open_ifc`.
Each failure sets `isError` and
supplies `structuredContent` with the same envelope as the JSON text content. The conversion
and surface tests also cover malformed arguments, symlink escapes, and existing outputs.
Concurrent DXF conversions or daylight exports to the same destination produce one complete
file and one `output_exists` result.

The [terrain parity cases](../tests/qualification/test_parity_stdio.py) cover usable-facet
census and bounds, XYZ CSV cuts, NoData on a north-up raster, constrained DXF triangulation,
empty-cut preview and refusal, the rim of equal-height regions, exclusive footprint areas,
the exported quantities CSV, and ASCII/binary drawing summary equivalence.

## Legacy command mapping

The 21 entries come from the CAD3D rows in `TOOL_MAP.md`, cross-checked against the legacy
`cad3d.__main__.COMMANDS` registry, its command implementations, and the current MCP source.
**Qualified** means the suite verified the core operation on the stated synthetic inputs.
**Partial** means the successor covers part of the legacy workflow. **Gap** means the legacy
operation still lacks an equivalent. The tests exercise the current MCP interface using analytical
expectations and read-back checks. The legacy column is based on source review.

| Legacy command | Successor and source | Status | Scope and remaining differences |
| --- | --- | --- | --- |
| `cad_section` | [`cadmesh_section_line`](../packages/mcp-mesh/src/server.rs#L507), [`cadmesh_sample_profile`](../packages/mcp-mesh/src/server.rs#L546) | Partial | Verified fixed-station samples along a straight segment and along a bent axis. Legacy cuts exactly at every facet crossing along a polyline and writes DXF or CSV. |
| `cad_sections` | [`cadmesh_section_line`](../packages/mcp-mesh/src/server.rs#L507) | Partial | Callers can sample individual segments. Legacy derives station-based perpendicular sections from a supplied alignment. |
| `cad_cut_plane` | [`cadmesh_cut_plane`](../packages/mcp-mesh/README.md#inspect-and-cut-terrain) | Qualified | Mesh, XYZ CSV, standalone raster and DXF terrain inputs. Reports a preview or publishes DXF. `require_nonempty` enables refusal on a miss. |
| `cad_intersect` | [`cadmesh_volumes_intersect`](../packages/mcp-mesh/README.md#compare-surfaces) | Qualified | Optional DXF zero-lines include verified true crossings and a tolerance-band rim. `require_overlap` enables refusal on disjoint or edge-only footprints. |
| `cad_volumes` | [`cadmesh_volumes_intersect`](../packages/mcp-mesh/README.md#compare-surfaces) | Qualified | Cut, fill, net volume, total, common and exclusive footprint areas verified on 2DM, including CSV read-back. |
| `cad_drape_profile` | [`cadmesh_sample_elevation`](../packages/mcp-mesh/src/server.rs#L468) is a related primitive | Gap | Sampling reads Z from a surface at XY. Legacy calibrates a longitudinal profile drawing and maps its elevations onto an alignment, then writes 3D lines. |
| `cad_drape_sections` | [`cadmesh_sample_elevation`](../packages/mcp-mesh/src/server.rs#L468) is a related primitive | Gap | Legacy calibrates framed cross-section drawings and maps them to alignment stations with offsets and elevations. |
| `cad_labels_to_3d` | [`dxf_labels_to_3d`](../packages/mcp-dxf/src/server.rs#L652) | Partial | The current tool assigns elevation labels to nearby vertices, interpolates Z and writes DXF. Legacy also supports on-segment vertex insertion, connected-line handling and GeoPackage or CSV output. Reviewed in source. |
| `cad_2dm2dxf` | [`cadmesh_to_dxf`](../packages/mcp-mesh/src/server.rs#L843) | Partial | Verified 3DFACE export and coordinate read-back. Legacy also exports nodestrings and supports alternate face representations. |
| `cad_dxf22dm` | [`dxf_to_mesh`](../packages/mcp-dxf/src/server.rs#L564) | Partial | Verified direct 2DM output from 3DFACE. Legacy also imports MESH and POLYFACE and handles nodestring layers. |
| `cad_dxf2gpkg` | [`dxf_to_gpkg`](../packages/mcp-dxf/src/server.rs#L285) | Qualified for linear geometry | Points, lines, elevated polylines, closed boundaries and 3DFACEs become XYZ feature tables. The suite checks layer filtering, CRS assignment, and the count of skipped unsupported entities. |
| `cad_gpkg2dxf` | [`gis_gpkg_to_dxf`](../packages/mcp-gis/src/server.rs#L185) | Qualified for linear geometry | Points, lines and polygon boundaries reopen as DXF. Multipart geometries become individual parts. The suite checks polygon ring grouping, layer attribute and table-name fallback, and zero elevation for XY input. |
| `cad_info` | [`dxf_summary`](../packages/mcp-dxf/src/server.rs#L309), [`cadmesh_summary`](../packages/mcp-mesh/src/server.rs#L329), [`gis_summary`](../packages/mcp-gis/src/server.rs#L204) | Qualified | Counts and orientation verified for DXF and 2DM, the two legacy input formats. GIS summary extends coverage to vector datasets. Legacy emits different fields and format-specific follow-up commands. |
| `cad_beispiel` | — | Gap | The tests generate fixtures internally. There is no user-facing example data generator. |
| `cad_korpus_aus_achse` | — | Gap | No alignment-driven corridor construction. |
| `cad_deich_erzeugen` | — | Gap | No crest-line-driven dike construction. |
| `cad_daylight` | [`cadmesh_daylight_line`](../packages/mcp-mesh/src/server.rs#L322) | Qualified for 2.5D terrain and straight slope patches | Analytic cut and fill on both sides, graded and bent start lines, a narrow ridge before a later crossing, an isolated tangent contact, terrain gaps and steps, search limits, paginated XYZ and distances, and DXF and GeoJSON exports. |
| `cad_profiles_surface` | [`cadmesh_profiles_surface`](../packages/mcp-mesh/README.md#reconstruct-a-surface-from-cross-sections) | Qualified for explicit profiles | Synthetic V-channel and asymmetric profiles verify finite coverage, source elevations, conforming seams and 3D polylines. The MCP tool takes inline inputs with a required station range and writes both geometry types as 2DM. |
| `cad_clip_surface` | [`cadmesh_clip_surface`](../packages/mcp-mesh/src/server.rs#L578) | Qualified for polygon clipping | A concave polygon with a hole cuts a sloping TIN. The suite independently checks area, the integral of elevation over the footprint, facet elevations, and material IDs. |
| `cad_mittellinie` | [`dxf_centerline`](../packages/mcp-dxf/src/server.rs#L606) | Partial | The current tool pairs two polylines from one DXF and writes a centerline DXF. Legacy accepts independent DXF, GeoPackage or inline inputs and offers GeoPackage and CSV output. Reviewed in source. |
| `cad_katalog` | MCP `tools/list` | Gap | Discovery publishes tool schemas. Legacy also searches CAD intents and recommends operations and fallbacks. |

Surface sampling along an axis is qualified for polyline profiles with
[`cadmesh_sample_profile`](../packages/mcp-mesh/src/server.rs#L546). A bent axis exercises
increasing and decreasing stationing, signed left and right offsets, endpoint inclusion, gaps
and pagination.

## Verification

`test_constrained_tin_stdio.py` checks hard edge incidence and original XYZ after reopening
2DM from irregular polylines within a concave boundary. It also exercises source junctions,
overlap and crossing Z conflicts, explicit permission to insert a crossing node, and
refusals for spikes, collinear inputs, and constraints outside the footprint.

Run the suite with `uv run pytest tests/qualification`. It requires Cargo to build the four
Rust binaries. The [repository checks](../AGENTS.md#commands) also run the suite as part of
`uv run pytest`.

The binary layout and entity conventions follow the public format specifications
[OGC GeoPackage 1.3](https://www.geopackage.org/spec130/) and
[Autodesk DXF POLYLINE reference](https://help.autodesk.com/cloudhelp/2016/ENU/AutoCAD-DXF/files/GUID-ABF6B778-BE20-4B49-9B58-A94E64CEFFF3.htm).
