# Issues, labels and pull requests

Labels are defined in [../.github/labels.yml](../.github/labels.yml) and applied with `python scripts/setup_labels.py --apply`.

| Group | Labels | Rule |
| --- | --- | --- |
| Type | `type:feature`, `type:bug`, `type:research`, `type:architecture`, `type:chore`, `type:docs` | Exactly one. |
| Priority | `priority:p0`, `priority:p1`, `priority:p2` | Exactly one. p0 = foundation, high risk or release gate. |
| Status | `status:needs-work`, `status:ready`, `status:in-progress`, `status:blocked`, `status:review` | Exactly one on an open item; changing status replaces the previous label. |
| Area | `area:*` | One or more. |
| Flags | `agent:claimable`, `breaking` | Optional. `breaking` requires an ADR and a major version. |

## Triage

New issues get type, priority and area. `status:ready` is set only after the [Definition of Ready](definition-of-ready.md) holds.

## Merging

- Merge through a PR after green CI (Linux and Windows) and at least one review independent of the author.
- Shared contract changes also need the contract owner's approval.
- Squash-merge; the PR title becomes the commit subject.
- On close, remove the active status label and link the evidence (PR, report or ADR).

## Branch protection (recommended settings)

Require PRs for `main`, require status checks `python`, `rust`, `gitleaks`, require linear history, disallow force pushes.
