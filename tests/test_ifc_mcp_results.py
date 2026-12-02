"""MCP-level checks: failures set isError and every result has structuredContent."""

from __future__ import annotations

import asyncio
from pathlib import Path

from mcp.shared.memory import create_connected_server_and_client_session

from mcp_ifc.server import mcp


def _call(name: str, arguments: dict[str, object]):
    async def run():
        async with create_connected_server_and_client_session(mcp._mcp_server) as client:
            return await client.call_tool(name, arguments)

    return asyncio.run(run())


def test_tool_registry_snapshot() -> None:
    async def names() -> list[str]:
        async with create_connected_server_and_client_session(mcp._mcp_server) as client:
            return sorted(t.name for t in (await client.list_tools()).tools)

    assert asyncio.run(names()) == [
        "ifc_get_psets",
        "ifc_query_elements",
        "ifc_summary",
        "ifc_validate_required_props",
    ]


def test_missing_file_sets_is_error_with_structured_content(workspace: Path) -> None:
    result = _call("ifc_summary", {"ifc_path": "missing.ifc"})
    assert result.isError is True
    assert result.structuredContent["ok"] is False
    assert result.structuredContent["error"]["code"] == "file_not_found"


def test_path_traversal_sets_is_error(workspace: Path) -> None:
    result = _call("ifc_summary", {"ifc_path": "../outside.ifc"})
    assert result.isError is True
    assert result.structuredContent["ok"] is False
    assert result.structuredContent["error"]["code"] == "path_traversal"


def test_text_content_equals_structured_content(workspace: Path) -> None:
    """Parsed text content and structuredContent are the same JSON document."""
    import json

    result = _call("ifc_summary", {"ifc_path": "missing.ifc"})
    assert json.loads(result.content[0].text) == result.structuredContent


def test_success_result_is_not_error(workspace: Path) -> None:
    from conftest import make_ifc_model

    make_ifc_model().write(str(workspace / "model.ifc"))
    result = _call("ifc_summary", {"ifc_path": "model.ifc"})
    assert not result.isError
    assert result.structuredContent["ok"] is True
    assert result.structuredContent["data"]
