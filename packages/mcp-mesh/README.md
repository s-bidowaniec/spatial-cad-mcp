# Mesh MCP server

The stdio server reads SMS 2DM, Wavefront OBJ and ASCII or binary STL meshes. Set
`MCP_CAD_WORKSPACE_ROOT` to an existing directory and call `cadmesh_summary` first.
All tool paths are relative to that workspace.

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
