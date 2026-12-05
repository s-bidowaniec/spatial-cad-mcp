# Run the repository's adopted Python, Rust and conformance checks.
check:
    uv sync --locked --all-packages
    uv run --locked ruff check .
    uv run --locked ruff format --check .
    cargo check --workspace --locked
    cargo clippy --workspace --all-targets --locked
    cargo test --workspace --locked
    uv run --locked pytest
    uvx --from git+https://github.com/s-bidowaniec/agent-repo-template@v1.0.0rc18 repo-standard check
