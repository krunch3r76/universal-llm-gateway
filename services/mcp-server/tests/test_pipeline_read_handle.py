"""MCP pipeline op=read — Stargate job handle GET relay."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import httpx
import pytest
from fastmcp import Client, FastMCP
from tools.pipeline import _pipeline_read_handle, register_pipeline_tools

pytestmark = pytest.mark.offline

_HANDLE = "01234567-0123-4012-8012-0123456789ab"


def _ctx(response: MagicMock) -> MagicMock:
    client = MagicMock()
    client.get.return_value = response
    client.__enter__ = MagicMock(return_value=client)
    client.__exit__ = MagicMock(return_value=False)
    return client


@pytest.mark.asyncio
async def test_schema_includes_read() -> None:
    mcp = FastMCP("read-schema")
    with patch("tools.pipeline._refresh_pipeline_timeouts"):
        register_pipeline_tools(mcp)
    response = MagicMock()
    response.status_code = 200
    response.json.return_value = {"handle": _HANDLE, "kind": "jobs", "state": "running"}
    with patch("tools.pipeline.make_sync_client", return_value=_ctx(response)):
        async with Client(mcp) as client:
            result = await client.call_tool(
                "pipeline",
                {"op": "read", "handle": _HANDLE},
            )
    assert result.structured_content["handle"] == _HANDLE


def test_read_dispatches_get() -> None:
    body = {"handle": _HANDLE, "kind": "pipeline_async", "state": "completed"}
    response = MagicMock()
    response.status_code = 200
    response.json.return_value = body
    with patch("tools.pipeline.make_sync_client", return_value=_ctx(response)) as made:
        out = _pipeline_read_handle(_HANDLE)
    assert out == body
    made.return_value.get.assert_called_once()
    path = made.return_value.get.call_args.args[0]
    assert path == f"/api/v1/capabilities/handles/{_HANDLE}"


def test_dot_segment_handles_stay_on_handles_route(monkeypatch) -> None:
    monkeypatch.setattr("tools.pipeline.STARGATE_URL", "http://stargate.test")
    seen: list[httpx.URL] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        return httpx.Response(404, json={"error": {"code": "missing"}})

    def fake_make_sync_client(base_url: str, timeout: float) -> httpx.Client:
        return httpx.Client(
            base_url=base_url,
            transport=httpx.MockTransport(handler),
        )

    expected = {
        ".": "/api/v1/capabilities/handles/%2E",
        "..": "/api/v1/capabilities/handles/%2E%2E",
    }
    with patch(
        "tools.pipeline.make_sync_client", side_effect=fake_make_sync_client
    ):
        for handle, want_path in expected.items():
            seen.clear()
            _pipeline_read_handle(handle)
            assert len(seen) == 1
            raw_path = seen[0].raw_path.decode()
            assert raw_path == want_path
            assert raw_path.startswith("/api/v1/capabilities/handles/")
            assert raw_path != "/api/v1/capabilities"
            assert raw_path != "/api/v1/capabilities/handles"


def test_handle_path_encoded() -> None:
    response = MagicMock()
    response.status_code = 422
    response.json.return_value = {
        "error": {"code": "handle_invalid", "message": "bad"},
    }
    with patch("tools.pipeline.make_sync_client", return_value=_ctx(response)) as made:
        _pipeline_read_handle("../pipelines")
    path = made.return_value.get.call_args.args[0]
    assert path == "/api/v1/capabilities/handles/..%2Fpipelines"
    assert "/capabilities/pipelines" not in path


@pytest.mark.asyncio
async def test_missing_handle_structured_error() -> None:
    mcp = FastMCP("read-missing")
    with patch("tools.pipeline._refresh_pipeline_timeouts"):
        register_pipeline_tools(mcp)
    with patch("tools.pipeline.make_sync_client") as made:
        async with Client(mcp) as client:
            for payload in ({"op": "read"}, {"op": "read", "handle": ""}):
                result = await client.call_tool("pipeline", payload)
                assert result.structured_content["error"]["code"] == "missing_required"
        made.assert_not_called()


def test_200_passthrough() -> None:
    stub = {
        "handle": _HANDLE,
        "kind": "jobs",
        "state": "running",
        "reason": None,
        "sources_consulted": [],
    }
    response = MagicMock()
    response.status_code = 200
    response.json.return_value = dict(stub)
    with patch("tools.pipeline.make_sync_client", return_value=_ctx(response)):
        out = _pipeline_read_handle(_HANDLE)
    assert out == stub


def test_422_passthrough() -> None:
    stub = {"error": {"code": "handle_invalid", "message": "nope"}}
    response = MagicMock()
    response.status_code = 422
    response.json.return_value = dict(stub)
    with patch("tools.pipeline.make_sync_client", return_value=_ctx(response)):
        out = _pipeline_read_handle("bad")
    assert out["error"] == stub["error"]
    assert out["status_code"] == 422


def test_connect_error_degrades() -> None:
    client = MagicMock()
    client.get.side_effect = httpx.ConnectError(
        "refused", request=httpx.Request("GET", "http://stargate/")
    )
    client.__enter__ = MagicMock(return_value=client)
    client.__exit__ = MagicMock(return_value=False)
    with patch("tools.pipeline.make_sync_client", return_value=client):
        out = _pipeline_read_handle(_HANDLE)
    assert out["error"]["code"] == "stargate_unreachable"


def test_5xx_non_json_degrades() -> None:
    response = MagicMock()
    response.status_code = 502
    response.json.side_effect = ValueError("not json")
    response.text = "<html>bad gateway</html>"
    with patch("tools.pipeline.make_sync_client", return_value=_ctx(response)):
        out = _pipeline_read_handle(_HANDLE)
    assert out["error"]["code"] == "http_502"


def test_5xx_json_passthrough() -> None:
    body = {"detail": "x"}
    response = MagicMock()
    response.status_code = 500
    response.json.return_value = body
    with patch("tools.pipeline.make_sync_client", return_value=_ctx(response)):
        out = _pipeline_read_handle(_HANDLE)
    assert out == {"detail": "x", "status_code": 500}


def test_200_non_json_degrades() -> None:
    response = MagicMock()
    response.status_code = 200
    response.json.side_effect = ValueError("not json")
    response.text = "plain"
    with patch("tools.pipeline.make_sync_client", return_value=_ctx(response)):
        out = _pipeline_read_handle(_HANDLE)
    assert out["error"]["code"] == "http_200"


def test_docstring_lists_read() -> None:
    import tools.pipeline as pipeline_mod

    source = pipeline_mod.__file__
    assert source
    text = open(source, encoding="utf-8").read()
    assert "``read``" in text or '"read"' in text
    assert "handle" in text