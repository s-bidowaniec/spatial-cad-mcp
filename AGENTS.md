# AGENTS.md

Entry point for coding agents and humans. Keep this file under 120 lines; detail lives in [docs/agent-guide.md](docs/agent-guide.md).
Standard: **repo-standard/1.0.0rc18**, runtime contract **platform-contract/1** ([docs/PLATFORM_CONTRACT.md](docs/PLATFORM_CONTRACT.md)). Profile and capabilities: [.repo-standard.toml](.repo-standard.toml). Active exceptions: [.standard/exceptions.toml](.standard/exceptions.toml) with [ADR 0001](docs/adr/0001-standard-adoption-exceptions.md).

## Purpose

`spatial-cad-mcp` provides MCP servers for CAD, BIM and GIS data, built for AI-to-AI use: sandboxed, envelope-shaped tools over IFC, DXF, GIS and HDM files. Status: pre-alpha MVP across five tool groups. It must never touch files outside the configured workspace root, never ship real project data, and never depend on private sources (this repository is public).

## Read first

1. [docs/agent-guide.md](docs/agent-guide.md): setup, answer envelope, rules in detail, tool index, commit conventions.
2. [docs/security.md](docs/security.md): binding sandbox rules.
3. [docs/tool-design.md](docs/tool-design.md) and [docs/architecture.md](docs/architecture.md): tool shape and roadmap.
4. [docs/coding-style.md](docs/coding-style.md), [docs/PLATFORM_CONTRACT.md](docs/PLATFORM_CONTRACT.md), [docs/NAMESPACES.md](docs/NAMESPACES.md).
5. Required checks: [docs/branch-protection.md](docs/branch-protection.md). Decisions: [docs/adr/README.md](docs/adr/README.md). Migration notes: [docs/migration-v1.md](docs/migration-v1.md).
6. [docs/qualification.md](docs/qualification.md): stdio qualification and legacy `cad_*` parity.

## Commands

| Task | Command |
| --- | --- |
| CI-equivalent local checks | `just check` |
| Python setup | `uv sync --all-packages` |
| Python checks | `uv run pytest` and `uv run ruff check . && uv run ruff format --check .` |
| Rust checks | `cargo check --workspace`, `cargo test --workspace`, `cargo clippy --workspace --all-targets` |
| Inspect an IFC file | `cargo run -p cadctl -- inspect path/to/model.ifc --top 10` |
| Standard conformance | `uvx --from git+https://github.com/s-bidowaniec/agent-repo-template@v1.0.0rc18 repo-standard check` |

The local `just check` runs the existing CI gates pending adoption of the shared recipes (see the exceptions). Every MCP server is stdio-only and refuses to start without `MCP_CAD_WORKSPACE_ROOT`.

## Rules

1. Orient first: call the group's summary tool before any other call; report counts before details.
2. Never pull raw geometry or full entity trees into context; use the paginated query tools.
3. Read-only tools are separate from mutators. Mutators write a **new** file under `<workspace>/outputs` and never modify inputs.
4. All file arguments are relative to `MCP_CAD_WORKSPACE_ROOT`; never work around or loosen the sandbox.
5. Verify before claiming success: tests, ruff, cargo check/clippy/test and CI stay green; never loosen a failing test.
6. Keep the envelope vocabulary identical across Python and Rust. Failed calls set `isError` and carry `structuredContent`.
7. Contract changes (tool names, schemas, error codes, env vars) need tests, a CHANGELOG entry and an ADR if breaking. Tool prefixes and env prefixes follow [docs/NAMESPACES.md](docs/NAMESPACES.md).
8. Claim an issue before work, use `<type>/<issue>-<slug>` branches, never push to `main`, never disable a check to pass CI.
9. English only in code, docs, commits and issues.

## Data

Code, tests and synthetic fixtures only. Never copy real project data, client names, survey files, renders, local absolute paths or personal e-mail addresses into the repo; tests build inputs in `tmp_path`. Real CAD/BIM/GIS data lives outside the repo under the workspace root the operator configures (`MCP_CAD_WORKSPACE_ROOT`). Mutator outputs go to `<workspace>/outputs`.

## Layout

| Path | What |
| --- | --- |
| `packages/mcp-ifc`, `shared/` | Python servers and shared core (uv workspace) |
| `packages/cad-photogrammetry` | Python CLI for CPU photogrammetry |
| `packages/mcp-dxf`, `mcp-gis`, `mcp-hdm`, `mcp-mesh` | Rust MCP servers (`cadmesh_` for mesh) |
| `crates/cad-envelope`, `cad-sandbox`, `cadctl` | Shared envelope, sandbox and CLI |
| `docs/` | Guide, security, design, standard documents, ADRs |
| `schemas/`, `tests/` | Standard schemas; Python tests and `tests/contract/` |
| `.standard/`, `.repo-standard.toml`, `.copier-answers.yml` | Standard configuration and exceptions |

## Before you open a PR

- Run the Python and Rust checks above plus the conformance command; paste the summary in the PR.
- Fill in the PR template (contract impact, verification, review record); update `CHANGELOG.md` under "Unreleased".
- Sign commits with your agent's `Co-Authored-By` trailer (see the guide).

## Handoff

When you stop, push your branch, write the state (done, remaining, commands run and results, open questions, next step) in the issue, and release your claim ([docs/claims.md](docs/claims.md)).
