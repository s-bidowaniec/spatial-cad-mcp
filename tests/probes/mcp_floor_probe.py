"""Check that an MCP SDK preserves a directly returned CallToolResult on the wire.

Run against the declared floor of ``mcp-ifc`` (isolated environment, no project)::

    uv run --no-project -p 3.12 --with mcp==1.19.0 --with "pydantic<2.12" \
        python tests/probes/mcp_floor_probe.py

Exit code 0 means ``isError`` and ``structuredContent`` arrive intact. The pydantic
pin is only needed because FastMCP before 1.20 imports a pydantic private helper
that newer pydantic releases removed.
"""

from __future__ import annotations

import asyncio
import json
import sys
from importlib.metadata import version
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import CallToolResult, TextContent

server = FastMCP("probe")


def _result(envelope: dict[str, Any]) -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(envelope))],
        structuredContent=envelope,
        isError=envelope["ok"] is not True,
    )


@server.tool()
def good() -> CallToolResult:
    """Return a success envelope."""
    return _result({"ok": True, "data": {}, "meta": {}})


@server.tool()
def bad() -> CallToolResult:
    """Return a failure envelope."""
    err = {"code": "x", "message": "m", "retryable": False}
    return _result({"ok": False, "error": err, "meta": {}})


async def _main() -> int:
    async with create_connected_server_and_client_session(server._mcp_server) as client:
        good_result = await client.call_tool("good", {})
        bad_result = await client.call_tool("bad", {})
    passed = (
        not good_result.isError
        and good_result.structuredContent is not None
        and bad_result.isError is True
        and bad_result.structuredContent is not None
    )
    sys.stdout.write(f"mcp {version('mcp')}: {'PASS' if passed else 'FAIL'}\n")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(_main()))
