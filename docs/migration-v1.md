# Migration notes: tool namespace and error signaling

## `mesh_*` renamed to `cadmesh_*`

The mesh server's tools were prefixed `mesh_`, which collides with other MCP servers
(OctoMesh and others use the same prefix). They are now `cadmesh_*`:

| Old name (deprecated alias) | New name |
| --- | --- |
| `mesh_summary` | `cadmesh_summary` |
| `mesh_query_parts` | `cadmesh_query_parts` |
| `mesh_query_quality` | `cadmesh_query_quality` |
| `mesh_sample_elevation` | `cadmesh_sample_elevation` |
| `mesh_section_line` | `cadmesh_section_line` |
| `mesh_slice_bbox` | `cadmesh_slice_bbox` |
| `mesh_diff` | `cadmesh_diff` |
| `mesh_improve_flips` | `cadmesh_improve_flips` |
| `mesh_cut_plane` | `cadmesh_cut_plane` |
| `mesh_volumes_intersect` | `cadmesh_volumes_intersect` |
| `mesh_to_dxf` | `cadmesh_to_dxf` |

Deprecation window: the old names stay registered for one release, with identical behavior and
a description starting with `DEPRECATED alias of`. They are removed in the next release (and no
earlier than 90 days after this change). Responses of the aliases report the new tool name in
`meta.tool`.

## Errors and result shape

- A failed tool call (`"ok": false`) now sets MCP `isError: true`. Previously the failure was an
  ordinary successful result, so agents saw success.
- Every result carries the envelope as `structuredContent`; the text content is unchanged.
  Python (`mcp-ifc`) requires `mcp>=1.10`.
- `cadctl sandbox-check` exits with code 4 when the path is refused (`"ok": false`); it exited 0
  before. Exit code 0 means the path is allowed.

## Not changed (follow-up)

- Error codes remain snake_case (`file_not_found`, ...); mapping to `E_*` codes of
  platform-contract/1 is a separate, compatibility-managed change.
- `outputSchema` per tool is not yet declared.
