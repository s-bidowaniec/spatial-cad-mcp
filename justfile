# Run the repository's existing CI gates while the shared recipes are being adopted (#18).
set shell := ["bash", "-euo", "pipefail", "-c"]
export RUSTUP_TOOLCHAIN := env_var_or_default("RUSTUP_TOOLCHAIN", "1.88.0")

default:
    @just --list

check: sync fmt-check lint test conformance secrets

sync:
    uv sync --locked --all-packages

fmt-check:
    uv run --locked ruff format --check .

lint:
    uv run --locked ruff check .
    cargo check --workspace --locked
    cargo clippy --workspace --all-targets --locked

test:
    uv run --locked pytest
    cargo test --workspace --locked

conformance:
    uvx --from git+https://github.com/s-bidowaniec/agent-repo-template@6ca29b16ca247e3902cc5d1d7e5496a13e1df62b repo-standard check

secrets:
    gitleaks git . --redact --no-banner --exit-code 1
