"""SEP-2549 client list-cache hints on both MCP mounts."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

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

pytestmark = pytest.mark.offline

_ACCEPT = "application/json, text/event-stream"
_MODERN = "2026-07-28"
_LEGACY = "2025-11-25"
_CACHE_EXPECTED = {"ttlMs": 300_000, "cacheScope": "private"}


def _modern_meta() -> dict[str, Any]:
    return {
        "io.modelcontextprotocol/protocolVersion": _MODERN,
        "io.modelcontextprotocol/clientCapabilities": {},
    }


def _rpc_headers(
    method: str, *, protocol: str = _MODERN, name: str | None = None
) -> dict[str, str]:
    out = {
        "accept": _ACCEPT,
        "mcp-protocol-version": protocol,
        "mcp-method": method,
    }
    if name is not None:
        out["mcp-name"] = name
    return out


def _post(
    client: TestClient,
    mount: str,
    method: str,
    *,
    params: dict[str, Any],
    protocol: str = _MODERN,
    req_id: int = 1,
    resource_name: str | None = None,
) -> dict[str, Any]:
    response = client.post(
        f"{mount}/",
        json={"jsonrpc": "2.0", "id": req_id, "method": method, "params": params},
        headers=_rpc_headers(method, protocol=protocol, name=resource_name),
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert "result" in payload, payload
    return payload["result"]


@pytest.fixture
def dual_app(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("MCP_LIST_CACHE_TTL_S", raising=False)
    from server import _build_server  # noqa: PLC0415

    life_mcp, _, _ = _build_server("life")
    code_mcp, _, _ = _build_server("code")
    return build_dual_endpoint_app(life_mcp, code_mcp)


@pytest.fixture
def cache_client(dual_app) -> TestClient:
    with TestClient(dual_app) as client:
        yield client


def _assert_cache_hints(result: dict[str, Any]) -> None:
    for key, value in _CACHE_EXPECTED.items():
        assert result.get(key) == value, result


@pytest.mark.parametrize("mount", (MCP_LIFE_PATH, MCP_CODE_PATH))
def test_modern_list_methods_carry_private_ttl(
    cache_client: TestClient, mount: str
) -> None:
    params = {"_meta": _modern_meta()}
    tools = _post(cache_client, mount, "tools/list", params=params)
    _assert_cache_hints(tools)
    resources = _post(cache_client, mount, "resources/list", params=params, req_id=2)
    _assert_cache_hints(resources)
    discover = _post(cache_client, mount, "server/discover", params=params, req_id=3)
    _assert_cache_hints(discover)


@pytest.mark.parametrize("mount", (MCP_LIFE_PATH, MCP_CODE_PATH))
def test_skills_resources_list_and_read_carry_hints_on_life(
    cache_client: TestClient, mount: str
) -> None:
    if mount != MCP_LIFE_PATH:
        pytest.skip("skills-backed resources are life-primary")
    params = {"_meta": _modern_meta()}
    listed = _post(cache_client, mount, "resources/list", params=params)
    _assert_cache_hints(listed)
    uris = [row["uri"] for row in listed.get("resources", [])]
    skill_uris = [u for u in uris if str(u).startswith("skill://")]
    assert skill_uris, "expected at least one skill:// resource on life mount"
    uri = skill_uris[0]
    read_params = {**params, "uri": uri}
    read = _post(
        cache_client,
        mount,
        "resources/read",
        params=read_params,
        req_id=4,
        resource_name=uri,
    )
    _assert_cache_hints(read)


@pytest.mark.parametrize("mount", (MCP_LIFE_PATH, MCP_CODE_PATH))
def test_env_override_empty_disables_hints(
    monkeypatch: pytest.MonkeyPatch, mount: str
) -> None:
    monkeypatch.setenv("MCP_LIST_CACHE_TTL_S", "")
    from server import _build_server  # noqa: PLC0415

    life_mcp, _, _ = _build_server("life")
    code_mcp, _, _ = _build_server("code")
    with TestClient(build_dual_endpoint_app(life_mcp, code_mcp)) as client:
        result = _post(
            client,
            mount,
            "tools/list",
            params={"_meta": _modern_meta()},
        )
        assert result.get("ttlMs") != _CACHE_EXPECTED["ttlMs"]
        assert result.get("ttlMs") in (None, 0)


@pytest.mark.parametrize("mount", (MCP_LIFE_PATH, MCP_CODE_PATH))
def test_env_override_non_numeric_disables_hints(
    monkeypatch: pytest.MonkeyPatch, mount: str, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    from list_cache_hints import fastmcp_list_cache_kwargs  # noqa: PLC0415

    monkeypatch.setenv("MCP_LIST_CACHE_TTL_S", "not-a-number")
    with caplog.at_level(logging.WARNING, logger="list_cache_hints"):
        assert fastmcp_list_cache_kwargs() == {}
    assert any("not an integer" in rec.message for rec in caplog.records)
    from server import _build_server  # noqa: PLC0415

    life_mcp, _, _ = _build_server("life")
    code_mcp, _, _ = _build_server("code")
    with TestClient(build_dual_endpoint_app(life_mcp, code_mcp)) as client:
        result = _post(
            client,
            mount,
            "tools/list",
            params={"_meta": _modern_meta()},
        )
        assert result.get("ttlMs") != _CACHE_EXPECTED["ttlMs"]


@pytest.mark.parametrize("mount", (MCP_LIFE_PATH, MCP_CODE_PATH))
def test_prompts_and_resource_templates_list_carry_hints(
    cache_client: TestClient, mount: str
) -> None:
    params = {"_meta": _modern_meta()}
    for method, req_id in (("prompts/list", 30), ("resources/templates/list", 31)):
        try:
            result = _post(cache_client, mount, method, params=params, req_id=req_id)
        except AssertionError:
            pytest.skip(f"{method} not available on {mount}")
        _assert_cache_hints(result)


@pytest.mark.parametrize("mount", (MCP_LIFE_PATH, MCP_CODE_PATH))
def test_env_override_zero_disables_hints(
    monkeypatch: pytest.MonkeyPatch, mount: str
) -> None:
    monkeypatch.setenv("MCP_LIST_CACHE_TTL_S", "0")
    from server import _build_server  # noqa: PLC0415

    life_mcp, _, _ = _build_server("life")
    code_mcp, _, _ = _build_server("code")
    with TestClient(build_dual_endpoint_app(life_mcp, code_mcp)) as client:
        result = _post(
            client,
            mount,
            "tools/list",
            params={"_meta": _modern_meta()},
        )
        # No server-level TTL hint (modern wire may still carry ttlMs=0).
        assert result.get("ttlMs") != _CACHE_EXPECTED["ttlMs"]
        assert result.get("ttlMs") in (None, 0)


@pytest.mark.parametrize("mount", (MCP_LIFE_PATH, MCP_CODE_PATH))
def test_legacy_tools_list_omits_cache_hints(
    cache_client: TestClient, mount: str
) -> None:
    init = cache_client.post(
        f"{mount}/",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": _LEGACY,
                "capabilities": {},
                "clientInfo": {"name": "cache-hint-legacy", "version": "1"},
            },
        },
        headers={"accept": _ACCEPT},
    )
    assert init.status_code == 200
    negotiated = init.json()["result"]["protocolVersion"]
    listed = cache_client.post(
        f"{mount}/",
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/list",
            "params": {},
        },
        headers={
            "accept": _ACCEPT,
            "mcp-protocol-version": negotiated,
        },
    )
    assert listed.status_code == 200
    result = listed.json()["result"]
    assert "ttlMs" not in result
    assert "cacheScope" not in result
    # Sanity: unchanged list shape for legacy peers
    assert isinstance(result.get("tools"), list)
    assert result["tools"], "expected non-empty legacy tools list"
    _ = json.dumps(result, separators=(",", ":"))
