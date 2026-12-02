# Migration notes: tool namespace and error signaling

## `mesh_*` renamed to `cadmesh_*`

The mesh server's tools were prefixed `mesh_`, which collides with other MCP servers
(other MCP servers use the same prefix). They are now `cadmesh_*`:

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

Deprecation window: the old names stay registered for at least one release **and** 90 days
(whichever is longer), with identical behavior and a description starting with
`DEPRECATED alias of`. They are then removed.

Each response reports in `meta.tool` the name that was requested: a call to `mesh_summary`
answers `"tool": "mesh_summary"`, a call to `cadmesh_summary` answers `"tool": "cadmesh_summary"`.

### How a host tells the two catalogs apart

`tools/list` contains both names during the window. Hosts and agents should:

1. Prefer every tool whose name starts with `cadmesh_`.
2. Treat a tool as deprecated when its name starts with `mesh_` **and** its description starts
   with `DEPRECATED alias of `; the canonical name is quoted in the description.
3. Never register both catalogs for the same user-facing capability; filter the `mesh_*`
   aliases out of agent-visible tool lists once the host configuration uses `cadmesh_*`.
4. Rely on `meta.tool` of a response to see which name was invoked.

## Errors and result shape

- A failed tool call (`"ok": false`) now sets MCP `isError: true`. Previously the failure was an
  ordinary successful result, so agents saw success.
- Every result carries the envelope as `structuredContent`.
- Semantic JSON compatibility: the text content parses to the same document as
  `structuredContent`. Rust servers keep their compact JSON text. The Python `mcp-ifc` server
  previously returned a dictionary that FastMCP serialized itself; its text content is now
  `json.dumps(envelope, ensure_ascii=False)` (compact, UTF-8 characters not escaped). Clients
  must parse the JSON rather than compare text byte for byte.
- Failure boundary: failures inside a tool body (`"ok": false`: sandbox, missing file, invalid
  value) return the envelope with `isError: true`. Errors detected by the MCP SDK or protocol
  layer before the tool body runs (malformed or missing arguments, unknown tool name) do not
  pass through these adapters; they keep the SDK's own error shape (a JSON-RPC error or an SDK
  generated `isError` result without our envelope). Consumers must handle both.
- `mcp-ifc` requires `mcp>=1.20`. Earlier SDKs rebuild a directly returned `CallToolResult`
  and lose `isError`. Verified on isolated environments with
  `tests/probes/mcp_floor_probe.py`: 1.10.0 through 1.19.0 fail, 1.20.0 and later (checked
  1.20.0, 1.22.0, 1.26.0, 1.30.0) pass. The floor is 1.20 because 1.19 fails to import with pydantic>=2.12.

### `cadctl sandbox-check` exit codes

| Code | Meaning |
| --- | --- |
| 0 | Path is allowed (`"ok": true`). |
| 1 | Execution failure (I/O error, internal error; other `cadctl` commands use the same code). |
| 2 | Workspace not configured or invalid (`workspace_not_configured`, `workspace_root_missing`, `workspace_root_not_dir`). |
| 4 | Policy refusal (`path_traversal`, `path_outside_workspace`). |

Before this change the command always exited 0 for `"ok": false`, so no legacy exit code needs
to be preserved. Argument parsing errors keep clap's exit code 2.

## Explicit follow-ups (not in this change)

- Mapping the snake_case error codes (`file_not_found`, ...) to the `E_*` catalog of
  platform-contract/1, with a compatibility window.
- Declaring `outputSchema` for every tool.
