"""Shared binary discovery for the stdio qualification suite."""

import json
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="session")
def commands() -> dict[str, str]:
    build = subprocess.run(
        [
            "cargo",
            "build",
            "--locked",
            "--message-format=json",
            "--bin",
            "mcp-dxf",
            "--bin",
            "mcp-gis",
            "--bin",
            "mcp-mesh",
        ],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        text=True,
        check=True,
        timeout=600,
    )
    return {
        item["target"]["name"]: item["executable"]
        for item in map(json.loads, build.stdout.splitlines())
        if item["reason"] == "compiler-artifact" and item["executable"]
    }
