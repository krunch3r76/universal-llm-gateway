"""RAG handle read via MCP search ticket route (slice S5)."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.routing import Route

from systems.proxy.dependencies import get_auth_dependency, get_proxy
from systems.proxy.routers.api.capabilities import router
from systems.proxy.routers.api.capability_vocabulary import reset_vocabulary_cache
from systems.proxy.routers.api import job_handle_read

_MCP_SERVER_ROOT = Path(__file__).resolve().parents[5] / "mcp-server"
_HANDLE = f"rs-01234567-0123456789ab"


class _InflightClock:
    def __init__(self, start: float = 10_000.0) -> None:
        self.t = start

    def monotonic(self) -> float:
        return self.t

    def set(self, value: float) -> None:
        self.t = value


@pytest.fixture
def mcp_ticket_app(monkeypatch: pytest.MonkeyPatch) -> Starlette:
    root = str(_MCP_SERVER_ROOT)
    if root not in sys.path:
        sys.path.insert(0, root)
    import auth_middleware as auth_middleware_mod  # noqa: PLC0415
    import rag_search_ticket_route  # noqa: PLC0415
    from tools import _rag_inflight  # noqa: PLC0415

    assert _rag_inflight.__file__.startswith(root)
    monkeypatch.setattr(
        auth_middleware_mod, "resolve_anthropic_callback_token", lambda: None
    )

    inner = Starlette(
        routes=[
            Route(
                "/internal/v1/rag/search-tickets/{search_id}",
                rag_search_ticket_route.get_search_ticket,
                methods=["GET"],
            )
        ]
    )
    return auth_middleware_mod.AuthMiddleware(
        inner, token="t", oauth_service=None
    )


@pytest.fixture
def rag_client(tmp_path, monkeypatch: pytest.MonkeyPatch, mcp_ticket_app) -> TestClient:
    path = tmp_path / "capabilities.yaml"
    path.write_text(
        "categories:\n  observability:\n"
        "    description: telemetry\n    implementation: satellite\n"
        "    upstream: events_query\n    origin_prefix: /api/v1/observability\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("CAPABILITIES_YAML", str(path))
    monkeypatch.setenv("MCP_PUBLIC_URL", "https://h/mcp/code/")
    monkeypatch.setenv("MCP_AUTH_TOKEN", "t")
    reset_vocabulary_cache()

    base = "https://h"

    def _fake_client(url: str, timeout: float):  # noqa: ARG001
        transport = httpx.ASGITransport(app=mcp_ticket_app)
        return httpx.AsyncClient(transport=transport, base_url=base)

    monkeypatch.setattr(job_handle_read, "make_async_client", _fake_client)

    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    app.dependency_overrides[get_auth_dependency] = lambda: {}
    app.dependency_overrides[get_proxy] = lambda: SimpleNamespace(
        pipeline_registry=None,
        is_pipeline_system_ready=False,
        event_bus=None,
    )
    return TestClient(app)


def _clear_inflight() -> None:
    root = str(_MCP_SERVER_ROOT)
    if root not in sys.path:
        sys.path.insert(0, root)
    from tools import _rag_inflight  # noqa: PLC0415

    with _rag_inflight._lock:
        _rag_inflight._by_key.clear()
        _rag_inflight._by_id.clear()
        _rag_inflight._evicted.clear()


def _seed_inflight(start, monkeypatch: pytest.MonkeyPatch, clock: _InflightClock):
    root = str(_MCP_SERVER_ROOT)
    if root not in sys.path:
        sys.path.insert(0, root)
    from tools import _rag_inflight  # noqa: PLC0415
    from tools._rag_inflight import admit_search  # noqa: PLC0415

    monkeypatch.setattr(_rag_inflight, "time", clock)
    return admit_search("rag-handle-test-key", start)


def test_ticket_url_strips_mount(
    tmp_path, monkeypatch: pytest.MonkeyPatch, mcp_ticket_app
) -> None:
    captured: dict[str, str] = {}

    def _capturing(url: str, timeout: float):
        captured["url"] = url
        transport = httpx.ASGITransport(app=mcp_ticket_app)
        client = httpx.AsyncClient(transport=transport, base_url=url)

        class _Wrap:
            def build_request(self, method, path, headers=None):
                captured["path"] = path
                return client.build_request(method, path, headers=headers)

            async def send(self, req):
                return await client.send(req)

            async def aclose(self):
                await client.aclose()

        return _Wrap()

    monkeypatch.setenv("MCP_PUBLIC_URL", "https://h/mcp/code/")
    monkeypatch.setenv("MCP_AUTH_TOKEN", "t")
    monkeypatch.setattr(job_handle_read, "make_async_client", _capturing)

    asyncio.run(job_handle_read.read_rag_handle(_HANDLE))
    assert captured["url"] == "https://h"
    assert captured["path"] == f"/internal/v1/rag/search-tickets/{_HANDLE}"


def test_mcp_401_store_down(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MCP_PUBLIC_URL", "https://h/mcp/code/")
    monkeypatch.setenv("MCP_AUTH_TOKEN", "wrong")

    def _stub_client(url: str, timeout: float):  # noqa: ARG001
        return httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(401, json={"error": "Unauthorized"})
            ),
            base_url=url,
        )

    monkeypatch.setattr(job_handle_read, "make_async_client", _stub_client)
    resp_body = asyncio.run(job_handle_read.read_rag_handle(_HANDLE))
    assert resp_body.state == "unknown"
    assert resp_body.reason == "rag_store_unreachable"
    assert resp_body.status is None


def test_mcp_unreachable(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MCP_PUBLIC_URL", "https://h/mcp/code/")
    monkeypatch.setenv("MCP_AUTH_TOKEN", "t")

    def _client_for(status: int):
        def _client(url: str, timeout: float):  # noqa: ARG001
            return httpx.AsyncClient(
                transport=httpx.MockTransport(
                    lambda req: httpx.Response(status, text="bad")
                ),
                base_url=url,
            )

        return _client

    for code in (502, 503):
        monkeypatch.setattr(job_handle_read, "make_async_client", _client_for(code))
        body = asyncio.run(job_handle_read.read_rag_handle(_HANDLE))
        assert body.reason == "rag_store_unreachable"
        assert body.status is None

    def _transport_err(url: str, timeout: float):  # noqa: ARG001
        return httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda req: (_ for _ in ()).throw(httpx.ConnectError("x"))
            ),
            base_url=url,
        )

    monkeypatch.setattr(job_handle_read, "make_async_client", _transport_err)
    body = asyncio.run(job_handle_read.read_rag_handle(_HANDLE))
    assert body.reason == "rag_store_unreachable"


def test_in_flight_maps_running(rag_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    _clear_inflight()
    clock = _InflightClock()
    gate = threading.Event()

    def _slow():
        gate.wait(30)
        return {"status": "ok"}

    ticket = _seed_inflight(_slow, monkeypatch, clock)
    resp = rag_client.get(f"/api/v1/capabilities/handles/{ticket.search_id}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["state"] == "running"
    assert body["status"] == "in_flight"
    gate.set()
    _clear_inflight()


def test_ok_maps_done(rag_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_inflight()
    clock = _InflightClock()

    def _ok():
        return {"status": "ok"}

    ticket = _seed_inflight(_ok, monkeypatch, clock)
    ticket.wait()
    resp = rag_client.get(f"/api/v1/capabilities/handles/{ticket.search_id}")
    body = resp.json()
    assert body["state"] == "done"
    assert body["status"] == "ok"
    _clear_inflight()


def test_error_maps_failed(rag_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_inflight()
    clock = _InflightClock()

    def _err():
        return {"status": "error", "error": "boom"}

    ticket = _seed_inflight(_err, monkeypatch, clock)
    ticket.wait()
    resp = rag_client.get(f"/api/v1/capabilities/handles/{ticket.search_id}")
    body = resp.json()
    assert body["state"] == "failed"
    assert body["status"] == "error"
    _clear_inflight()


def test_timeout_maps_unknown(rag_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    _clear_inflight()
    clock = _InflightClock()
    root = str(_MCP_SERVER_ROOT)
    if root not in sys.path:
        sys.path.insert(0, root)
    from tools import _rag_inflight  # noqa: PLC0415

    gate = threading.Event()

    def _block():
        gate.wait(60)
        return {"status": "ok"}

    ticket = _seed_inflight(_block, monkeypatch, clock)
    entry = _rag_inflight._by_id[ticket.search_id]
    clock.set(entry.admitted_at + _rag_inflight.MAX_WALL_S + 1.0)
    resp = rag_client.get(f"/api/v1/capabilities/handles/{ticket.search_id}")
    body = resp.json()
    assert body["state"] == "unknown"
    assert body["reason"] == "timeout"
    assert body["status"] == "timeout"
    assert not entry.future.done()
    gate.set()
    _clear_inflight()


def test_invalid_maps_invalid(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MCP_PUBLIC_URL", "https://h/")
    monkeypatch.setenv("MCP_AUTH_TOKEN", "t")

    def _client(url: str, timeout: float):  # noqa: ARG001
        return httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(
                    200, json={"search_id": _HANDLE, "status": "invalid"}
                )
            ),
            base_url=url,
        )

    monkeypatch.setattr(job_handle_read, "make_async_client", _client)
    body = asyncio.run(job_handle_read.read_rag_handle(_HANDLE))
    assert body.state == "unknown"
    assert body.reason == "invalid"
    assert body.status == "invalid"


def test_evicted_maps_evicted(rag_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_inflight()
    clock = _InflightClock()
    root = str(_MCP_SERVER_ROOT)
    if root not in sys.path:
        sys.path.insert(0, root)
    from tools import _rag_inflight  # noqa: PLC0415

    def _ok():
        return {"status": "ok"}

    ticket = _seed_inflight(_ok, monkeypatch, clock)
    ticket.wait()
    finished = _rag_inflight._by_id[ticket.search_id].finished_at
    assert finished is not None
    clock.set(finished + 601.0)
    assert ticket.search_id in _rag_inflight._by_id
    resp = rag_client.get(f"/api/v1/capabilities/handles/{ticket.search_id}")
    body = resp.json()
    assert body["reason"] == "evicted"
    assert body["status"] == "evicted"
    assert body["state"] == "unknown"
    assert ticket.search_id in _rag_inflight._by_id
    _clear_inflight()


def test_unknown_miss(rag_client: TestClient) -> None:
    _clear_inflight()
    root = str(_MCP_SERVER_ROOT)
    if root not in sys.path:
        sys.path.insert(0, root)
    from tools._rag_inflight import _PROCESS_GENERATION  # noqa: PLC0415

    sid = f"rs-{_PROCESS_GENERATION}-cccccccccccc"
    resp = rag_client.get(f"/api/v1/capabilities/handles/{sid}")
    body = resp.json()
    assert body["reason"] == "unknown"
    assert body["status"] == "unknown"
    _clear_inflight()


def test_malformed_ticket_body_store_down(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCP_PUBLIC_URL", "https://h/")
    monkeypatch.setenv("MCP_AUTH_TOKEN", "t")

    def _client(url: str, timeout: float):  # noqa: ARG001
        return httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(200, json={"status": "ok"})
            ),
            base_url=url,
        )

    monkeypatch.setattr(job_handle_read, "make_async_client", _client)
    body = asyncio.run(job_handle_read.read_rag_handle(_HANDLE))
    assert body.reason == "rag_store_unreachable"
    assert body.status is None


def test_unset_mcp_env_store_down(
    tmp_path, monkeypatch: pytest.MonkeyPatch, mcp_ticket_app
) -> None:
    monkeypatch.delenv("MCP_PUBLIC_URL", raising=False)
    monkeypatch.delenv("MCP_AUTH_TOKEN", raising=False)
    body = asyncio.run(job_handle_read.read_rag_handle(_HANDLE))
    assert body.reason == "rag_store_unreachable"

    monkeypatch.setenv("MCP_PUBLIC_URL", "https://h/")
    monkeypatch.delenv("MCP_AUTH_TOKEN", raising=False)
    body = asyncio.run(job_handle_read.read_rag_handle(_HANDLE))
    assert body.reason == "rag_store_unreachable"


@pytest.mark.parametrize(
    "side_effect",
    [
        RuntimeError("boom"),
        httpx.ConnectError("x"),
    ],
)
def test_rag_handle_never_5xx(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    side_effect: Exception,
) -> None:
    monkeypatch.setenv("MCP_PUBLIC_URL", "https://h/")
    monkeypatch.setenv("MCP_AUTH_TOKEN", "t")

    def _boom(*_a, **_k):
        raise side_effect

    monkeypatch.setattr(job_handle_read, "make_async_client", _boom)
    path = tmp_path / "capabilities.yaml"
    path.write_text(
        "categories:\n  observability:\n"
        "    description: telemetry\n    implementation: satellite\n"
        "    upstream: events_query\n    origin_prefix: /api/v1/observability\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("CAPABILITIES_YAML", str(path))
    reset_vocabulary_cache()
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    app.dependency_overrides[get_auth_dependency] = lambda: {}
    app.dependency_overrides[get_proxy] = lambda: SimpleNamespace(
        pipeline_registry=None,
        is_pipeline_system_ready=False,
        event_bus=None,
    )
    client = TestClient(app)
    resp = client.get(f"/api/v1/capabilities/handles/{_HANDLE}")
    assert resp.status_code == 200
    assert resp.json()["reason"] == "rag_store_unreachable"


def test_rag_never_execution_id_expired(rag_client: TestClient) -> None:
    _clear_inflight()
    resp = rag_client.get(f"/api/v1/capabilities/handles/{_HANDLE}")
    body = resp.json()
    assert body["sources_consulted"] == []
    assert body.get("reason") != "execution_id_expired_or_unknown"
    _clear_inflight()


def test_handle_no_secrets(rag_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_inflight()

    def _ok():
        return {"status": "ok", "query": "secret", "context": "x", "results": []}

    ticket = _seed_inflight(_ok, monkeypatch, _InflightClock())
    ticket.wait()
    resp = rag_client.get(f"/api/v1/capabilities/handles/{ticket.search_id}")
    text = resp.text
    assert "secret" not in text
    assert "Bearer" not in text
    _clear_inflight()


def test_statusless_error_maps_failed(
    rag_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_inflight()

    def _bare():
        return {"error": "Pipeline returned empty results."}

    ticket = _seed_inflight(_bare, monkeypatch, _InflightClock())
    ticket.wait()
    resp = rag_client.get(f"/api/v1/capabilities/handles/{ticket.search_id}")
    body = resp.json()
    assert body["state"] == "failed"
    assert body["status"] == "error"
    assert body["reason"] is None
    _clear_inflight()