"""Jobs adapter for GET /capabilities/handles/{handle} (S2)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from systems.proxy.dependencies import get_auth_dependency, get_proxy
from systems.proxy.routers.api import job_handle_read as job_handle_read_routes
from systems.proxy.routers.api.capabilities import router
from systems.proxy.routers.api.capability_vocabulary import reset_vocabulary_cache

_JOBS_RUN_ID = "0123456789abcdef0123456789abcdef"
_UNKNOWN_RUN = "fedcba9876543210fedcba9876543210"
_AS_OF = "2026-04-01T12:00:00+00:00"


class _Upstream:
    def __init__(self, responder) -> None:  # type: ignore[no-untyped-def]
        self._responder = responder

    def build_request(self, method: str, url: str, **kwargs: object) -> httpx.Request:
        headers = kwargs.get("headers") or {}
        return httpx.Request(
            method,
            f"http://jobs.local{url}",
            headers=headers if isinstance(headers, dict) else {},
        )

    async def send(self, request: httpx.Request, **kwargs: object) -> httpx.Response:
        del kwargs
        response = self._responder(request)
        response._request = request  # type: ignore[attr-defined]
        return response

    async def aclose(self) -> None:
        return None


def _client(tmp_path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    path = tmp_path / "capabilities.yaml"
    path.write_text(
        "categories:\n  observability:\n"
        "    description: telemetry\n    implementation: satellite\n"
        "    upstream: events_query\n    origin_prefix: /api/v1/observability\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("CAPABILITIES_YAML", str(path))
    monkeypatch.setenv("JOBS_TOKEN", "jobs-test-token")
    reset_vocabulary_cache()
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    app.dependency_overrides[get_auth_dependency] = lambda: {}
    app.dependency_overrides[get_proxy] = lambda: SimpleNamespace(
        pipeline_registry=None,
        is_pipeline_system_ready=False,
        event_bus=None,
    )
    return TestClient(app)


def _satellite_run_body(*, status: str) -> dict[str, object]:
    return {
        "run_id": _JOBS_RUN_ID,
        "job": "silent",
        "status": status,
        "source": "jobs.journal",
        "updated_at": _AS_OF,
        "as_of": _AS_OF,
    }


def _patch_jobs_upstream(
    monkeypatch: pytest.MonkeyPatch, responder
) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(
        job_handle_read_routes,
        "make_async_client",
        lambda *args, **kwargs: _Upstream(responder),
    )


@pytest.mark.parametrize(
    ("native", "f3"),
    [
        ("admitted", "running"),
        ("running", "running"),
        ("cancelling", "running"),
        ("completed", "done"),
        ("failed", "failed"),
        ("cancelled", "failed"),
        ("lost", "lost"),
    ],
)
def test_jobs_handle_state_mapping(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    native: str,
    f3: str,
) -> None:
    def responder(request: httpx.Request) -> httpx.Response:
        assert f"/api/v1/jobs/runs/{_JOBS_RUN_ID}" == request.url.path
        assert request.headers["authorization"] == "Bearer jobs-test-token"
        assert request.headers["x-ulg-surface"] == "code"
        return httpx.Response(200, json=_satellite_run_body(status=native))

    client = _client(tmp_path, monkeypatch)
    _patch_jobs_upstream(monkeypatch, responder)
    resp = client.get(f"/api/v1/capabilities/handles/{_JOBS_RUN_ID}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["state"] == f3
    assert body["status"] == native
    assert body["reason"] is None
    assert body["source"] == "jobs.journal"


def test_jobs_handle_unmapped_native_state(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def responder(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, json=_satellite_run_body(status="paused"))

    client = _client(tmp_path, monkeypatch)
    _patch_jobs_upstream(monkeypatch, responder)
    resp = client.get(f"/api/v1/capabilities/handles/{_JOBS_RUN_ID}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["state"] == "unknown"
    assert body["reason"] == "unmapped_native_state"
    assert body["status"] == "paused"


def test_jobs_handle_known_run(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    def responder(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, json=_satellite_run_body(status="admitted"))

    client = _client(tmp_path, monkeypatch)
    _patch_jobs_upstream(monkeypatch, responder)
    resp = client.get(f"/api/v1/capabilities/handles/{_JOBS_RUN_ID}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["kind"] == "jobs"
    assert body["source"] == "jobs.journal"
    assert body["as_of"] == _AS_OF
    assert body["reason"] is None
    assert body["sources_consulted"] == []


def test_jobs_handle_run_not_found(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    def responder(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            404,
            json={"code": "run_not_found", "message": "run not found", "source": "jobs"},
        )

    client = _client(tmp_path, monkeypatch)
    _patch_jobs_upstream(monkeypatch, responder)
    resp = client.get(f"/api/v1/capabilities/handles/{_UNKNOWN_RUN}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["state"] == "unknown"
    assert body["reason"] == "run_not_found"
    assert body["status"] is None
    assert body["source"] == "jobs.journal"
    assert body["reason"] != "execution_id_expired_or_unknown"


def test_jobs_handle_satellite_unreachable(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(tmp_path, monkeypatch)

    mock_client = AsyncMock()

    async def _boom(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise httpx.ConnectError("connection refused")

    mock_client.build_request = lambda method, url, **kwargs: httpx.Request(
        method, url
    )
    mock_client.send = _boom
    mock_client.aclose = AsyncMock()
    monkeypatch.setattr(
        job_handle_read_routes,
        "make_async_client",
        lambda *_a, **_k: mock_client,
    )
    resp = client.get(f"/api/v1/capabilities/handles/{_JOBS_RUN_ID}")
    assert resp.status_code == 200
    assert resp.status_code != 503
    body = resp.json()
    assert body["reason"] == "jobs_satellite_unreachable"
    assert body["status"] is None
    assert body["source"] == "jobs.journal"


def test_jobs_handle_upstream_503_maps_to_unknown(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def responder(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            503,
            json={
                "code": "UPSTREAM_UNAVAILABLE",
                "message": "down",
                "source": "master",
                "retryable": True,
                "data": {},
            },
        )

    client = _client(tmp_path, monkeypatch)
    _patch_jobs_upstream(monkeypatch, responder)
    resp = client.get(f"/api/v1/capabilities/handles/{_JOBS_RUN_ID}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["reason"] == "jobs_satellite_unreachable"
    assert body["status"] is None
    assert body["source"] == "jobs.journal"


def test_jobs_handle_missing_token(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client(tmp_path, monkeypatch)
    monkeypatch.delenv("JOBS_TOKEN", raising=False)
    calls: list[object] = []

    def _no_client(*args: object, **kwargs: object) -> object:
        calls.append((args, kwargs))
        raise AssertionError("jobs client built without JOBS_TOKEN")

    monkeypatch.setattr(job_handle_read_routes, "make_async_client", _no_client)
    resp = client.get(f"/api/v1/capabilities/handles/{_JOBS_RUN_ID}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["state"] == "unknown"
    assert body["reason"] == "jobs_satellite_unreachable"
    assert body["status"] is None
    assert body["source"] == "jobs.journal"
    assert calls == []


def test_openapi_documents_422_envelope(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(tmp_path, monkeypatch)
    schema = client.get("/openapi.json").json()
    responses = schema["paths"]["/api/v1/capabilities/handles/{handle}"]["get"][
        "responses"
    ]
    assert "422" in responses
    payload = responses["422"]["content"]["application/json"]["schema"]
    props = payload["properties"]["error"]["properties"]
    assert "code" in props
    assert "message" in props