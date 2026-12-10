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

# Payload byte ceilings: db/web at 348fc4e0 (pre operation_help); markdown re-baselined
# after c51535fc corrected markdown Operations rows (manifest wire includes required_args_by_op).
_AC3A_PRECHANGE_PAYLOAD_BYTES = {
    "read only query database": 1290,
    "fetch web page": 1185,
    "markdown": 1832,
}

# Pre-change inventory at 348fc4e0 on code surface (no operation_help projection yet).
_INVENTORY_AT_348FC4E0 = {
    "total": 92,
    "stub_template_count": 89,
    "concrete_help_count": 0,
}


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


async def _dispatch(server_state: dict, tool: str, arguments: str) -> dict:
    dispatch_tool = await server_state["mcp"].get_tool("dispatch")
    return await dispatch_tool.fn(tool=tool, arguments=arguments)


def test_markdown_from_dict_exact_lookup_projection(server_state: dict) -> None:
    payload = _invoke_tool_search(server_state, "markdown from_dict")
    assert payload["results"][0]["name"] == "markdown"
    help_doc = payload["results"][0]["operation_help"]
    assert help_doc["op"] == "from_dict"
    assert "from_dict" in help_doc["dispatch_template"]
    req_names = {r["name"] for r in help_doc["required_args"]}
    assert {"sandbox", "path", "content"} <= req_names
    sandbox_row = next(r for r in help_doc["required_args"] if r["name"] == "sandbox")
    assert sandbox_row.get("required_in_practice") is True
    assert sandbox_row.get("served_default") == "context"
    assert "rejected at runtime" in str(sandbox_row.get("served_default_note", ""))
    content_row = next(r for r in help_doc["required_args"] if r["name"] == "content")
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
    req = {r["name"] for r in help_doc["required_args"]}
    assert "path" in req

    from tools._file_helpers import read_file_result  # noqa: PLC0415

    out = read_file_result(rel, root=root, binary=False, export=True)
    assert "content" in out
    assert "Title" in out["content"]


def test_broad_queries_stay_compact(server_state: dict) -> None:
    from tool_search_matcher import _tokenize

    manifest_names = set(server_state["manifest"])
    for query, ceiling in _AC3A_PRECHANGE_PAYLOAD_BYTES.items():
        tokens = _tokenize(query)
        # CHOICE: spec names query "markdown" but its token is a manifest entry name;
        # broad path still must not attach operation_help (no op token in query).
        if query != "markdown":
            assert not any(t in manifest_names for t in tokens), query
        payload = _invoke_tool_search(server_state, query)
        for row in payload.get("results", []):
            assert "operation_help" not in row
            assert "properties" not in row
        if query == "markdown":
            markdown_row = next(r for r in payload["results"] if r["name"] == "markdown")
            assert markdown_row.get("required_args_by_op")
        assert len(json.dumps(payload)) <= ceiling, (
            f"{query}: {len(json.dumps(payload))} > ceiling {ceiling}"
        )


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


def test_markdown_default_sandbox_error_matches_projection(server_state: dict) -> None:
    from server import _build_server  # noqa: PLC0415

    _, _, reg = _build_server()
    markdown_fn = reg["markdown"]
    err = markdown_fn(
        op="from_dict",
        path="notes/tmp/x.md",
        content='{"A":"b"}',
    )["error"]
    payload = _invoke_tool_search(server_state, "markdown from_dict")
    sandbox_row = next(
        r
        for r in payload["results"][0]["operation_help"]["required_args"]
        if r["name"] == "sandbox"
    )
    assert err == sandbox_row["runtime_outcome"]


def test_operations_args_in_schema_properties(server_state: dict) -> None:
    from tool_search_operation_help import operations_args_subset_of_schema_properties

    missing_report: list[str] = []
    for name, (desc, schema) in server_state["overflow_metadata"].items():
        missing = operations_args_subset_of_schema_properties(desc, schema)
        if missing:
            missing_report.append(f"{name}: {missing}")
    assert not missing_report, "\n".join(missing_report)


def test_dual_call_site_identity_markdown_from_dict(server_state: dict) -> None:
    search_help = _invoke_tool_search(server_state, "markdown from_dict")["results"][0][
        "operation_help"
    ]

    async def _kw_error() -> dict:
        return await _dispatch(
            server_state,
            "markdown",
            '{"op":"from_dict","sandbox":"cortex","path":"notes/tmp/x.md","data":{}}',
        )

    env = asyncio.run(_kw_error())
    assert env["operation_help"] == search_help


def test_read_file_projection_metadata_identity(server_state: dict) -> None:
    import tool_search as ts_module  # noqa: PLC0415
    from tool_search_operation_help import project_operation_help

    closure_meta = ts_module._OVERFLOW_METADATA.get("read_file")
    build_meta = server_state["overflow_metadata"].get("read_file")
    assert closure_meta is not None and build_meta is not None
    assert closure_meta == build_meta
    help_a = project_operation_help("read_file", None, *closure_meta)
    help_b = project_operation_help("read_file", None, *build_meta)
    assert help_a == help_b


def test_dispatch_operation_help_ac8_end_to_end(
    server_state: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tools.markdown_tool as mt  # noqa: PLC0415

    monkeypatch.setattr(mt, "_FILES_ROOT", tmp_path)
    reg = server_state["overflow_registry"]

    async def _cases() -> None:
        env_kw = await _dispatch(
            server_state,
            "markdown",
            '{"op":"from_dict","sandbox":"cortex","path":"notes/tmp/x.md","data":{}}',
        )
        assert env_kw["operation_help"]["op"] == "from_dict"

        env_missing = await _dispatch(
            server_state,
            "markdown",
            '{"op":"from_dict","sandbox":"cortex","path":"notes/tmp/x.md"}',
        )
        assert env_missing["operation_help"]["op"] == "from_dict"
        assert "content" in env_missing["result"]["error"]

        orig = reg["markdown"]

        def _runtime_down(**_kwargs: object) -> dict:
            raise RuntimeError("backend down")

        reg["markdown"] = _runtime_down
        env_rt = await _dispatch(
            server_state,
            "markdown",
            '{"op":"from_dict","sandbox":"cortex","path":"notes/tmp/x.md","data":{}}',
        )
        reg["markdown"] = orig
        assert "operation_help" not in env_rt

        def _type_mismatch(**_kwargs: object) -> dict:
            raise TypeError("expected str, got int")

        reg["markdown"] = _type_mismatch
        env_tm = await _dispatch(
            server_state,
            "markdown",
            '{"op":"from_dict","sandbox":"cortex","path":"notes/tmp/x.md"}',
        )
        reg["markdown"] = orig
        assert "operation_help" not in env_tm

        env_ok = await _dispatch(
            server_state,
            "markdown",
            '{"op":"from_dict","sandbox":"cortex","path":"notes/tmp/x.md","content":"{\\"T\\":\\"b\\"}"}',
        )
        assert env_ok["result"].get("status") == "written"
        assert "operation_help" not in env_ok

    asyncio.run(_cases())


def test_inventory_measurement(server_state: dict) -> None:
    from tool_search_operation_help import measure_manifest_operation_help_inventory

    report = measure_manifest_operation_help_inventory(
        server_state["manifest"], server_state["overflow_metadata"]
    )
    before = _INVENTORY_AT_348FC4E0
    print(
        json.dumps(
            {"before_348fc4e0": before, "after": report},
            indent=2,
        )
    )
    assert report["total"] == before["total"]
    assert before["concrete_help_count"] == 0
    assert report["concrete_help_count"] > before["concrete_help_count"]
    assert "markdown" in report["concrete_names"]
    assert "read_file" in report["concrete_names"]