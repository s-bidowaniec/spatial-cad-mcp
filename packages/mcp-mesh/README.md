# Mesh MCP server

The stdio server reads SMS 2DM, Wavefront OBJ and ASCII or binary STL meshes. Set
`MCP_CAD_WORKSPACE_ROOT` to an existing directory and call `cadmesh_summary` first.
All tool paths are relative to that workspace.

## Build a constrained TIN from XYZ polylines

Pass ordered hard polylines as `polylines` to `cadmesh_check_polylines` for
read-only QA. Pass the same arguments and a new `output_name` to
`cadmesh_constrained_tin` to publish a 2DM mesh under `outputs/`.

```json
{
  "polylines": [
    [[0, 0, 1], [6, 0, 1], [6, 4, 3], [0, 4, 3], [0, 0, 1]],
    [[0, 0, 1], [3, 1, 2], [6, 4, 3]]
  ],
  "boundary_index": 0,
  "output_name": "terrain.2dm"
}
```

`boundary_index` selects a simple, explicitly closed outer polyline by its
zero-based index. Omit it for a convex-hull footprint. With an outer ring, the
builder keeps only inside triangles and refuses any constraint outside the ring.
Each input segment becomes a triangle edge or a continuous chain of triangle
edges. The builder requires at least three non-collinear XY nodes.

Coincident XY positions share a node. Existing endpoints can split other hard
segments at junctions and collinear overlaps. XY matching uses the supplied
coordinates at floating-point precision. Enable `allow_steiner` to insert a node
where segments cross without an existing vertex. The new Z comes from linear
interpolation along a crossing segment. At a shared XY the spread across all
contributing Z values must be within `z_tolerance` (default 0.000001 in input Z
units). A source vertex supplies the output Z where one exists. If several
source vertices share XY and agree within tolerance, the first supplies the Z.

Spike QA compares each interior vertex against the Z interpolated between
its neighbors using distance along the polyline. It also checks the seam of
a closed line. The tool flags residuals above `spike_z_tolerance` (default
0.05 in input Z units) over a two-segment span shorter than `spike_max_span`
(default 2 in input XY units).

Both tools return polyline, source segment, unique source vertex, constraint
edge, and Steiner vertex counts on success. A refusal reports the first
detected location in the MCP error message, including the zero-based source
polyline and vertex or segment indices when applicable. QA codes are
`E_Z_CONFLICT`, `E_STEINER_REQUIRED`, and `E_POLYLINE_SPIKE`. The builder
also returns the output path and mesh counts. Input and output graphs are limited
to 100,000 vertices and the intersection scan to 1,000,000 candidate segment pairs.
The R-tree and constrained Delaunay triangulation use rstar and Spade, already
present in the lockfile. Both crates are licensed MIT OR Apache-2.0.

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

## Build a solid from contours

`cadmesh_solid_from_contours` takes `lower` and `upper` rings in a common XYZ coordinate
system and publishes a new `output_name` ending in `.obj` under `outputs/`.

```json
{
  "lower": [[0, 0, 0], [4, 0, 1], [4, 3, 1], [0, 3, 0]],
  "upper": [[0, 0, 2], [4, 0, 3], [4, 3, 3], [0, 3, 2]],
  "output_name": "solid.obj"
}
```

Supply 3 to 512 vertices per ring, with an optional repeated closing point. Each ring
must be simple in XY with no holes or repeated plan vertices. Start both rings at the
intended seam and list them in the same winding. Equal vertex counts pair by index.
Unequal counts use the normalized XY perimeter zipper, advancing the lower ring first
at a tie. The shell preserves every source XYZ vertex. It has triangulated lower and
upper caps and a triangulated mantle, all facing outward.

The reported `min_thickness` is the minimum vertical difference over paired ring
stations and the common XY footprint of the two piecewise planar caps, in input
length units. A non-positive difference returns `invalid_input` with the offending
XY location. Degenerate, self-intersecting or open shells are refused. The report
includes vertex and triangle counts, cap counts in lower/upper order, mantle count,
edge incidence counts, watertightness and enclosed `volume` in cubic input units.
The example has volume 24. Inspect the published OBJ with `cadmesh_summary`.

## Export and reopen solids

Call `cadmesh_solid_export` with triangular OBJ sources in metres and one new
filename per requested format. Supply a `name` for each output of
`cadmesh_solid_from_contours` to combine its cap and mantle groups into one
shell. Omit `name` when each OBJ object/group already contains one closed shell.
Names must be unique and contain 1–31 ASCII letters, digits, underscores or
hyphens. DXF layer names are compared without regard to case.

```json
{
  "sources": [{"obj_path": "outputs/solid.obj", "name": "block_a"}],
  "output_names": ["exchange.dxf", "exchange.gpkg", "exchange.obj", "exchange.glb"],
  "epsg": 3857
}
```

- DXF writes ASCII `3DFACE` entities on one layer per solid. OBJ writes one
  named group per solid and no material library. Both preserve XYZ and triangle
  winding.
- GeoPackage writes one `PolyhedralSurfaceZ` feature per solid in the
  `solids` layer with a `name` attribute. Provide an explicit EPSG code for
  this format. The CRS labels the supplied coordinates without reprojection.
  The mesh server uses the same GDAL dependency as the GIS server.
- glTF 2.0 binary writes one named node per solid in a common local scene.
  It stores the shared minimum XYZ corner in `extras.source_origin_xyz`. For
  source coordinates `(x, y, z)` relative to that origin, the stored f32 positions
  are `(x, z, -y)` in metres. This rotation preserves winding. To recover the
  original frame, map local glTF coordinates `(X, Y, Z)` to `(X, -Z, Y)` and
  add the stored origin. Viewers can display the local scene directly.
  [glTF 2.0 coordinate system and units](https://registry.khronos.org/glTF/specs/2.0/glTF-2.0.html#coordinate-system-and-units).

Call the read-only `cadmesh_solid_export_qa` with the same `sources` and an
`export_path` from the export report. It reopens each file independently and
reports per-solid vertex, face and edge counts, watertightness, orientation,
signed volume, XYZ bounds, relative volume error and maximum error along each
XYZ axis. Vertices must match one-to-one, and oriented triangle connectivity
must agree after remapping. The defaults are `relative_volume_tolerance: 1e-6`
and `coordinate_tolerance: 1e-5` metres per axis. The readback accepts the
exchange layouts written by the exporter, plus triangular `MultiPolygonZ`
features in the same GeoPackage layer layout.

Use `section_plane` with two XY points for an infinite vertical cut, or
`section_polyline` with 2–33 XY points for a finite cut along its segments.
Both cut the reopened shell. The report returns 3D polylines with a `closed`
flag. Finite cuts identify the zero-based `segment_index` for each path.
Coplanar triangles are counted separately from the line intersections.
The limits are 200 solids, 250,000 total triangles, 64 MiB per file and
20,000 section points per response.

Input shell and parameter failures use `invalid_input`. Unreadable exchange
geometry uses `cannot_open_solid_export`. Failed readback geometry comparisons
use `solid_qa_failed` and identify the failed check in the message.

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

## Reconstruct a surface from cross-sections

`cadmesh_profiles_surface` creates a triangulated 2.5D surface from station/offset/Z
samples. Stations use planar distance along the axis from `station_start`, with the
requested `station_direction`. Negative offsets are left and positive offsets are
right when facing increasing station. Stations within floating-point roundoff of an
interior axis vertex use its exact XY position and the bisector of its adjacent
directions. Axis endpoints use the adjacent segment.

```json
{
  "axis": [[0, 0], [20, 0]],
  "station_start": 100,
  "station_direction": "increasing",
  "station_range": [104, 116],
  "profiles": [
    {"station": 104, "samples": [[-2, 6], [0, 4], [2, 6]]},
    {"station": 116, "samples": [[-2, 8], [0, 6], [2, 8]]}
  ],
  "output_name": "channel.2dm"
}
```

Supply a profile at both bounds of the inclusive `station_range`, which must lie
within the axis station limits. Profiles may arrive in any order. Each station is
unique and within the range. Each row has at least two finite [offset, absolute Z]
pairs in strictly increasing offset order.

Adjacent profiles are paired by normalized offsets, measured from each profile's
left endpoint as a fraction of its width. Offsets that match within floating-point
roundoff keep their original offset and elevation on each profile. The tool
interpolates unmatched offsets, triangulates the resulting strip, and shares the nodes on
each intermediate cross-section. It retains all source samples and limits the
surface to the supplied cross-sections and the straight edges connecting their
ends. Folded, degenerate, and self-intersecting lofts return `invalid_input`.
Place extra explicit sections where straight connections would miss a bend or a
change in grade.

The new `.2dm` under `outputs/` contains the TIN and one 3D polyline per supplied
station in increasing station order. The polylines are encoded as SMS node strings
(`NS`) referencing TIN nodes in increasing offset order. They include any
interpolated seam nodes. The response includes `output_path`, `station_range`,
`profile_count`, `vertex_count`, and `triangle_count`. Inspect the TIN with
`cadmesh_summary`. [Aquaveo 2DM format](https://smsdocs.aquaveo.com/SMS_User_Manual_12.1.pdf#page=1195)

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
