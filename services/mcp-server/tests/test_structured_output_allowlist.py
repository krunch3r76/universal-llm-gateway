"""SEP-2106 outputSchema allowlist and structuredContent on tools/call."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import jsonschema
import pytest
from starlette.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parents[3]
MCP_SERVER_DIR = REPO_ROOT / "services" / "mcp-server"
sys.path.insert(0, str(MCP_SERVER_DIR))
sys.path.insert(0, str(REPO_ROOT / "libs"))
sys.path.insert(0, str(REPO_ROOT / "services" / "universal-stargate"))

os.environ.setdefault("MCP_AUTH_TOKEN", "test-noop")
os.environ.setdefault("MCP_OAUTH_DISABLED", "1")
os.environ["PROJECT_ROOT"] = str(REPO_ROOT)
os.environ["FASTMCP_JSON_RESPONSE"] = "1"

from dual_endpoint_http import (  # noqa: E402
    MCP_CODE_PATH,
    MCP_LIFE_PATH,
    build_dual_endpoint_app,
)
from fastmcp.exceptions import ToolError  # noqa: E402
from fastmcp.tools.base import ToolResult  # noqa: E402
from mcp import types as mt  # noqa: E402
from schema_compact import (  # noqa: E402
    OUTPUT_SCHEMA_ALLOWLIST,
    _CompactToolProxy,
    advertised_output_schema,
)
from structured_output_emit import (  # noqa: E402
    conform_allowlisted_tool_result,
)

pytestmark = pytest.mark.offline

_ACCEPT = "application/json, text/event-stream"
_MODERN = "2026-07-28"
_LIST_GROWTH_BUDGET_BYTES = 2500


def _modern_meta() -> dict[str, Any]:
    return {
        "io.modelcontextprotocol/protocolVersion": _MODERN,
        "io.modelcontextprotocol/clientCapabilities": {},
    }


def _tools_list_bytes(client: TestClient, mount: str) -> int:
    response = client.post(
        f"{mount}/",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/list",
            "params": {"_meta": _modern_meta()},
        },
        headers={
            "accept": _ACCEPT,
            "mcp-protocol-version": _MODERN,
            "mcp-method": "tools/list",
        },
    )
    assert response.status_code == 200, response.text
    return len(json.dumps(response.json()["result"], separators=(",", ":")).encode())


def _wire_output_schema(tool_name: str) -> dict[str, Any] | None:
    from server import _build_server  # noqa: PLC0415

    mcp, _, _ = _build_server("code")
    tools = asyncio.run(mcp.list_tools())
    by_name = {t.name: t for t in tools}
    tool = by_name[tool_name]
    mcp_tool = _CompactToolProxy(tool).to_mcp_tool()
    dumped = mcp_tool.model_dump(by_alias=True, exclude_none=True)
    return dumped.get("outputSchema")


@pytest.fixture(scope="module")
def code_client() -> TestClient:
    from server import _build_server  # noqa: PLC0415

    life_mcp, _, _ = _build_server("life")
    code_mcp, _, _ = _build_server("code")
    with TestClient(build_dual_endpoint_app(life_mcp, code_mcp)) as client:
        yield client


def test_allowlisted_tools_keep_output_schema() -> None:
    for name in OUTPUT_SCHEMA_ALLOWLIST:
        schema = _wire_output_schema(name)
        assert schema is not None, name
        assert schema == advertised_output_schema(name)


def test_non_allowlisted_tool_clears_output_schema() -> None:
    assert _wire_output_schema("manage") is None


def _life_bytes_without_allowlist(monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.setattr(
        "schema_compact.OUTPUT_SCHEMA_ALLOWLIST",
        frozenset(),
        raising=False,
    )
    from server import _build_server  # noqa: PLC0415

    life_mcp, _, _ = _build_server("life")
    code_mcp, _, _ = _build_server("code")
    with TestClient(build_dual_endpoint_app(life_mcp, code_mcp)) as client:
        return _tools_list_bytes(client, MCP_LIFE_PATH)


def test_life_tools_list_bytes_unchanged_by_allowlist(
    code_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    with_allowlist = _tools_list_bytes(code_client, MCP_LIFE_PATH)
    without_allowlist = _life_bytes_without_allowlist(monkeypatch)
    assert with_allowlist == without_allowlist


def test_code_tools_list_growth_within_budget(
    code_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    with_allowlist = _tools_list_bytes(code_client, MCP_CODE_PATH)
    monkeypatch.setattr("schema_compact.OUTPUT_SCHEMA_ALLOWLIST", frozenset())
    from server import _build_server  # noqa: PLC0415

    life_mcp, _, _ = _build_server("life")
    code_mcp, _, _ = _build_server("code")
    with TestClient(build_dual_endpoint_app(life_mcp, code_mcp)) as client:
        without_allowlist = _tools_list_bytes(client, MCP_CODE_PATH)
    delta = with_allowlist - without_allowlist
    assert delta < _LIST_GROWTH_BUDGET_BYTES


def _call_result_mcp(
    tool_name: str, arguments: dict[str, Any], *, monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    from server import _build_server  # noqa: PLC0415

    if tool_name == "fleet_liveness":
        import tools.fleet_liveness as fl  # noqa: PLC0415

        monkeypatch.setattr(
            fl,
            "_call_manage",
            lambda body, timeout: {"result": {"schema_version": 1, "services": []}},
        )
        monkeypatch.setattr(fl, "_extract_result", lambda raw: raw["result"])
    elif tool_name == "team_dispatch":
        from unittest.mock import AsyncMock

        import tools.frontier as frontier  # noqa: PLC0415

        monkeypatch.setattr(
            frontier,
            "_relay",
            AsyncMock(
                return_value={
                    "error": "validation",
                    "status": "failed",
                    "message": "synthetic registry refusal for structured-output test",
                }
            ),
        )

    mcp, _, _ = _build_server("code")

    async def _invoke() -> Any:
        return await mcp.call_tool(tool_name, arguments)

    return asyncio.run(_invoke())


def _result_payload(result: Any) -> tuple[str | None, dict[str, Any] | None]:
    structured: dict[str, Any] | None = None
    if hasattr(result, "structured_content"):
        structured = result.structured_content
    if hasattr(result, "model_dump"):
        dumped = result.model_dump(by_alias=True, exclude_none=True)
        if structured is None:
            structured = dumped.get("structuredContent") or dumped.get(
                "structured_content"
            )
        text_blocks = dumped.get("content") or []
        text = None
        if text_blocks and isinstance(text_blocks[0], dict):
            text = text_blocks[0].get("text")
        return text, structured
    if isinstance(result, dict):
        return json.dumps(result), result
    return str(result), None


def test_fleet_liveness_structured_content_and_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    schema = advertised_output_schema("fleet_liveness")
    assert schema is not None
    raw = _call_result_mcp("fleet_liveness", {}, monkeypatch=monkeypatch)
    text, structured = _result_payload(raw)
    assert structured is not None
    jsonschema.validate(instance=structured, schema=schema)
    assert text is not None
    assert json.loads(text) == structured


def test_team_dispatch_error_structured_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    schema = advertised_output_schema("team_dispatch")
    assert schema is not None
    raw = _call_result_mcp(
        "team_dispatch",
        {"op": "registry", "work_key_prefix": "todo:test"},
        monkeypatch=monkeypatch,
    )
    text, structured = _result_payload(raw)
    assert structured is not None
    jsonschema.validate(instance=structured, schema=schema)
    assert "error" in structured
    assert text is not None
    assert json.loads(text) == structured


def test_agent_bus_not_on_allowlist() -> None:
    assert "agent_bus" not in OUTPUT_SCHEMA_ALLOWLIST


def _assert_conforming(result: ToolResult, tool_name: str) -> str | None:
    schema = advertised_output_schema(tool_name)
    assert schema is not None
    assert result.structured_content is not None
    assert isinstance(result.structured_content, dict)
    jsonschema.validate(instance=result.structured_content, schema=schema)
    return _result_payload(result)[0]


def test_fleet_liveness_bad_argument_has_structured_error() -> None:
    from server import _build_server  # noqa: PLC0415

    mcp, _, _ = _build_server("code")
    result = asyncio.run(mcp.call_tool("fleet_liveness", {"services": "bad"}))
    assert isinstance(result, ToolResult)
    assert result.is_error is True
    text = _assert_conforming(result, "fleet_liveness")
    assert text is not None


_PREFIX_RUNTIME_WIRE_TEXT = "Error calling tool 'fleet_liveness': synthetic boom"
_PREFIX_TOOL_ERROR_WIRE_TEXT = "direct synthetic ToolError"
_MANAGE_RUNTIME_WIRE_TEXT = "Error calling tool 'manage': manage synthetic boom"


def _http_call_tool(
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    arguments: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from server import _build_server  # noqa: PLC0415

    life_mcp, _, _ = _build_server("life")
    code_mcp, _, _ = _build_server("code")
    with TestClient(build_dual_endpoint_app(life_mcp, code_mcp)) as client:
        response = client.post(
            f"{MCP_CODE_PATH}/",
            json={
                "jsonrpc": "2.0",
                "id": 42,
                "method": "tools/call",
                "params": {
                    "_meta": _modern_meta(),
                    "name": tool_name,
                    "arguments": arguments or {},
                },
            },
            headers={
                "accept": _ACCEPT,
                "mcp-protocol-version": _MODERN,
                "mcp-method": "tools/call",
                "mcp-name": tool_name,
            },
        )
    assert response.status_code == 200, response.text
    return response.json()["result"]


def test_http_fleet_liveness_runtime_error_has_structured_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import tools.fleet_liveness as fl  # noqa: PLC0415

    def _boom(*_a, **_k):
        raise RuntimeError("synthetic boom")

    monkeypatch.setattr(fl, "_call_manage", _boom)
    schema = advertised_output_schema("fleet_liveness")
    assert schema is not None
    result = _http_call_tool(monkeypatch, "fleet_liveness")
    assert result.get("isError") is True
    assert result["content"][0]["text"] == _PREFIX_RUNTIME_WIRE_TEXT
    structured = result.get("structuredContent")
    assert isinstance(structured, dict)
    jsonschema.validate(instance=structured, schema=schema)
    assert structured["status"] == "failed"
    assert structured["message"] == _PREFIX_RUNTIME_WIRE_TEXT


def test_http_fleet_liveness_tool_error_has_structured_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import tools.fleet_liveness as fl  # noqa: PLC0415

    def _raise_tool_error(*_a, **_k):
        raise ToolError("direct synthetic ToolError")

    monkeypatch.setattr(fl, "_call_manage", _raise_tool_error)
    schema = advertised_output_schema("fleet_liveness")
    assert schema is not None
    result = _http_call_tool(monkeypatch, "fleet_liveness")
    assert result.get("isError") is True
    assert result["content"][0]["text"] == _PREFIX_TOOL_ERROR_WIRE_TEXT
    structured = result.get("structuredContent")
    assert isinstance(structured, dict)
    jsonschema.validate(instance=structured, schema=schema)


def test_http_non_allowlisted_raise_unchanged_no_structured_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import tools.manage as manage_mod  # noqa: PLC0415

    def _boom(*_a, **_k):
        raise RuntimeError("manage synthetic boom")

    monkeypatch.setattr(manage_mod, "_call_manage", _boom)
    result = _http_call_tool(
        monkeypatch, "manage", {"action": "status", "service": "gateway"}
    )
    assert result.get("isError") is True
    assert result["content"][0]["text"] == _MANAGE_RUNTIME_WIRE_TEXT
    assert result.get("structuredContent") is None


def test_http_unknown_jsonrpc_method_stays_jsonrpc_error() -> None:
    from server import _build_server  # noqa: PLC0415

    life_mcp, _, _ = _build_server("life")
    code_mcp, _, _ = _build_server("code")
    with TestClient(build_dual_endpoint_app(life_mcp, code_mcp)) as client:
        response = client.post(
            f"{MCP_CODE_PATH}/",
            json={
                "jsonrpc": "2.0",
                "id": 7,
                "method": "not_a_real_method",
                "params": {"_meta": _modern_meta()},
            },
            headers={
                "accept": _ACCEPT,
                "mcp-protocol-version": _MODERN,
                "mcp-method": "not_a_real_method",
            },
        )
    payload = response.json()
    assert "error" in payload
    assert "result" not in payload


def test_multiblock_error_envelope_message_joins_text() -> None:
    original = ToolResult(
        content=[
            mt.TextContent(type="text", text="line-one"),
            mt.TextContent(type="text", text="line-two"),
        ],
        is_error=True,
    )
    conformed = conform_allowlisted_tool_result("fleet_liveness", original)
    assert conformed.structured_content is not None
    assert conformed.structured_content["message"] == "line-one\nline-two"


def test_non_json_text_gets_conforming_structured_envelope() -> None:
    original = ToolResult(
        content=[mt.TextContent(type="text", text="plain failure text")],
        is_error=True,
    )
    conformed = conform_allowlisted_tool_result("fleet_liveness", original)
    assert conformed.content == original.content
    assert _assert_conforming(conformed, "fleet_liveness") == "plain failure text"
    assert conformed.structured_content["message"] == "plain failure text"


def test_invalid_upstream_structured_is_wrapped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _validate(tool: str, payload: dict[str, Any]) -> bool:
        return payload.get("status") == "failed"

    monkeypatch.setattr(
        "structured_output_emit.validates_allowlisted_structured",
        _validate,
    )
    original = ToolResult(
        content=[mt.TextContent(type="text", text='{"schema_version":1}')],
        structured_content={"schema_version": 1},
    )
    conformed = conform_allowlisted_tool_result("fleet_liveness", original)
    assert conformed.content == original.content
    assert conformed.structured_content["status"] == "failed"
    assert conformed.structured_content["message"] == '{"schema_version":1}'


def test_http_tools_call_wire_has_structured_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import tools.fleet_liveness as fl  # noqa: PLC0415

    monkeypatch.setattr(
        fl,
        "_call_manage",
        lambda body, timeout: {"result": {"schema_version": 1}},
    )
    monkeypatch.setattr(fl, "_extract_result", lambda raw: raw["result"])
    from server import _build_server  # noqa: PLC0415

    life_mcp, _, _ = _build_server("life")
    code_mcp, _, _ = _build_server("code")
    with TestClient(build_dual_endpoint_app(life_mcp, code_mcp)) as client:
        response = client.post(
            f"{MCP_CODE_PATH}/",
            json={
                "jsonrpc": "2.0",
                "id": 9,
                "method": "tools/call",
                "params": {
                    "_meta": _modern_meta(),
                    "name": "fleet_liveness",
                    "arguments": {},
                },
            },
            headers={
                "accept": _ACCEPT,
                "mcp-protocol-version": _MODERN,
                "mcp-method": "tools/call",
                "mcp-name": "fleet_liveness",
            },
        )
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert isinstance(result.get("structuredContent"), dict)
    assert result.get("isError") in (False, None)


def _assert_http_structured(
    result: dict[str, Any],
    tool_name: str,
    *,
    is_error: bool,
) -> str:
    schema = advertised_output_schema(tool_name)
    assert schema is not None
    assert result.get("isError") is is_error
    structured = result.get("structuredContent")
    assert isinstance(structured, dict)
    jsonschema.validate(instance=structured, schema=schema)
    text = result["content"][0]["text"]
    return text


# --- cortex_read ---


def test_http_cortex_read_success_has_structured_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with patch("tools._cortex_read.cx", return_value={"entity_id": "todo:test"}):
        result = _http_call_tool(
            monkeypatch,
            "cortex_read",
            {"tool": "entity_get", "arguments": '{"entity_id": "todo:test"}'},
        )
    text = _assert_http_structured(result, "cortex_read", is_error=False)
    assert json.loads(text) == result["structuredContent"]


def test_http_cortex_read_bad_op_has_structured_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _http_call_tool(
        monkeypatch,
        "cortex_read",
        {"tool": "entity_create", "arguments": '{"entity_id": "x:y"}'},
    )
    text = _assert_http_structured(result, "cortex_read", is_error=False)
    assert "not_a_read_op" in text or "not a read-only" in text.lower()


def test_http_cortex_read_runtime_error_has_structured_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom(*_a, **_k):
        raise RuntimeError("cortex synthetic boom")

    monkeypatch.setattr("tools._cortex_read.toolprogress_begin", _boom)
    result = _http_call_tool(
        monkeypatch,
        "cortex_read",
        {"tool": "entity_get", "arguments": '{"entity_id": "todo:test"}'},
    )
    _assert_http_structured(result, "cortex_read", is_error=True)


# --- agent_bus_read ---


def test_http_agent_bus_read_success_has_structured_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import tools._agent_bus_read as agent_bus_read_mod  # noqa: PLC0415

    payload = {"thread": "1", "state": "none", "current": None}

    def _lane_ok(*, thread: str, **_k: Any) -> dict[str, Any]:
        _ = thread
        return payload

    monkeypatch.setitem(
        agent_bus_read_mod.AGENT_BUS_READ_OPS, "lane_current", _lane_ok
    )
    result = _http_call_tool(
        monkeypatch,
        "agent_bus_read",
        {"tool": "lane_current", "arguments": '{"thread": "1"}'},
    )
    text = _assert_http_structured(result, "agent_bus_read", is_error=False)
    assert json.loads(text) == result["structuredContent"]


def test_http_agent_bus_read_bad_op_has_structured_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _http_call_tool(
        monkeypatch,
        "agent_bus_read",
        {"tool": "post", "arguments": "{}"},
    )
    _assert_http_structured(result, "agent_bus_read", is_error=False)


def test_http_agent_bus_read_runtime_error_has_structured_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import tools._agent_bus_read as agent_bus_read_mod  # noqa: PLC0415

    def _lane_boom(*, thread: str, **_k: Any) -> dict[str, Any]:
        _ = thread
        raise RuntimeError("agent_bus_read synthetic boom")

    monkeypatch.setitem(
        agent_bus_read_mod.AGENT_BUS_READ_OPS, "lane_current", _lane_boom
    )
    result = _http_call_tool(
        monkeypatch,
        "agent_bus_read",
        {"tool": "lane_current", "arguments": '{"thread": "1"}'},
    )
    _assert_http_structured(result, "agent_bus_read", is_error=True)


# --- fs_read ---


def test_http_fs_read_success_has_structured_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "tools._fs_read.fs_impl",
        lambda **_k: {"status": "ok", "entries": []},
    )
    result = _http_call_tool(
        monkeypatch,
        "fs_read",
        {
            "op": "list",
            "sandbox": "cortex",
            "path": "notes/",
        },
    )
    text = _assert_http_structured(result, "fs_read", is_error=False)
    assert json.loads(text) == result["structuredContent"]


def test_http_fs_read_bad_op_has_structured_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _http_call_tool(
        monkeypatch,
        "fs_read",
        {"op": "write", "sandbox": "cortex", "path": "x"},
    )
    _assert_http_structured(result, "fs_read", is_error=False)


def test_http_fs_read_runtime_error_has_structured_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom(**_k):
        raise RuntimeError("fs_read synthetic boom")

    monkeypatch.setattr("tools._fs_read.fs_impl", _boom)
    result = _http_call_tool(
        monkeypatch,
        "fs_read",
        {"op": "list", "sandbox": "cortex", "path": "notes/"},
    )
    _assert_http_structured(result, "fs_read", is_error=False)


# --- rag ---


def test_http_rag_success_has_structured_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _http_call_tool(
        monkeypatch,
        "rag",
        {"op": "list_mapped", "arguments": "{}"},
    )
    text = _assert_http_structured(result, "rag", is_error=False)
    assert json.loads(text) == result["structuredContent"]


def test_http_rag_bad_op_has_structured_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _http_call_tool(
        monkeypatch,
        "rag",
        {"op": "not_a_rag_op", "arguments": "{}"},
    )
    _assert_http_structured(result, "rag", is_error=False)


def test_http_rag_runtime_error_has_structured_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom():
        raise RuntimeError("rag synthetic boom")

    monkeypatch.setattr("tools.rag.list_mapped_entries", _boom)
    result = _http_call_tool(
        monkeypatch,
        "rag",
        {"op": "list_mapped", "arguments": "{}"},
    )
    text = _assert_http_structured(result, "rag", is_error=False)
    assert "rag synthetic boom" in text


# --- observability ---


def test_http_observability_success_has_structured_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "tools.events._query_event_service",
        lambda operation, params=None, target="ulg": {"members": []},
    )
    result = _http_call_tool(
        monkeypatch,
        "observability",
        {"operation": "operations"},
    )
    text = _assert_http_structured(result, "observability", is_error=False)
    assert json.loads(text) == result["structuredContent"]


def test_http_observability_bad_target_has_structured_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _http_call_tool(
        monkeypatch,
        "observability",
        {"operation": "operations", "target": "not_a_target"},
    )
    _assert_http_structured(result, "observability", is_error=False)


def test_http_observability_runtime_error_has_structured_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom(*_a, **_k):
        raise RuntimeError("observability synthetic boom")

    monkeypatch.setattr("tools.events._query_event_service", _boom)
    result = _http_call_tool(
        monkeypatch,
        "observability",
        {"operation": "operations"},
    )
    _assert_http_structured(result, "observability", is_error=True)


# --- grok_routing_read ---


def test_http_grok_routing_read_success_has_structured_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {"ok": True, "default_window": ":8"}
    monkeypatch.setattr(
        "tools.grok_routing_read.fetch_grok_routing_read",
        lambda **_: payload,
    )
    result = _http_call_tool(monkeypatch, "grok_routing_read")
    text = _assert_http_structured(result, "grok_routing_read", is_error=False)
    assert json.loads(text) == result["structuredContent"]


def test_http_grok_routing_read_bad_argument_has_structured_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _http_call_tool(
        monkeypatch, "grok_routing_read", {"unexpected": 1}
    )
    _assert_http_structured(result, "grok_routing_read", is_error=True)


def test_http_grok_routing_read_runtime_error_has_structured_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom(**_k):
        raise RuntimeError("grok_routing_read synthetic boom")

    monkeypatch.setattr(
        "tools.grok_routing_read.fetch_grok_routing_read",
        _boom,
    )
    result = _http_call_tool(monkeypatch, "grok_routing_read")
    _assert_http_structured(result, "grok_routing_read", is_error=True)
