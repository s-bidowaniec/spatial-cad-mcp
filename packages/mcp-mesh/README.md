# Mesh MCP server

The stdio server reads SMS 2DM, Wavefront OBJ and ASCII or binary STL meshes. Set
`MCP_CAD_WORKSPACE_ROOT` to an existing directory and call `cadmesh_summary` first.
All tool paths are relative to that workspace.

## Inspect and cut terrain

`cadmesh_summary` retains whole-mesh counts, bounds, 3D face area, and topology. Its
`terrain` object reports the projected XY area, number of usable triangles, and vertex
count and XYZ bounds over those triangles. Quads contribute two triangles when both are
usable. Isolated vertices and facets with degenerate XY projection do not contribute.

`cadmesh_summary`, `cadmesh_cut_plane`, and `cadmesh_volumes_intersect` also accept:

- XYZ CSV with columns `x`, `y`, and `z` in any order, with comma, semicolon, or tab
  delimiters. Semicolon and tab files can use decimal commas. The tool builds a TIN
  over the convex hull.
- ASCII or binary DXF with `3DFACE`, triangular or quadrilateral `MESH` and `POLYFACE`
  facets. If the selected geometry has no faces, points and 3D breaklines define a
  constrained TIN over the convex hull. Conflicting elevations at a common XY are
  refused. Use `source_layer` for cuts or `surface_a_layer` and `surface_b_layer` for
  comparisons to select exact DXF layer names case-insensitively.
- Standalone north-up GeoTIFF (`.tif`, `.tiff`) or Esri ASCII grid (`.asc`). The
  first band's cell centers define the terrain. Triangles touching a NoData cell or
  invalid mask cell are omitted. Each input is limited to 128 MiB and 4,000,000 cells.
  Raster support uses the same GDAL dependency as the GIS server.

For `cadmesh_cut_plane`, supply `z_level`, `origin` with `normal`, or three plane
`points`. Omit `output_name` to preview counts and length without writing a file.
Set `require_nonempty: true` to return `invalid_input` for a miss or isolated point
contact. With the default `false`, a missed cut reports zero lines and publishes an
empty DXF if an output name was supplied.

## Compare surfaces

`cadmesh_volumes_intersect` takes two surfaces with nonoverlapping facet interiors
within each input. A is the baseline and B is the comparison. The report includes
`surface_a_area` and `surface_b_area` in projected square units, `exclusive_a_area`
and `exclusive_b_area` outside the common footprint, and cut, fill and net quantities.
Edge-only contact has zero common area. Set `require_overlap: true` to return
`invalid_input` without publishing files when there is no positive-area overlap.

Set `output_csv_name` for a single row with the same fields as the report and
`output_dxf_name` for the zero-line geometry. The DXF includes the shared rim of
overlap pieces classified as equal under `height_tolerance`, at surface A's
elevation, where they border unequal pieces. This tracing tolerance leaves the
volume integration unchanged. All output names must be distinct and new.

## Clip a TIN to a polygon

`cadmesh_clip_surface` accepts a triangulated 2.5D surface in `mesh_path`, a `polygon`
exterior ring, and optional `holes` as interior rings. Each ring contains `[x, y]` pairs
in the mesh coordinate system. Either winding is accepted and the closing point is
optional. Zero-area contact is discarded. A polygon with no positive-area intersection
returns `invalid_input`.

The tool cuts individual source facets and keeps new vertices on their original
elevation planes. Generated boundary positions have the precision of the shared
integer overlay grid, which is scaled to the polygon and intersecting facet bounds.
Rings and facets that become invalid at that resolution are refused. Supply a valid TIN
with continuous shared edges and nonoverlapping facet interiors in XY.

Set `output_name` to a new plain `.2dm` or `.obj` filename. The tool stages and publishes
the mesh under `outputs/` and returns `output_path` and before/after vertex and face
counts. `kept_faces`, `cut_faces`, and `discarded_faces` classify source facets by
how much of their XY area survives. Existing output names are refused.

## Sample elevations along a polyline

`cadmesh_sample_profile` takes `mesh_path` and an `axis` of ordered `[x, y]` vertices.
Set `station_start` to the station at the first vertex and `station_direction` to
`increasing` or `decreasing` along the listed axis. `station_spacing` is a positive XY
distance measured from the first vertex. Both endpoints are included.

The centerline is always sampled. Optional `left_offsets` and `right_offsets` are lists
of positive distances in XY units. Sides are defined while facing increasing station.
At an interior vertex the outgoing segment in axis order supplies the tangent, and the
last segment supplies it at the endpoint. Rows follow axis order and are sorted by signed
lateral offset at each station (negative left, positive right).

Each row contains `station`, `offset`, `x`, `y`, and `z`. A gap has `z: null`.
Use `limit` (default 50, maximum 200) and `offset` (a zero-based row index) to page
the table. The response includes the axis `length`, total `sample_count`, and
pagination metadata.

## Slope daylight lines

`cadmesh_daylight_line` traces first contact with a 2.5D terrain mesh (`.2dm`, `.obj`,
`.stl`). Inspect the mesh with `cadmesh_summary` first. Supply a directed XYZ polyline and
horizontal-to-vertical cut and fill ratios, using the same linear units for XYZ.

```json
{
  "mesh_path": "terrain.obj",
  "start_polyline": [[0, 0, 3], [10, 0, 4]],
  "cut_ratio": 2,
  "fill_ratio": 3,
  "direction": "both",
  "max_distance": 25,
  "output_name": "catch.dxf"
}
```

Each straight segment defines its own graded slope planes. At each station the search
goes perpendicular to the segment in plan. If the terrain starts above the polyline,
the cut plane rises toward it. If the terrain starts below, the fill plane descends.
Coincidence at the start gives a distance of zero. Triangle and slope-plane
intersections delimit the station intervals, preserving narrow terrain features
within floating-point precision. At a bend the adjacent segments retain their own
normals and their contact lines end independently.

`direction` defaults to `both` and also accepts `left` and `right`.
`max_distance` limits horizontal reach on each side and defaults to 100 mesh units.

The result includes counts of contact and no-contact pieces across all pages.
`pieces` is ordered by zero-based `segment_index`, left before right, then by
`station`. Station is measured in plan from the start of the corresponding segment.

- A `span` is a two-vertex contact polyline. Each vertex includes XYZ `point` and
  horizontal `distance` from the start polyline. If an endpoint is a one-sided limit,
  its `start_inclusive` or `end_inclusive` flag is false. Contiguous spans on the same
  segment and side can be joined at a shared, included endpoint.
- A `point` gives the first contact at an individual station that the adjacent spans
  do not represent. This can occur where a ridge just touches the slope plane.
- `no_contact` describes an interval with a `terrain_gap`, `terrain_step`, or
  `search_limit`. A gap or height discontinuity stops the search before it reaches any
  later crossings. A surface with misses, even across the entire search, can still
  produce a successful result. Terrain should have a single elevation at each XY
  location, with separate facets on either side of any height step.

Follow `meta.pagination.next_offset` with `offset` to fetch more pieces. `limit`
defaults to 50 and is capped at 200. Omit `output_name` for read-only calls and when
requesting additional pages after an export.

An `output_name` ending in `.dxf` or `.geojson` publishes a new file under
`outputs/`. Exports include all pages, join contiguous spans, and preserve XYZ in the
input coordinate system without reprojection. GeoJSON features also include station
and distance arrays and endpoint inclusion flags. DXF represents isolated contacts
as points, uses separate left and right layers, and leaves drawing units unspecified.
