"""SEP-2106 structuredContent emission for allowlisted tools."""

from __future__ import annotations

import json
import logging
from typing import Any

import jsonschema
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools.base import ToolResult
from mcp import types as mt
from schema_compact import OUTPUT_SCHEMA_ALLOWLIST, advertised_output_schema

logger = logging.getLogger(__name__)


def structured_tool_dict(payload: dict[str, Any]) -> ToolResult:
    """Mirror FastMCP dict JSON text while also populating structuredContent."""
    text = json.dumps(payload, separators=(",", ":"), default=str)
    return ToolResult(
        content=[mt.TextContent(type="text", text=text)],
        structured_content=payload,
    )


def _schema_validator(tool_name: str) -> jsonschema.Draft202012Validator | None:
    schema = advertised_output_schema(tool_name)
    if schema is None:
        return None
    return jsonschema.Draft202012Validator(schema)


def validates_allowlisted_structured(tool_name: str, payload: dict[str, Any]) -> bool:
    validator = _schema_validator(tool_name)
    if validator is None:
        return False
    return validator.is_valid(payload)


def _single_text(result: ToolResult) -> str | None:
    if len(result.content) != 1:
        return None
    block = result.content[0]
    text = getattr(block, "text", None)
    return text if isinstance(text, str) else None


def _joined_text_blocks(result: ToolResult) -> str:
    """Join all text blocks (multi-block isError results)."""
    parts: list[str] = []
    for block in result.content:
        text = getattr(block, "text", None)
        if isinstance(text, str):
            parts.append(text)
    return "\n".join(parts)


def _parsed_dict_from_text(text: str) -> dict[str, Any] | None:
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _failure_envelope(*, text: str, error: str) -> dict[str, Any]:
    return {"status": "failed", "error": error, "message": text}


def _conforming_envelope(
    tool_name: str,
    result: ToolResult,
    *,
    text: str | None,
    candidate: dict[str, Any] | None,
) -> dict[str, Any]:
    if candidate is not None and validates_allowlisted_structured(tool_name, candidate):
        return candidate
    if candidate is not None:
        logger.warning(
            "structured output allowlist: %s payload failed schema validation; wrapping",
            tool_name,
        )
    joined = _joined_text_blocks(result)
    message = (
        text
        if text is not None
        else joined
        if joined
        else json.dumps(candidate, default=str)
        if candidate
        else ""
    )
    if result.is_error:
        error = "tool_error" if candidate is None else "ValidationError"
    else:
        error = "structured_output_shape"
    envelope = _failure_envelope(text=message, error=error)
    if not validates_allowlisted_structured(tool_name, envelope):
        envelope = {"status": "failed", "error": "tool_error", "message": message}
    return envelope


def _iserror_tool_result_from_fastmcp(exc: ToolError) -> ToolResult:
    """Match FastMCP ``_on_call_tool`` FastMCPError → CallToolResult text (mcp_operations.py)."""
    text = str(exc)
    return ToolResult(
        content=[mt.TextContent(type="text", text=text)],
        is_error=True,
    )


def conform_allowlisted_tool_result(tool_name: str, result: ToolResult) -> ToolResult:
    """Every allowlisted tool result gets schema-valid structuredContent; text unchanged."""
    text = _single_text(result)
    candidate: dict[str, Any] | None = None
    if isinstance(result.structured_content, dict):
        candidate = result.structured_content
    elif result.structured_content is not None:
        logger.warning(
            "structured output allowlist: %s structured_content is not a dict; wrapping",
            tool_name,
        )
        candidate = None
    elif text is not None:
        candidate = _parsed_dict_from_text(text)

    if (
        candidate is not None
        and validates_allowlisted_structured(tool_name, candidate)
        and result.structured_content == candidate
    ):
        return result

    if candidate is not None and validates_allowlisted_structured(tool_name, candidate):
        return ToolResult(
            content=result.content,
            structured_content=candidate,
            meta=result.meta,
            is_error=result.is_error,
        )

    structured = _conforming_envelope(tool_name, result, text=text, candidate=candidate)
    return ToolResult(
        content=result.content,
        structured_content=structured,
        meta=result.meta,
        is_error=result.is_error,
    )


class StructuredOutputMiddleware(Middleware):
    """Attach validated structuredContent to every allowlisted tool result."""

    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        tool_name = getattr(context.message, "name", "")
        allowlisted = tool_name in OUTPUT_SCHEMA_ALLOWLIST
        try:
            result = await call_next(context)
        except ToolError as exc:
            # FastMCP call_tool masks tool-body failures as ToolError; _on_call_tool
            # turns FastMCPError into isError CallToolResult (str(e)). Convert here
            # so allowlisted tools still emit structuredContent on the wire.
            if not allowlisted:
                raise
            result = _iserror_tool_result_from_fastmcp(exc)
            return conform_allowlisted_tool_result(tool_name, result)
        # Re-raise NotFoundError, DisabledError, MCPError, CancelledError, and
        # ValidationError (ToolErrorEnricher is outer) — not caught above.
        if not allowlisted:
            return result
        if isinstance(result, dict):
            result = structured_tool_dict(result)
        if not isinstance(result, ToolResult):
            return result
        return conform_allowlisted_tool_result(tool_name, result)


def register_structured_output_middleware(mcp: Any) -> None:
    """Register structured-output middleware on a FastMCP instance."""
    mcp.add_middleware(StructuredOutputMiddleware())
