"""Protocol-era negotiation against production ``build_dual_endpoint_app`` + ``_build_server``.

In-process TestClient exercises both mounts with real FastMCP 4.2.4 instances.
``FASTMCP_JSON_RESPONSE=1`` is set only for the harness so POST bodies complete
without blocking on SSE; production ``build_dual_endpoint_app`` is unchanged.
"""

from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from mcp_types.version import HANDSHAKE_PROTOCOL_VERSIONS
from starlette.testclient import TestClient

if TYPE_CHECKING:
    from fastmcp import FastMCP

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
MCP_SERVER_DIR = REPO_ROOT / "services" / "mcp-server"
sys.path.insert(0, str(MCP_SERVER_DIR))
sys.path.insert(0, str(REPO_ROOT / "libs"))
sys.path.insert(0, str(REPO_ROOT / "services" / "universal-stargate"))

os.environ.setdefault("MCP_AUTH_TOKEN", "test-noop")
os.environ.setdefault("MCP_OAUTH_DISABLED", "1")
os.environ["FASTMCP_JSON_RESPONSE"] = "1"

from dual_endpoint_http import (  # noqa: E402
    COMMON_PROTOCOL_VERSIONS,
    MCP_CODE_PATH,
    MCP_LIFE_PATH,
    build_dual_endpoint_app,
)
from endpoint_surface import Surface, derive_surface_primary_tools  # noqa: E402

_ACCEPT = "application/json, text/event-stream"
_INIT_CAPABILITIES: dict[str, Any] = {}
_CLIENT_INFO = {"name": "protocol-era-real-app", "version": "1"}

_HEADERLESS_MATRIX: tuple[tuple[str, str], ...] = (
    ("2025-11-25", "2025-11-25"),
    ("2026-07-28", "2025-11-25"),
    ("2024-11-05", "2025-11-25"),
    ("2025-03-26", "2025-11-25"),
    ("2025-06-18", "2025-11-25"),
)

_UNSUPPORTED_HEADERS = ("2024-11-05", "1999-01-01")
_MOUNTS = (MCP_LIFE_PATH, MCP_CODE_PATH)


def _negotiated_protocol_version(response) -> str:
    header = response.headers.get("mcp-protocol-version")
    if header:
        return header.strip()
    payload = response.json()
    return payload["result"]["protocolVersion"]


def _initialize_body(protocol_version: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": protocol_version,
            "capabilities": _INIT_CAPABILITIES,
            "clientInfo": _CLIENT_INFO,
        },
    }


@pytest.fixture(scope="module")
def dual_real_app() -> tuple[Any, FastMCP, FastMCP]:
    """Production factory pair wrapped in ``build_dual_endpoint_app``."""
    from server import _build_server  # noqa: PLC0415

    life_mcp, _, _ = _build_server("life")
    code_mcp, _, _ = _build_server("code")
    app = build_dual_endpoint_app(life_mcp, code_mcp)
    return app, life_mcp, code_mcp


@pytest.fixture(scope="module")
def client(dual_real_app) -> Iterator[TestClient]:
    app, _, _ = dual_real_app
    with TestClient(app) as test_client:
        yield test_client


def _expected_tool_names(mcp: FastMCP) -> set[str]:
    tools = asyncio.run(mcp.list_tools())
    return {t.name for t in tools}


@pytest.mark.parametrize("mount", _MOUNTS)
@pytest.mark.parametrize("body_version,expected_version", _HEADERLESS_MATRIX)
def test_headerless_initialize_negotiation_matrix(
    client: TestClient,
    mount: str,
    body_version: str,
    expected_version: str,
) -> None:
    init = client.post(
        f"{mount}/",
        json=_initialize_body(body_version),
        headers={"accept": _ACCEPT},
    )
    assert init.status_code == 200
    negotiated = _negotiated_protocol_version(init)
    assert negotiated == expected_version

    listed = client.post(
        f"{mount}/",
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        headers={"accept": _ACCEPT, "mcp-protocol-version": negotiated},
    )
    assert listed.status_code == 200
    assert "result" in listed.json()


@pytest.mark.parametrize("mount", _MOUNTS)
@pytest.mark.parametrize("header_version", _UNSUPPORTED_HEADERS)
def test_explicit_unsupported_header_is_32022(
    client: TestClient,
    mount: str,
    header_version: str,
) -> None:
    response = client.post(
        f"{mount}/",
        json=_initialize_body("2025-11-25"),
        headers={"accept": _ACCEPT, "mcp-protocol-version": header_version},
    )
    assert response.status_code == 400
    payload = response.json()
    assert payload["error"]["code"] == -32022
    assert payload["error"]["data"]["supported"] == list(COMMON_PROTOCOL_VERSIONS)


@pytest.mark.parametrize("mount", _MOUNTS)
def test_modern_header_on_non_initialize_not_32022(client: TestClient, mount: str) -> None:
    response = client.post(
        f"{mount}/",
        json={"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
        headers={"accept": _ACCEPT, "mcp-protocol-version": "2026-07-28"},
    )
    err = (response.json().get("error") or {}).get("code")
    assert err != -32022
    assert response.headers.get("mcp-session-id") in (None, "")


@pytest.mark.parametrize("mount", _MOUNTS)
def test_headerless_tools_list_not_middleware_32022(client: TestClient, mount: str) -> None:
    response = client.post(
        f"{mount}/",
        json={"jsonrpc": "2.0", "id": 4, "method": "tools/list", "params": {}},
        headers={"accept": _ACCEPT},
    )
    assert (response.json().get("error") or {}).get("code") != -32022
    assert response.status_code == 200


@pytest.mark.parametrize(
    ("mount", "surface", "mcp_attr"),
    (
        (MCP_LIFE_PATH, "life", "life_mcp"),
        (MCP_CODE_PATH, "code", "code_mcp"),
    ),
)
def test_tools_list_matches_surface_primary_inventory(
    client: TestClient,
    dual_real_app,
    mount: str,
    surface: Surface,
    mcp_attr: str,
) -> None:
    _, life_mcp, code_mcp = dual_real_app
    mcp = life_mcp if mcp_attr == "life_mcp" else code_mcp
    expected = _expected_tool_names(mcp)
    assert expected == derive_surface_primary_tools(surface)

    init = client.post(
        f"{mount}/",
        json=_initialize_body("2025-11-25"),
        headers={"accept": _ACCEPT},
    )
    negotiated = _negotiated_protocol_version(init)
    listed = client.post(
        f"{mount}/",
        json={"jsonrpc": "2.0", "id": 5, "method": "tools/list", "params": {}},
        headers={"accept": _ACCEPT, "mcp-protocol-version": negotiated},
    )
    names = {row["name"] for row in listed.json()["result"]["tools"]}
    assert names == expected


def test_dual_app_lifespan_and_coherence_already_ran(dual_real_app) -> None:
    """``_build_server`` runs ``run_startup_tool_coherence_checks``; lifespan is live in ``client``."""
    app, _, _ = dual_real_app
    assert app.router.lifespan_context is not None
    assert HANDSHAKE_PROTOCOL_VERSIONS == (
        "2024-11-05",
        "2025-03-26",
        "2025-06-18",
        "2025-11-25",
    )
