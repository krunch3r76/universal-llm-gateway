"""SEP-2106 structuredContent emission for allowlisted tools."""

from __future__ import annotations

import json
from typing import Any

from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools.base import ToolResult
from mcp import types as mt
from schema_compact import OUTPUT_SCHEMA_ALLOWLIST


def structured_tool_dict(payload: dict[str, Any]) -> ToolResult:
    """Mirror FastMCP dict JSON text while also populating structuredContent."""
    text = json.dumps(payload, separators=(",", ":"), default=str)
    return ToolResult(
        content=[mt.TextContent(type="text", text=text)],
        structured_content=payload,
    )


class StructuredOutputMiddleware(Middleware):
    """Attach structuredContent to allowlisted tool results that are plain dicts."""

    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        tool_name = getattr(context.message, "name", "")
        result = await call_next(context)
        if tool_name not in OUTPUT_SCHEMA_ALLOWLIST:
            return result
        if isinstance(result, ToolResult):
            if result.structured_content is not None:
                return result
            if len(result.content) == 1:
                block = result.content[0]
                text = getattr(block, "text", None)
                if isinstance(text, str):
                    try:
                        parsed = json.loads(text)
                    except json.JSONDecodeError:
                        return result
                    if isinstance(parsed, dict):
                        return ToolResult(
                            content=result.content,
                            structured_content=parsed,
                            meta=result.meta,
                            is_error=result.is_error,
                        )
            return result
        if isinstance(result, dict):
            return structured_tool_dict(result)
        return result


def register_structured_output_middleware(mcp: Any) -> None:
    """Register structured-output middleware on a FastMCP instance."""
    mcp.add_middleware(StructuredOutputMiddleware())
