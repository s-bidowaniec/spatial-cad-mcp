# Changelog

All notable changes to this project are documented here.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Added

- `cadmesh_*` tool names for the mesh server; see [docs/migration-v1.md](docs/migration-v1.md).
- `structuredContent` on every MCP tool result (Rust servers and `mcp-ifc`).
- Tests: tool registry snapshot, alias behavior, `isError`, `cadctl sandbox-check` exit codes.

### Changed

- Failed tool calls set `isError: true`.
- `cadctl sandbox-check` exits with code 4 when the path is refused.
- `mcp-ifc` requires `mcp>=1.10`.

### Deprecated

- `mesh_*` tool names (aliases of `cadmesh_*`); removed in the next release.
