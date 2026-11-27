"""Real dual app on default streamable-HTTP transport (no ``FASTMCP_JSON_RESPONSE``).

``test_protocol_era_real_app`` forces JSON responses for the handshake matrix;
that harness cannot catch SSE disconnect spin when body replay never delegates
to ``http.disconnect``. This module keeps production transport defaults.
"""

from __future__ import annotations

import concurrent.futures
import os
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
MCP_SERVER_DIR = REPO_ROOT / "services" / "mcp-server"
sys.path.insert(0, str(MCP_SERVER_DIR))
sys.path.insert(0, str(REPO_ROOT / "libs"))
sys.path.insert(0, str(REPO_ROOT / "services" / "universal-stargate"))

os.environ.setdefault("MCP_AUTH_TOKEN", "test-noop")
os.environ.setdefault("MCP_OAUTH_DISABLED", "1")

from dual_endpoint_http import MCP_CODE_PATH, build_dual_endpoint_app  # noqa: E402

_ACCEPT = "application/json, text/event-stream"
_CLIENT_INFO = {"name": "default-transport-disconnect", "version": "1"}


def _initialize_body(protocol_version: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": protocol_version,
            "capabilities": {},
            "clientInfo": _CLIENT_INFO,
        },
    }


@pytest.fixture(scope="module")
def dual_real_app() -> Any:
    import fastmcp

    prior_env = os.environ.pop("FASTMCP_JSON_RESPONSE", None)
    prior_setting = fastmcp.settings.json_response
    fastmcp.settings.json_response = False
    try:
        from server import _build_server  # noqa: PLC0415

        life_mcp, _, _ = _build_server("life")
        code_mcp, _, _ = _build_server("code")
        yield build_dual_endpoint_app(life_mcp, code_mcp)
    finally:
        fastmcp.settings.json_response = prior_setting
        if prior_env is not None:
            os.environ["FASTMCP_JSON_RESPONSE"] = prior_env


def _headerless_rewritten_initialize(app: Any) -> tuple[int, str]:
    # Do not mutate env at import time — ``test_protocol_era_real_app`` sets JSON mode.
    os.environ.pop("FASTMCP_JSON_RESPONSE", None)
    with TestClient(app) as client:
        response = client.post(
            f"{MCP_CODE_PATH}/",
            json=_initialize_body("2025-06-18"),
            headers={"accept": _ACCEPT},
        )
        return response.status_code, response.headers.get("content-type", "")


def test_headerless_rewritten_initialize_completes_on_default_streamable_transport(
    dual_real_app: Any,
) -> None:
    """Body replay on the real mount must reach ``http.disconnect``, not spin."""
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(_headerless_rewritten_initialize, dual_real_app)
        try:
            status, content_type = future.result(timeout=15)
        except concurrent.futures.TimeoutError:
            pytest.fail(
                "POST hung — likely infinite http.request replay after "
                "ProtocolEraMiddleware drained the headerless initialize body"
            )
    assert status == 200
    assert "text/event-stream" in content_type