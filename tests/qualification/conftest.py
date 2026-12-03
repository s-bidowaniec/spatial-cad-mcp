"""Shared binary discovery for the stdio qualification suite."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
RUST_SERVERS = ("mcp-dxf", "mcp-gis", "mcp-hdm", "mcp-mesh")


@pytest.fixture(scope="session")
def commands() -> dict[str, list[str]]:
    build = subprocess.run(
        [
            "cargo",
            "build",
            "--locked",
            "--message-format=json",
            *(arg for name in RUST_SERVERS for arg in ("--bin", name)),
        ],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        text=True,
        check=True,
        timeout=600,
    )
    rust_commands = {
        item["target"]["name"]: [item["executable"]]
        for item in map(json.loads, build.stdout.splitlines())
        if item["reason"] == "compiler-artifact" and item["executable"]
    }
    assert rust_commands.keys() == set(RUST_SERVERS)
    return {"mcp-ifc": [sys.executable, "-m", "mcp_ifc.server"], **rust_commands}
