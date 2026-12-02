"""FastMCP server entry point for mcp-ifc (stdio transport).

Starts a read-only IFC inspection/query/validation server. Paths given
to tools are always resolved inside ``MCP_CAD_WORKSPACE_ROOT``.

Usage::

    MCP_CAD_WORKSPACE_ROOT=/abs/path uv run --project packages/mcp-ifc mcp-ifc

The MCP-exposed tool functions below deliberately mirror the names in
``mcp_ifc.tools`` (separate module namespace) so that the wire tool names
stay agent-friendly: `ifc_summary`, `ifc_query_elements`, `ifc_get_psets`,
`ifc_validate_required_props`.
"""

from __future__ import annotations

import json
import sys
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, TextContent

from mcp_cad_core import WORKSPACE_ROOT_ENV
from mcp_cad_core.log import configure_logging, get_logger
from mcp_cad_core.sandbox import SandboxError, workspace_sandbox
from mcp_ifc import __version__
from mcp_ifc import tools as t

_logger = get_logger("mcp-ifc")

mcp = FastMCP(
    name="mcp-ifc",
    instructions=(
        "Read-only IFC/BIM inspection tools. Start with ifc_summary to orient yourself, "
        "then ifc_query_elements to list elements, then ifc_get_psets or "
        "ifc_validate_required_props for details. All tools return JSON envelopes: "
        '{"ok": true, "data": ..., "meta": ...} on success, '
        '{"ok": false, "error": {"code": ..., "message": ...}} on failure. '
        "Paths are relative to the workspace root and sandboxed; traversal is rejected. "
        "Mutating tools (when added) always write new files under outputs/ and return "
        "diffs; this server never modifies input files."
    ),
)


def to_result(envelope: dict[str, Any]) -> CallToolResult:
    """Convert a response envelope into an MCP result.

    The envelope is sent as ``structuredContent`` (and as JSON text for clients
    that ignore structured output); ``"ok": false`` sets ``isError`` so agents
    cannot mistake a failed call for a success.
    """
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(envelope, ensure_ascii=False))],
        structuredContent=envelope,
        isError=envelope.get("ok") is not True,
    )


@mcp.tool()
def ifc_summary(ifc_path: str) -> CallToolResult:
    """Summarize an IFC file: schema, length unit, totals, element counts by class.

    Cheap first call for orientation. Returns a compact overview instead of
    the full element tree. Follow up with ifc_query_elements for per-class lists.

    Args:
        ifc_path: Path to the .ifc file relative to the workspace root
            (MCP_CAD_WORKSPACE_ROOT). Absolute paths inside the root also work.
    """
    return to_result(t.ifc_summary(ifc_path))


@mcp.tool()
def ifc_query_elements(
    ifc_path: str,
    ifc_class: str = "IfcProduct",
    name_pattern: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> CallToolResult:
    """List IFC elements page by page, filtered by IFC class and/or a name regex.

    Returns compact descriptors (GlobalId, class, name, predefined type,
    container) - never geometry. Use ifc_get_psets on a returned GlobalId.

    Args:
        ifc_path: Path to the .ifc file relative to the workspace root.
        ifc_class: IFC class including subclasses, e.g. IfcWall, IfcDoor,
            IfcSpace. Default: IfcProduct (all building elements).
        name_pattern: Optional case-insensitive regex matched against Name,
            e.g. "Wall.*[0-9]". Invalid regex -> invalid_input error.
        limit: Page size, 1..200 (larger values are clamped).
        offset: Zero-based index of the first returned element.
    """
    return to_result(t.ifc_query_elements(ifc_path, ifc_class, name_pattern, limit, offset))


@mcp.tool()
def ifc_get_psets(ifc_path: str, global_id: str) -> CallToolResult:
    """Return all property sets and properties of one IFC element, by GlobalId.

    Read the property data of a single element without loading geometry.
    Use ifc_query_elements first to find GlobalIds.

    Args:
        ifc_path: Path to the .ifc file relative to the workspace root.
        global_id: 22-character IFC GlobalId of the element.
    """
    return to_result(t.ifc_get_psets(ifc_path, global_id))


@mcp.tool()
def ifc_validate_required_props(
    ifc_path: str,
    ifc_class: str,
    properties: list[str],
    pset_name: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> CallToolResult:
    """Audit all elements of an IFC class for missing required properties.

    An element flags an issue when any required property is absent, null or
    empty. Returns a summary (checked, issue count, pass rate) plus
    paginated issue records. Use for model QA before downstream automation.

    Args:
        ifc_path: Path to the .ifc file relative to the workspace root.
        ifc_class: IFC class to audit including subclasses, e.g. IfcWall.
        properties: Required property names, at least one (checked across all
            property sets, or one pset when pset_name is given).
        pset_name: Optional property set scope, e.g. Pset_WallCommon.
        limit: Max issue records returned, 1..200 (clamped).
        offset: Zero-based index of the first returned issue record.
    """
    return to_result(
        t.ifc_validate_required_props(ifc_path, ifc_class, properties, pset_name, limit, offset)
    )


def main() -> None:
    """Configure logging, fail fast on a bad workspace, and serve on stdio."""
    configure_logging()
    try:
        sandbox = workspace_sandbox()
    except SandboxError as exc:
        # Fail fast: without a valid workspace the server cannot do anything useful.
        print(f"mcp-ifc: refusing to start: {exc.message}", file=sys.stderr)
        print(
            f"Set {WORKSPACE_ROOT_ENV}=/absolute/path/to/your/ifc/workspace and retry.",
            file=sys.stderr,
        )
        raise SystemExit(2) from None
    _logger.info("mcp-ifc %s starting (workspace=%s, transport=stdio)", __version__, sandbox.root)
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
