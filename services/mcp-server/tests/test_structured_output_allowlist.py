"""SEP-2106 outputSchema allowlist and structuredContent on tools/call."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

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
from schema_compact import (  # noqa: E402
    OUTPUT_SCHEMA_ALLOWLIST,
    _CompactToolProxy,
    advertised_output_schema,
)

pytestmark = pytest.mark.offline

_ACCEPT = "application/json, text/event-stream"
_MODERN = "2026-07-28"
_LIST_GROWTH_BUDGET_BYTES = 2048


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


def test_tools_list_growth_within_budget(code_client: TestClient) -> None:
    life_bytes = _tools_list_bytes(code_client, MCP_LIFE_PATH)
    code_bytes = _tools_list_bytes(code_client, MCP_CODE_PATH)
    assert life_bytes < 12_000
    assert code_bytes < 95_000
    allowlist_bytes = sum(
        len(json.dumps(advertised_output_schema(n), separators=(",", ":")).encode())
        for n in OUTPUT_SCHEMA_ALLOWLIST
    )
    assert allowlist_bytes < _LIST_GROWTH_BUDGET_BYTES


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
            structured = dumped.get("structuredContent") or dumped.get("structured_content")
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
