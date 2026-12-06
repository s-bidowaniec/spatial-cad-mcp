# ADR 0001: Hygiene-level adoption of repo-standard with expiring exceptions

- Status: Accepted
- Date: 2026-12-02
- Supersedes: none

## Context

The repository adopts repo-standard 1.0.0rc9 (agent-repo-template, public). The standard's quality gates
(Ruff with 18 rule groups, strict mypy, Clippy with `-D warnings`, rustfmt) would fail on existing code,
and the checker does not yet implement a per-finding baseline for those tools. The repository is public
and must not take a private dependency, so a shared runtime package that is not yet publicly available
is not adopted.

## Decision

Adopt what is safe now: managed documents, governance files, schemas, `.editorconfig`, `.gitattributes`,
Copier answers, the reshaped `AGENTS.md`, a `standard` conformance workflow and a `review` gate, both
pinned by full commit SHA. The existing `ci.yml` is hardened in place (actions pinned by SHA, read-only
permissions, locked builds, a secret scan and a `quality / gate` aggregate). Everything else that would
gate legacy code is listed in `.standard/exceptions.toml` with exact rules, exact paths, a tracking
issue and an expiry of 2027-01-31:

- E-CI (#18): `ci.yml` runs the repository's existing gates. The local `just check` runs
  their equivalents until the shared recipes are adopted.
- E-RUST (#17): `rustfmt.toml`, `clippy.toml`, `deny.toml`, pinned `rust-toolchain.toml`.
- E-PY (#16): Ruff `extend`, strict mypy and exact tool pins.
- E-TOOLS (#18): pre-commit and `scripts/setup_labels.py` (the `tools/check_*.py` wrappers are managed since rc12)
  (its inline `noqa` comments trip RUF100 here because the shared Ruff file is not extended).
- Layout note: `python_layout = "python/src"` is the value the standard schema requires. The real
  Python sources live in `packages/mcp-ifc/src/mcp_ifc` and `shared/mcp_cad_core/src/mcp_cad_core`;
  the standard cannot describe a multi-package layout yet (tracked with E-PY).
- E-NAMES (#19): format-group tool prefixes cannot be declared in the standard configuration yet.
- E-DOCLINK (#18) was removed in rc12: `tools/check_no_data.py` is now present, so the link resolves.

Data, secret and path findings (STD-030) are fixed, never waived. Owner approval of these exceptions is
pending the owner's review of PR #15.

## Alternatives rejected

- Full adoption now: would need a red CI or a blanket warn-only mode, which the standard forbids.
- Skipping adoption until all code is clean: leaves the repository without enforced hygiene.

## Consequences

Exceptions expire; renewal is a separate reviewed change. Removal criteria are in the exception records.
CI is Linux-only; see [../branch-protection.md](../branch-protection.md).

## Compatibility and migration

No runtime behavior changes. Namespaces (`cadmesh_`, deprecated aliases) come from the dependent PR.

## Validation

`repo-standard check` exits 0 with only the listed exceptions applied.
