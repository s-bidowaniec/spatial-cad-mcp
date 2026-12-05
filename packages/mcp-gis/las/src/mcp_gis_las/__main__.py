"""Dispatch sandboxed LAS operations for the GIS server and CLI."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from mcp_cad_core.responses import ToolError, error, ok, safe_tool
from mcp_cad_core.sandbox import SandboxError, WorkspaceSandbox, workspace_sandbox

from .operations import inspect_cloud, repair_cloud, summarize_cloud
from .reader import DEFAULT_CHUNK_SIZE, open_cloud

MAX_RESPONSE_BYTES = 2 * 1024**2


def _repair(sandbox: WorkspaceSandbox, path: Path, output_name: str, chunk_size: int) -> dict:
    if Path(output_name).suffix.lower() != ".las":
        raise ToolError("invalid_input", "Use a new .las output file name.")
    # Resolve the directory before resolve_output may create it.
    sandbox.resolve("outputs")
    target = sandbox.resolve_output(output_name)
    with TemporaryDirectory(prefix=".las-repair-", dir=target.parent) as temp:
        staged = Path(temp) / "verified.las"
        with path.open("rb") as source, staged.open("x+b") as output:
            report = repair_cloud(source, output, chunk_size)
        try:
            os.link(staged, target)
        except FileExistsError as exc:
            raise ToolError("output_exists", "Choose a new, unique output name.") from exc
    return {**report, "output_path": f"outputs/{output_name}"}


@safe_tool
def run(sandbox: WorkspaceSandbox, args: argparse.Namespace) -> dict:
    """Execute one worker command and return the shared GIS envelope."""
    path = sandbox.resolve(args.las_path, must_exist=True, expect=("file",))
    if args.chunk_size < 1:
        raise ToolError("invalid_input", "chunk_size must be at least 1.")
    try:
        if args.operation == "repair_header":
            report = _repair(sandbox, path, args.output_name, args.chunk_size)
        else:
            with path.open("rb") as source, open_cloud(source) as cloud:
                report = (
                    inspect_cloud(cloud)
                    if args.operation == "inspect"
                    else summarize_cloud(cloud, args.chunk_size)
                )
    except OSError as exc:
        raise ToolError(
            "las_io_error", "Check LAS input and output permissions and free space."
        ) from exc
    return ok(report)


def main() -> int:
    """Return one JSON envelope on stdout."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("inspect", "summary", "repair_header"))
    parser.add_argument("--las-path", required=True)
    parser.add_argument("--output-name")
    parser.add_argument("--chunk-size", type=int, default=DEFAULT_CHUNK_SIZE)
    args = parser.parse_args()
    tool = f"gis_las_{args.operation}"
    exit_code = 1
    try:
        sandbox = workspace_sandbox()
    except SandboxError as exc:
        result = error(exc.code, exc.message)
        exit_code = 2
    else:
        if args.operation == "repair_header" and args.output_name is None:
            result = error("invalid_input", "Supply a new output file name.")
        else:
            result = run(sandbox, args)
    result["meta"]["tool"] = tool
    response = json.dumps(result, allow_nan=False, separators=(",", ":"))
    if len(response) > MAX_RESPONSE_BYTES:
        result = error(
            "las_limit_exceeded", "The metadata exceeds the response limit.", {"tool": tool}
        )
        response = json.dumps(result, separators=(",", ":"))
    print(response)  # noqa: T201 - JSON worker protocol
    return 0 if result["ok"] else exit_code


if __name__ == "__main__":
    raise SystemExit(main())
