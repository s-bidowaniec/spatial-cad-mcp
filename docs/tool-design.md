# Tool design guidelines (AI-to-AI)

These rules govern every tool added to this monorepo. They exist because tool *selection* and
tool *output* are consumed by LLMs whose context is expensive and finite.

## 1. Tool surfaces

- **Small, orthogonal, named for intent**: `ifc_summary`, `ifc_query_elements` - an agent
  should be able to pick tools from the name alone.
- Docstrings are part of the product. Structure them as: one-sentence purpose (what it
  returns, not how), when to prefer this tool, related tools for follow-up, then `Args:` with
  per-parameter guidance (units, defaults, bounds, examples). The MCP SDK derives the JSON
  Schema descriptions from exactly this text.
- Keep parameter names stable forever; treat renames as breaking API changes.

## 2. Context budget

- Never return a raw file tree or geometry. Return **summaries with counts**, and paginated
  slices for anything that can exceed ~25 items.
- Hard page cap (200) with `next_offset` metadata; never silently return more.
- Cap noisy strings: long property values are truncated with an explicit marker and a
  `truncated_values` count in `meta`.
- Include `duration_ms` in `meta` so agents can reason about cost.

PDF layout inspection uses `gis_inspect_template` for the page summary and item slices.
PDF drawing extraction uses `gis_pdf_extract` for page dimensions, complete counts and
paginated vector and text records in page coordinates. The CLI uses the same envelope
and limits. See the [drawing contract](../packages/mcp-gis/README.md#pdf-drawings).
The mutating `gis_convert_template` returns the paths and counts for the new QPT bundle.
See the [layout contract](layout-template.md) for worker setup and limits.
`gis_diff_template` compares a reference PDF with a reloaded standalone QPT or
rendered candidate PDF. It returns bounded pixel and vector statistics and can
publish a detailed JSON report and two preview images as a new output bundle.

Point-cloud work starts with `gis_las_inspect` for header counts, dimensions and CRS.
`gis_las_summary` decodes bounded chunks and reports actual bounds and attribute counts.
`gis_las_repair_header` publishes a new LAS copy after rereading and comparing every packed
record. See the [point-cloud contract](../packages/mcp-gis/README.md#las-and-laz-point-clouds).

## 3. Response envelope

Always the same two shapes (see `mcp_cad_core.responses`):

```json
{ "ok": true,  "data": {}, "meta": {} }
{ "ok": false, "error": { "code": "...", "message": "...", "retryable": false } }
```

- `code` is the branching key - stable, snake_case, e.g. `path_outside_workspace`,
  `element_not_found`, `invalid_input`, `cannot_open_ifc`, `not_implemented`.
- `message` must state what to do next, not just what failed.
- `hints` (optional list) suggests concrete follow-up tool calls.
- In-band beats protocol-level errors: prefer returning an envelope over raising, so the
  agent sees structured failure instead of an opaque transport error. The `safe_tool`
  decorator makes this the default: a tool **cannot** leak an exception as a raw error.

## 4. Read-only vs mutating tools

- Every tool docstring states its kind explicitly (`read-only` / `mutating`).
- Read-only tools must not write anywhere - not even "harmless" caches inside the workspace.
- The GIS location lookups make bounded requests to configured public services. Their
  request cache is in memory. See [security.md](security.md#public-location-lookups).
- Mutating tools (roadmap) never modify input files. They always write a **new** file under
  `<workspace>/outputs/` (name collision = error, `output_exists`), and return a structured
  diff/summary: what changed, counts before/after, output path.
- Tools with an optional export, such as `cadmesh_daylight_line`, return the same
  geometry report in read-only and export calls. The export path is present when requested
  and follows the same new-file rules.
- This discipline means an entire agent session is reproducible: inputs are immutable, outputs
  are additive and inspectable.
- `dxf_to_gpkg` reports feature counts by geometry type and the assigned SRS.
  `gis_gpkg_to_dxf` reports feature and entity counts, empty features, and coordinates supplied
  with Z=0. Both publish a staged file under `outputs/` and return its relative path.
- `cadmesh_clip_surface` publishes a staged TIN and reports before/after vertex and face
  counts plus kept, cut, and discarded source faces. `cadmesh_sample_profile` reads a
  surface and returns a paginated table with explicit null elevations at gaps.
- `cadmesh_check_polylines` validates inline hard lines and reports constraint counts or a
  located refusal. `cadmesh_constrained_tin` uses the same checks, verifies all constraint
  edges in the triangulation, and publishes a staged 2DM.
- `cadmesh_profiles_surface` publishes a single staged 2DM containing a TIN and
  its cross-section node strings. The response reports its explicit station range and counts.
- `cadmesh_solid_from_contours` publishes a staged OBJ and reports cap and mantle
  counts, edge incidence, minimum vertical thickness and enclosed volume. An invalid
  shell returns an error before publication.
- `cadmesh_solid_export` stages all requested interchange files before publishing with
  no-overwrite links. Its read-only companion `cadmesh_solid_export_qa` rebuilds each
  named shell from the exchange file, checks manifoldness and outward winding, compares
  it with the source, and can section the reopened geometry in source coordinates.
  Malformed interchange data returns `cannot_open_solid_export`. A failed comparison or
  invalid reopened topology returns `solid_qa_failed`.

## 5. Determinism

- Same arguments, same envelope (modulo `meta` timings). No wall-clock, randomness or
  iteration-order leaks in `data`.
- Ordering is explicit: stable sort keys (e.g. class name), documented in the docstring.

## 6. Checklists for new tools

Adding a tool to a Python server:

1. Implement a plain function in `tools.py`, decorated with `@safe_tool`, with a docstring
   per rules above; resolve paths via `workspace_sandbox()`, load via the model cache.
2. Expose it in `server.py` with an MCP-facing wrapper (keeps the plain function testable).
3. Add tests: happy path, every rejection code, pagination bounds, `safe_tool` behavior.
4. `ruff check` + `ruff format` must pass.

Adding a tool to a Rust server (`rmcp` 3.x):

1. Define a `XxxParams` struct (`serde::Deserialize` + `schemars::JsonSchema`); document
   fields with doc comments - field docs, not struct docs, end up in the schema.
2. Add the `#[tool(description = "...")]` method to the `#[tool_router(server_handler)]`
   impl block; return compact JSON strings using the same envelope vocabulary. Resolve paths
   through `cad_sandbox::WorkspaceSandbox`.
3. Cover rejection paths with `cargo test` cases in the crate.
