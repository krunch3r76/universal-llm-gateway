"""D-P0 protocol-era middleware on both MCP mounts.

Header-absent requests pass through. An explicit header outside the common
set is -32022 from the SDK helper, before the modern classifier.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

MCP_SERVER_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MCP_SERVER_DIR))
os.environ.setdefault("MCP_AUTH_TOKEN", "test-noop")
os.environ.setdefault("MCP_OAUTH_DISABLED", "1")

import pytest  # noqa: E402
from dual_endpoint_http import (  # noqa: E402
    COMMON_PROTOCOL_VERSIONS,
    ProtocolEraMiddleware,
    _replay_then_delegate,
    build_dual_endpoint_app,
)
from starlette.applications import Starlette  # noqa: E402
from starlette.routing import Mount  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

_COMMON = ["2025-11-25", "2026-07-28"]


class _Inner:
    """ASGI app that records whether it was called."""

    def __init__(self) -> None:
        self.calls = 0
        self.last_body = b""

    async def __call__(self, scope, receive, send) -> None:
        self.calls += 1
        if scope["type"] == "http":
            chunks: list[bytes] = []
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    return
                if message["type"] == "http.request":
                    if message.get("body"):
                        chunks.append(message["body"])
                    if not message.get("more_body", False):
                        break
            self.last_body = b"".join(chunks)
        body = b'{"ok":true}'
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})


def _client(inner: _Inner) -> TestClient:
    app = Starlette(routes=[Mount("/mcp/code", app=ProtocolEraMiddleware(inner))])
    return TestClient(app)


def _post(client: TestClient, headers: dict[str, str] | None, body: dict | str):
    raw = body if isinstance(body, str) else json.dumps(body)
    return client.post(
        "/mcp/code/",
        content=raw,
        headers={"content-type": "application/json", **(headers or {})},
    )


def test_common_set_is_the_bound_pair() -> None:
    assert COMMON_PROTOCOL_VERSIONS == ("2025-11-25", "2026-07-28")


@pytest.mark.asyncio
async def test_replay_then_delegate_second_call_reaches_original_disconnect() -> None:
    disconnect = {"type": "http.disconnect"}
    call_count = 0

    async def original_receive() -> dict:
        nonlocal call_count
        call_count += 1
        return disconnect

    replay = _replay_then_delegate(b'{"x":1}', original_receive)
    first = await replay()
    assert first == {"type": "http.request", "body": b'{"x":1}', "more_body": False}
    second = await replay()
    assert second == disconnect
    assert call_count == 1


def test_header_absent_passes_through() -> None:
    inner = _Inner()
    response = _post(
        _client(inner), None, {"jsonrpc": "2.0", "id": 1, "method": "initialize"}
    )
    assert response.status_code == 200
    assert inner.calls == 1


def test_common_headers_pass_through() -> None:
    for version in _COMMON:
        inner = _Inner()
        response = _post(
            _client(inner),
            {"mcp-protocol-version": version},
            {"jsonrpc": "2.0", "id": 1, "method": "initialize"},
        )
        assert response.status_code == 200
        assert inner.calls == 1


def test_explicit_old_header_is_32022_and_does_not_reach_inner() -> None:
    inner = _Inner()
    response = _post(
        _client(inner),
        {"mcp-protocol-version": "2024-11-05"},
        {
            "jsonrpc": "2.0",
            "id": 9,
            "method": "initialize",
            "params": {"protocolVersion": "2024-11-05"},
        },
    )
    assert response.status_code == 400
    assert inner.calls == 0
    payload = response.json()
    assert payload["id"] == 9
    assert payload["error"]["code"] == -32022
    assert payload["error"]["message"] == "Unsupported protocol version"
    assert payload["error"]["data"]["requested"] == "2024-11-05"
    assert payload["error"]["data"]["supported"] == _COMMON


def test_bogus_header_is_32022_not_inner() -> None:
    inner = _Inner()
    response = _post(
        _client(inner),
        {"mcp-protocol-version": "1999-01-01"},
        "not-json",
    )
    assert response.status_code == 400
    assert inner.calls == 0
    payload = response.json()
    assert payload["id"] is None
    assert payload["error"]["code"] == -32022
    assert payload["error"]["data"]["supported"] == _COMMON
    assert payload["error"]["data"]["requested"] == "1999-01-01"


def test_duplicate_protocol_header_passes_through() -> None:
    inner = _Inner()
    client = _client(inner)
    response = client.post(
        "/mcp/code/",
        content="{}",
        headers=[
            ("content-type", "application/json"),
            ("mcp-protocol-version", "2024-11-05"),
            ("mcp-protocol-version", "2025-11-25"),
        ],
    )
    assert response.status_code == 200
    assert inner.calls == 1


def test_headerless_initialize_legacy_proposal_rewritten_to_retained() -> None:
    inner = _Inner()
    body = {
        "jsonrpc": "2.0",
        "id": 3,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "t", "version": "1"},
        },
    }
    response = _post(_client(inner), None, body)
    assert response.status_code == 200
    assert inner.calls == 1
    replayed = json.loads(inner.last_body)
    assert replayed["params"]["protocolVersion"] == "2025-11-25"


def test_both_mounts_wrap_era_middleware_without_fastmcp_version_kwarg() -> None:
    seen: dict[str, dict] = {}

    class _FakeMcp:
        def __init__(self, name: str) -> None:
            self.name = name

        def http_app(self, **kwargs):
            seen[self.name] = kwargs
            return Starlette()

    app = build_dual_endpoint_app(_FakeMcp("life"), _FakeMcp("code"))
    mounts = [route for route in app.routes if isinstance(route, Mount)]
    assert [mount.path for mount in mounts] == ["/mcp/life", "/mcp/code"]
    assert all(isinstance(mount.app, ProtocolEraMiddleware) for mount in mounts)
    for kwargs in seen.values():
        assert kwargs["transport"] == "streamable-http"
        assert kwargs["stateless_http"] is True
        assert kwargs["path"] == "/"
        assert "supported_versions" not in kwargs
        assert "protocol_version" not in kwargs
