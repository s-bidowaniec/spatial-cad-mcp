# SPDX-License-Identifier: GPL-3.0-or-later
"""Machine CLI for CPU photogrammetry."""

import argparse
import json
import logging
import os
import sys
import time
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any

from cad_photogrammetry.config import Job, relative_path
from cad_photogrammetry.errors import CliError
from cad_photogrammetry.group import groups
from cad_photogrammetry.pipeline import run
from mcp_cad_core.sandbox import SandboxError, workspace_sandbox

_EXIT = {
    "E_PARAM": 2,
    "E_SCHEMA": 2,
    "E_CONFIG": 2,
    "E_OUTPUT_EXISTS": 2,
    "E_PATH_TRAVERSAL": 2,
    "E_NO_DATA": 3,
    "E_QA_FAIL": 4,
    "E_EXECUTION": 5,
    "E_RESOURCE_LIMIT": 5,
    "E_DEPENDENCY": 5,
}
_SANDBOX_CODES = {
    "path_traversal": "E_PATH_TRAVERSAL",
    "path_outside_workspace": "E_PATH_TRAVERSAL",
    "file_not_found": "E_NO_DATA",
    "not_a_file": "E_NO_DATA",
}
_LOG = logging.getLogger(__name__)


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise CliError("E_PARAM", message)


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="cad-photogrammetry", description="CPU COLMAP and OpenMVS photogrammetry")
    parser.add_argument("--version", action="version", version="%(prog)s 0.1.0")
    sub = parser.add_subparsers(dest="command", required=True)
    execute = sub.add_parser("run", help="Run or preview one reconstruction phase")
    execute.add_argument("--config", required=True, help="Workspace-relative job JSON")
    execute.add_argument("--phase", choices=("sparse", "align", "dense"), default="sparse")
    execute.add_argument("--probe", action="store_true", help="Show the plan without writing files")
    config = sub.add_parser("config", help="Inspect a reconstruction job")
    config_sub = config.add_subparsers(dest="config_command", required=True)
    show = config_sub.add_parser("show", help="Show effective job values and sources")
    show.add_argument("--config", required=True, help="Workspace-relative job JSON")
    show.add_argument("--phase", choices=("sparse", "align", "dense"), default="sparse")
    group = sub.add_parser("group", help="Group supplied photo metadata into capture sessions")
    group.add_argument("--metadata", required=True, help="Workspace-relative metadata JSON")
    group.add_argument(
        "--time-gap", type=float, default=300, help="Time gap in seconds (default: 300)"
    )
    group.add_argument(
        "--gps-gap", type=float, default=100, help="GPS gap in metres (default: 100)"
    )
    group.add_argument("--offset", type=int, default=0, help="Number of sorted photo names to skip")
    group.add_argument("--limit", type=int, default=200, help="Maximum number of names to return")
    for command in (execute, group, show):
        command.add_argument("--json", action="store_true", help="Emit JSON (the default)")
    return parser


def _dispatch(args: argparse.Namespace) -> dict[str, Any]:
    workspace = workspace_sandbox()
    if args.command == "run":
        return run(Job.load(workspace, args.config, args.phase), args.phase, probe=args.probe)
    if args.command == "config":
        return {"config": Job.load(workspace, args.config, args.phase).show(workspace.root)}
    path = workspace.resolve(relative_path(args.metadata), must_exist=True, expect=("file",))
    return groups(path, args.time_gap, args.gps_gap, args.offset, args.limit)


def _failure(exc: CliError) -> dict[str, Any]:
    failure = {
        "code": exc.code,
        "message": str(exc),
        "retryable": exc.code == "E_DEPENDENCY",
        "hint": "",
    }
    if exc.context is not None:
        failure["context"] = exc.context
    return failure


def main(argv: Sequence[str] | None = None) -> int:
    """Run a command and write exactly one platform CLI envelope."""
    started = time.monotonic()
    data = failure = None
    try:
        data = _dispatch(_parser().parse_args(argv))
    except CliError as exc:
        failure = _failure(exc)
    except SandboxError as exc:
        code = _SANDBOX_CODES.get(exc.code, "E_CONFIG")
        failure = _failure(CliError(code, exc.message))
    except OSError as exc:
        failure = _failure(
            CliError("E_EXECUTION", f"Cannot access photogrammetry files: {exc.strerror}")
        )
    except Exception:  # noqa: BLE001 - keep the machine interface valid on an unexpected failure
        _LOG.exception("Unexpected photogrammetry failure")
        failure = _failure(
            CliError("E_EXECUTION", "Photogrammetry failed. Check stderr for details.")
        )
    envelope = {
        "ok": failure is None,
        "data": data,
        "error": failure,
        "meta": {
            "duration_ms": round((time.monotonic() - started) * 1000),
            "truncated": data is not None and data.get("next_cursor") is not None,
        },
    }
    code = 0 if failure is None else _EXIT[failure["code"]]
    try:
        sys.stdout.write(
            json.dumps(
                envelope, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
            )
            + "\n"
        )
        sys.stdout.flush()
    except OSError:
        # A buffered stdout can otherwise fail again when Python flushes it at exit.
        with suppress(OSError):
            descriptor = sys.stdout.fileno()
            with Path(os.devnull).open("wb") as sink:
                os.dup2(sink.fileno(), descriptor)
        with suppress(OSError):
            sys.stderr.write("Unable to write the photogrammetry JSON envelope.\n")
        return 1
    return code
