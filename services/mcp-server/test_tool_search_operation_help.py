"""Exact operation lookup, dispatch operation_help, and inventory tests."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
MCP_SERVER_DIR = REPO_ROOT / "services" / "mcp-server"
sys.path.insert(0, str(MCP_SERVER_DIR))
os.environ.setdefault("MCP_AUTH_TOKEN", "test-noop")
os.environ.setdefault("MCP_OAUTH_DISABLED", "1")


@pytest.fixture(scope="module")
def server_state() -> dict:
    import tool_search as ts_module  # noqa: PLC0415
    from server import _build_server  # noqa: PLC0415

    mcp, overflow_md, overflow_reg = _build_server()
    return {
        "mcp": mcp,
        "overflow_metadata": overflow_md,
        "overflow_registry": overflow_reg,
        "manifest": dict(ts_module._MANIFEST),
    }


def _invoke_tool_search(server_state: dict, query: str) -> dict:
    from tool_search import execute_tool_search  # noqa: PLC0415

    return execute_tool_search(query, limit=5, manifest=server_state["manifest"])


def test_markdown_from_dict_exact_lookup_projection(server_state: dict) -> None:
    payload = _invoke_tool_search(server_state, "markdown from_dict")
    assert payload["results"][0]["name"] == "markdown"
    help_doc = payload["results"][0]["operation_help"]
    assert help_doc["op"] == "from_dict"
    assert 'from_dict' in help_doc["dispatch_template"]
    assert "list" not in help_doc["dispatch_template"]
    req_names = {r["name"] for r in help_doc["required_args"]}
    assert {"sandbox", "path", "content"} <= req_names
    sandbox_row = next(r for r in help_doc["required_args"] if r["name"] == "sandbox")
    assert sandbox_row.get("required_in_practice") is True
    assert "rejected at runtime" in str(sandbox_row.get("served_default", ""))
    content_row = next(r for r in help_doc["required_args"] if r["name"] == "content")
    assert "JSON string" in content_row.get("structure", "")
    assert "validate_heading_tree" in content_row.get("structure", "")


def test_read_file_exact_lookup_read_only(server_state: dict, tmp_path: Path) -> None:
    root = tmp_path / "files"
    root.mkdir()
    rel = "fixture.md"
    (root / rel).write_text("# Title\n\nBody\n", encoding="utf-8")
    payload = _invoke_tool_search(server_state, "read_file")
    help_doc = payload["results"][0]["operation_help"]
    assert help_doc["tool"] == "read_file"
    assert help_doc.get("op") is None
    assert "Read-only" in help_doc["effect"]
    req = {r["name"] for r in help_doc["required_args"]}
    assert "path" in req

    from tools._file_helpers import read_file_result  # noqa: PLC0415

    out = read_file_result(rel, root=root, binary=False, export=True)
    assert "content" in out
    assert "Title" in out["content"]


def test_broad_queries_stay_compact(server_state: dict) -> None:
    import tool_search as ts_module  # noqa: PLC0415

    manifest_names = set(server_state["manifest"])
    queries = ["read only query database", "fetch web page", "lint quality gate"]
    ceilings = {
        "read only query database": 11500,
        "fetch web page": 11500,
        "lint quality gate": 11500,
    }
    for query in queries:
        tokens = query.lower().split()
        assert not any(t in manifest_names for t in tokens), query
        payload = _invoke_tool_search(server_state, query)
        for row in payload.get("results", []):
            assert "operation_help" not in row
            assert "properties" not in row
        assert len(json.dumps(payload)) <= ceilings[query]


def test_markdown_from_dict_hermetic_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import tools.markdown_tool as mt  # noqa: PLC0415

    monkeypatch.setattr(mt, "_FILES_ROOT", tmp_path)
    from server import _build_server  # noqa: PLC0415

    _, _, reg = _build_server()
    markdown_fn = reg["markdown"]
    rel = "notes/tmp/test-note.md"
    content_json = json.dumps({"Title": {"Purpose": "A body", "Result": "Another body"}})
    out = markdown_fn(
        op="from_dict",
        sandbox="cortex",
        path=rel,
        content=content_json,
    )
    assert out.get("status") == "written"
    text = (tmp_path / rel).read_text(encoding="utf-8")
    assert "# Title" in text
    assert "## Purpose" in text
    assert "A body" in text
    assert "## Result" in text
    assert "Another body" in text


def test_markdown_default_sandbox_error_matches_projection(server_state: dict) -> None:
    from server import _build_server  # noqa: PLC0415

    _, md, reg = _build_server()
    markdown_fn = reg["markdown"]
    err = markdown_fn(
        op="from_dict",
        path="notes/tmp/x.md",
        content='{"A":"b"}',
    )["error"]
    assert "Unknown sandbox 'context'" in err
    payload = _invoke_tool_search(server_state, "markdown from_dict")
    sandbox_row = next(
        r
        for r in payload["results"][0]["operation_help"]["required_args"]
        if r["name"] == "sandbox"
    )
    assert "rejected at runtime" in str(sandbox_row.get("served_default", ""))


def test_operations_args_in_schema_properties(server_state: dict) -> None:
    from tool_search_operation_help import operations_args_subset_of_schema_properties

    missing_report: list[str] = []
    for name, (desc, schema) in server_state["overflow_metadata"].items():
        missing = operations_args_subset_of_schema_properties(desc, schema)
        if missing:
            missing_report.append(f"{name}: {missing}")
    assert not missing_report, "\n".join(missing_report)


def test_dual_call_site_identity_markdown_from_dict(server_state: dict) -> None:
    from tool_search_operation_help import project_operation_help
    from tools._overflow_dispatch import finalize_dispatch_envelope

    desc, schema = server_state["overflow_metadata"]["markdown"]
    search_help = _invoke_tool_search(server_state, "markdown from_dict")["results"][0][
        "operation_help"
    ]
    dispatch_help = finalize_dispatch_envelope(
        "markdown",
        {"op": "from_dict", "sandbox": "cortex", "path": "notes/tmp/x.md", "data": {}},
        {
            "tool": "markdown",
            "result": {
                "error": "markdown() got an unexpected keyword argument 'data'",
                "error_type": "TypeError",
            },
        },
        server_state["overflow_metadata"],
        exc=TypeError("unexpected keyword argument 'data'"),
    )["operation_help"]
    assert dispatch_help == search_help
    direct = project_operation_help("markdown", "from_dict", desc, schema)
    assert direct == search_help


def test_read_file_projection_metadata_identity(server_state: dict) -> None:
    from tool_search_operation_help import project_operation_help

    desc, schema = server_state["overflow_metadata"]["read_file"]
    a = project_operation_help("read_file", None, desc, schema)
    b = project_operation_help("read_file", None, desc, schema)
    assert a == b


def test_dispatch_operation_help_shapes(
    server_state: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tools.markdown_tool as mt  # noqa: PLC0415

    monkeypatch.setattr(mt, "_FILES_ROOT", tmp_path)
    from tools._agent_tools import parse_dispatch_arguments
    from tools._overflow_dispatch import call_overflow_tool, finalize_dispatch_envelope

    fn = server_state["overflow_registry"]["markdown"]
    parsed = parse_dispatch_arguments(
        '{"op":"from_dict","sandbox":"cortex","path":"notes/tmp/x.md","data":{}}'
    )
    assert parsed is not None
    try:
        asyncio.run(call_overflow_tool(fn, parsed))
        raise AssertionError("expected TypeError")
    except TypeError as exc:
        env = finalize_dispatch_envelope(
            "markdown",
            parsed,
            {
                "tool": "markdown",
                "result": {
                    "error": str(exc),
                    "error_type": "TypeError",
                },
            },
            server_state["overflow_metadata"],
            exc=exc,
        )
    assert env["operation_help"]["op"] == "from_dict"

    parsed_missing = parse_dispatch_arguments(
        '{"op":"from_dict","sandbox":"cortex","path":"notes/tmp/x.md"}'
    )
    result = asyncio.run(call_overflow_tool(fn, parsed_missing))
    env2 = finalize_dispatch_envelope(
        "markdown",
        parsed_missing,
        {"tool": "markdown", "result": result},
        server_state["overflow_metadata"],
        exc=None,
    )
    assert env2["operation_help"]["op"] == "from_dict"
    assert "content" in env2["result"]["error"]

    ok = asyncio.run(
        call_overflow_tool(
            fn,
            {
                "op": "from_dict",
                "sandbox": "cortex",
                "path": "notes/tmp/x.md",
                "content": '{"T":"b"}',
            },
        )
    )
    env_ok = finalize_dispatch_envelope(
        "markdown",
        {"op": "from_dict"},
        {"tool": "markdown", "result": ok},
        server_state["overflow_metadata"],
        exc=None,
    )
    assert "operation_help" not in env_ok


def test_inventory_measurement(server_state: dict) -> None:
    from tool_search_operation_help import measure_manifest_operation_help_inventory

    report = measure_manifest_operation_help_inventory(
        server_state["manifest"], server_state["overflow_metadata"]
    )
    print(json.dumps(report, indent=2))
    assert report["total"] == len(server_state["manifest"])
    assert "markdown" in report["concrete_names"]
    assert "read_file" in report["concrete_names"]