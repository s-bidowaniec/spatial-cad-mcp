# Branch protection and required checks

This describes the checks that exist in this repository today. It is a repository-owned note; the
shared `github-governance.md` stays as the standard ships it.

| Required status check | Workflow | Notes |
| --- | --- | --- |
| `quality / gate` | `ci.yml` | Fails unless `python`, `rust` and `gitleaks` all succeeded (also when skipped or cancelled). |
| `standard / conformance` | `standard.yml` | Conformance check pinned to the standard release. |
| `review / gate` | `review.yml` | Maintainer approval or attestation of the head SHA (pull requests only). |

CI runs on Linux only (`ubuntu-latest`, x86_64). There is no Windows or aarch64 job, so those
platforms are not claimed as supported by CI. Clippy runs without `-D warnings`; strict gates are tracked in the open exceptions.

Settings: require pull requests for `main`, require the three checks above, require linear history,
dismiss stale approvals on new commits, disallow force pushes. Applying them is an administrator
action; this repository does not change branch settings by itself.
