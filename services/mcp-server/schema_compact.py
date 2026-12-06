"""Post-process MCP tool schemas for wire size — strip FastMCP bloat.

FastMCP generates verbose JSON Schema from Python type hints:
- ``anyOf: [{type: X}, {type: null}]`` for every ``X | None`` param
- ``default: null`` on every optional
- ``outputSchema`` (rarely consumed by clients)
- ``_meta: {fastmcp: {tags: []}}`` metadata
- ``default: false`` / ``default: ""`` / ``default: 0`` for obvious defaults

A server-level ``Transform`` wraps each tool at ``tools/list`` time so
``to_mcp_tool()`` emits compact schemas on the wire.  ~30-40% reduction on
typical tool sets.  Underlying ``Tool.parameters`` are untouched so overflow
metadata capture (pre-prune) stays consistent.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from fastmcp.server.transforms import GetToolNext, Transform
from fastmcp.utilities.versions import VersionSpec

if TYPE_CHECKING:
    from fastmcp import FastMCP
    from fastmcp.tools.base import Tool

# SEP-2106: keep wire outputSchema only where shape is truthful (see advertised_output_schema).
#
# Admission procedure for a new tool:
# 1. Criteria — (a) every success/error path returns a JSON object at the top level
#    for every op the tool supports; (b) a truthful compact schema can live here
#    (type object, additionalProperties true; typed properties only when guaranteed);
#    (c) serialized tools/list growth for that tool stays under 400 bytes.
# 2. Tests — HTTP JSON-RPC (protocol 2026-07-28) wire tests for success, bad argument,
#    and raised error, each with conforming structuredContent and correct isError.
# 3. Budget — whole allowlist commit adds under 2,500 bytes to /mcp/code tools/list
#    and zero bytes to /mcp/life (only admit primary tools on the code mount).
OUTPUT_SCHEMA_ALLOWLIST: frozenset[str] = frozenset(
    {
        "fleet_liveness",
        "team_dispatch",
        "cortex_read",
        "rag",
        "agent_bus_read",
        "fs_read",
        "observability",
        "grok_routing_read",
    }
)

# Truthful guarantee: object-shaped dict payloads only (per-op shapes vary too much to assert).
_ALLOWLIST_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": True,
}

_TRIVIAL_DEFAULTS: set[type] = {type(None), bool, int, float, str}

_TRIVIAL_DEFAULT_VALUES: dict[type, set[object]] = {
    type(None): {None},
    bool: {False},
    int: {0},
    float: {0.0},
    str: {""},
}


def _is_trivial_default(value: object) -> bool:
    """True if default is the zero-value for its type (null, false, 0, 0.0, "")."""
    vtype = type(value)
    if vtype not in _TRIVIAL_DEFAULTS:
        return False
    return value in _TRIVIAL_DEFAULT_VALUES.get(vtype, set())


def _drop_null_branches(prop: dict[str, Any]) -> dict[str, Any]:
    """Remove ``{type: null}`` branches from ``anyOf``; collapse if only one remains.

    FastMCP emits ``anyOf: [X, {type: null}]`` (and 3-branch variants like
    ``[string, object, null]``) for optional params. Strict wire-schema
    validators (xAI, Gemini — see google/adk-python #3424) reject ``anyOf``
    when the property lacks a sibling top-level ``type``. LLMs treat optional
    params as "omit if unused" rather than sending ``null`` explicitly, so
    dropping null branches on the wire is safe: the Python type hint still
    admits ``None`` and Pydantic validates inputs against the in-memory schema
    independently of the wire schema.
    """
    any_of = prop.get("anyOf")
    if not isinstance(any_of, list):
        return prop

    non_null = [b for b in any_of if isinstance(b, dict) and b != {"type": "null"}]
    if len(non_null) == len(any_of):
        return prop

    compact = {k: v for k, v in prop.items() if k != "anyOf"}
    if len(non_null) == 1:
        compact.update(non_null[0])
    elif len(non_null) > 1:
        compact["anyOf"] = non_null
    return compact


def _preserve_string_object_union(prop: dict[str, Any]) -> dict[str, Any]:
    """Keep string+object ``anyOf`` for map-shaped digest preconditions."""
    any_of = prop.get("anyOf")
    if not isinstance(any_of, list):
        return prop
    branches = [b for b in any_of if isinstance(b, dict) and b.get("type") != "null"]
    types = {b.get("type") for b in branches}
    if {"string", "object"} <= types:
        compact = {k: v for k, v in prop.items() if k != "anyOf"}
        compact["anyOf"] = branches
        return compact
    return prop


def _prefer_object_branch(prop: dict[str, Any]) -> dict[str, Any]:
    """For ``anyOf: [string, object, ...]``: promote object branch to top level.

    When a union contains an object branch, strict wire-schema validators
    (xAI, OpenAI strict mode) need a single top-level ``type``. Structured
    clients (LLMs that emit tool arguments) prefer objects; legacy string-form
    callers are absorbed by server-side JSON parsing. Picking the object branch
    satisfies the validator and matches the canonical LLM call shape.
    """
    any_of = prop.get("anyOf")
    if not isinstance(any_of, list) or len(any_of) < 2:
        return prop

    object_branch: dict[str, Any] | None = None
    for branch in any_of:
        if isinstance(branch, dict) and branch.get("type") == "object":
            object_branch = branch
            break

    if object_branch is None:
        return prop

    compact = {k: v for k, v in prop.items() if k != "anyOf"}
    compact.update(object_branch)
    if compact.get("default") == "{}":
        compact["default"] = {}
    return compact


def minify_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Compact a JSON Schema dict: strip trivial defaults, simplify nullables."""
    if not isinstance(schema, dict):
        return schema

    props = schema.get("properties")
    if not isinstance(props, dict):
        return schema

    compact_props: dict[str, Any] = {}
    for name, prop in props.items():
        if not isinstance(prop, dict):
            compact_props[name] = prop
            continue

        prop = _drop_null_branches(prop)
        if name == "expected_read_sha256":
            prop = _preserve_string_object_union(prop)
        else:
            prop = _prefer_object_branch(prop)

        if "default" in prop and _is_trivial_default(prop["default"]):
            prop = {k: v for k, v in prop.items() if k != "default"}

        compact_props[name] = prop

    result = dict(schema)
    result["properties"] = compact_props
    return result


def _model_fields(mcp_tool: Any) -> dict[str, Any]:
    return getattr(mcp_tool.__class__, "model_fields", {}) or {}


def read_input_schema(mcp_tool: Any) -> Any:
    """Read the tool input schema across MCP SDK v1 (``inputSchema``) and v2 (``input_schema``).

    SDK v2 keeps ``inputSchema`` as a read-only alias, so writers must use the field
    that ``model_fields`` actually declares.
    """
    if "input_schema" in _model_fields(mcp_tool):
        return mcp_tool.input_schema
    return getattr(mcp_tool, "inputSchema", None)


def write_input_schema(mcp_tool: Any, schema: dict[str, Any]) -> None:
    """Write the tool input schema on whichever field this SDK generation stores."""
    if "input_schema" in _model_fields(mcp_tool):
        mcp_tool.input_schema = schema
        return
    mcp_tool.inputSchema = schema


def clear_output_schema(mcp_tool: Any) -> None:
    """Drop the output schema. v2 renamed the stored field to ``output_schema``."""
    fields = _model_fields(mcp_tool)
    if "output_schema" in fields:
        mcp_tool.output_schema = None
    elif "outputSchema" in fields:
        mcp_tool.outputSchema = None


def write_output_schema(mcp_tool: Any, schema: dict[str, Any]) -> None:
    """Set the wire output schema on whichever field this SDK generation stores."""
    fields = _model_fields(mcp_tool)
    if "output_schema" in fields:
        mcp_tool.output_schema = schema
        return
    mcp_tool.outputSchema = schema


def advertised_output_schema(tool_name: str) -> dict[str, Any] | None:
    """Hand-compact output schemas for allowlisted tools; None clears on the wire."""
    if tool_name not in OUTPUT_SCHEMA_ALLOWLIST:
        return None
    return dict(_ALLOWLIST_OUTPUT_SCHEMA)


def _compact_mcp_tool(mcp_tool: Any, *, tool_name: str) -> Any:
    """Apply wire-schema mutations in order (matches legacy patch)."""
    schema = read_input_schema(mcp_tool)
    if isinstance(schema, dict):
        write_input_schema(mcp_tool, minify_schema(schema))
    output_schema = advertised_output_schema(tool_name)
    if output_schema is None:
        clear_output_schema(mcp_tool)
    else:
        write_output_schema(mcp_tool, output_schema)
    mcp_tool.meta = None
    return mcp_tool


class _CompactToolProxy:
    """Delegate to a Tool but emit compact schemas from ``to_mcp_tool``."""

    __slots__ = ("_tool",)

    def __init__(self, tool: Tool) -> None:
        self._tool = tool

    def to_mcp_tool(self, **overrides: Any) -> Any:
        return _compact_mcp_tool(
            self._tool.to_mcp_tool(**overrides), tool_name=self._tool.name
        )

    def __getattr__(self, name: str) -> Any:
        return getattr(self._tool, name)


class CompactSchemaTransform(Transform):
    """FastMCP list-tools transform — compact schemas at serialization time."""

    async def list_tools(self, tools: Sequence[Tool]) -> Sequence[Tool]:
        return [_CompactToolProxy(t) for t in tools]

    async def get_tool(
        self, name: str, call_next: GetToolNext, *, version: VersionSpec | None = None
    ) -> Tool | None:
        tool = await call_next(name, version=version)
        return _CompactToolProxy(tool) if tool else None


def register_compact_schema_transform(mcp: FastMCP) -> None:
    """Register compact-schema transform on the FastMCP server instance.

    Must run after all tools are registered and before any ``tools/list``
    response is served.
    """
    mcp.add_transform(CompactSchemaTransform())
