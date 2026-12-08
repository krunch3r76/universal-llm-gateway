"""fs write schemas must advertise force/stage/confirm (friction a:46264).

Live FastMCP registration already exposed the shorten-guard knobs after
9c5cd5839, but canonical.yaml fs_write omitted them — connector / catalog
projections that build from the registry rejected stage=true before the
guard ran. This gate binds every exposed write schema to the same trio.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
import yaml
from fastmcp import FastMCP

from tools.filesystem._tool_registrations import register_individual_tools
from tools.project import register_project_tools

pytestmark = pytest.mark.offline

_REPO = Path(__file__).resolve().parents[4]
_CANONICAL = _REPO / "config" / "mcp" / "canonical.yaml"
_REQUIRED = frozenset({"force", "stage", "confirm"})


def _canonical_fs_write_props() -> set[str]:
    data = yaml.safe_load(_CANONICAL.read_text(encoding="utf-8"))
    tools = data["tools"] if isinstance(data, dict) else data
    for entry in tools:
        if entry.get("canonical_name") == "fs_write":
            props = (entry.get("json_schema") or {}).get("properties") or {}
            assert isinstance(props, dict)
            return set(props)
    raise AssertionError("fs_write missing from config/mcp/canonical.yaml")


def _tool_prop_names(tool_name: str, register) -> set[str]:
    mcp = FastMCP(f"fs-write-schema-{tool_name}")
    register(mcp)
    tool = asyncio.run(mcp.get_tool(tool_name))
    params = tool.parameters
    props = params["properties"] if isinstance(params, dict) else params.properties
    return set(props)


def _assert_has_knobs(props: set[str], label: str) -> None:
    missing = _REQUIRED - props
    assert not missing, f"{label} missing {sorted(missing)}"


def test_canonical_fs_write_schema_includes_shorten_knobs() -> None:
    _assert_has_knobs(_canonical_fs_write_props(), "canonical fs_write")


def test_live_write_file_schema_includes_shorten_knobs() -> None:
    _assert_has_knobs(
        _tool_prop_names("write_file", register_individual_tools),
        "write_file schema",
    )


def test_live_write_project_file_schema_includes_shorten_knobs() -> None:
    _assert_has_knobs(
        _tool_prop_names("write_project_file", register_project_tools),
        "write_project_file schema",
    )


def test_code_fs_tools_list_schema_includes_shorten_knobs() -> None:
    """/mcp/code advertises unified fs; life demotes fs to overflow."""
    from server import _build_server

    mcp = _build_server("code")[0]
    tool = mcp.get_tool("fs")
    if asyncio.iscoroutine(tool):
        tool = asyncio.run(tool)
    assert tool is not None, "fs missing from /mcp/code after prune"
    params = tool.parameters
    props = params["properties"] if isinstance(params, dict) else params.properties
    _assert_has_knobs(set(props), "fs tools/list (code)")
