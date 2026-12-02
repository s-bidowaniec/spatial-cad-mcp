<!-- Generated from standard/namespaces.toml by `repo-standard namespaces`. Do not edit. -->
# Namespace registry

This is the generic mechanism. The inventory of real repositories is private and is supplied to the checker with `--registry FILE` or `REPO_STANDARD_REGISTRY`. Without it, the checker validates source code against the prefixes declared in `.repo-standard.toml`.

Every MCP server owns one tool-name prefix and every tool reads only environment variables with its own prefix. Two repositories never share a prefix. Deprecated aliases stay for at least one release and 90 days.

| Repository | MCP prefix | Deprecated aliases | Extra prefixes | Env prefix | Status | Note |
| --- | --- | --- | --- | --- | --- | --- |
| example-service | `exsvc_` | `legacy_` | `exfmt_` | `EXAMPLE_SERVICE_` | active | Illustrative only. |

Status: `active` = verified in code, `planned` = target namespace not yet in code, `reserved` = reserved for a new repository, `legacy` = frozen, covered by exceptions.

Generic variables that need no prefix: `HOME`, `PATH`, `USER`, `TMPDIR`, `TEMP`, `TMP`, `LANG`, `LC_ALL`, `TERM`, `CI`, `NO_COLOR`, `FORCE_COLOR`, `PWD`, `SHELL`, `XDG_CONFIG_HOME`, `XDG_STATE_HOME`, `XDG_DATA_HOME`, `XDG_CACHE_HOME`, `LOCALAPPDATA`, `APPDATA`, `USERPROFILE`, `SYSTEMROOT`, `WINDIR`, `VIRTUAL_ENV`, `PYTHONPATH`, `RUST_LOG`, `RUST_BACKTRACE`, `CARGO_TARGET_DIR`, `GITHUB_ACTIONS`, `GITHUB_STEP_SUMMARY`, `RUNNER_OS`, `RUNNER_TEMP`.

Change the registry through a PR to agent-repo-template (a standard release).
