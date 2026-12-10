"""Parse matrix and HTTP stub for GET /capabilities/handles/{handle}."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from urllib.parse import quote

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from systems.proxy.dependencies import get_auth_dependency, get_proxy
from systems.proxy.routers.api.capabilities import router
from systems.proxy.routers.api.capability_vocabulary import reset_vocabulary_cache
from systems.proxy.routers.api.job_handle_read import parse_job_handle

_AC4_UUID = "01234567-0123-4012-8012-0123456789ab"
_JOBS_RUN_ID = "0123456789abcdef0123456789abcdef"


def _client(tmp_path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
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
    return TestClient(app)


@pytest.mark.parametrize(
    ("handle", "kind"),
    [
        ("rs-01234567-0123456789ab", "rag"),
        ("rs-0123456789ab", "rag"),
    ],
)
def test_parse_and_get_success(
    tmp_path, monkeypatch: pytest.MonkeyPatch, handle: str, kind: str
) -> None:
    assert parse_job_handle(handle) is not None
    assert parse_job_handle(handle).kind == kind  # type: ignore[union-attr]
    monkeypatch.delenv("MCP_PUBLIC_URL", raising=False)
    monkeypatch.delenv("MCP_AUTH_TOKEN", raising=False)
    client = _client(tmp_path, monkeypatch)
    resp = client.get(f"/api/v1/capabilities/handles/{handle}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["handle"] == handle
    assert body["kind"] == kind
    assert body["state"] == "unknown"
    assert body["status"] is None
    assert body["source"] == "mcp.rag.search"
    assert body["reason"] == "rag_store_unreachable"
    assert body["sources_consulted"] == []
    datetime.fromisoformat(body["as_of"].replace("Z", "+00:00"))


def test_uuid_pipeline_not_ready(
    tmp_path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert parse_job_handle(_AC4_UUID) is not None
    assert parse_job_handle(_AC4_UUID).kind == "pipeline_async"  # type: ignore[union-attr]
    client = _client(tmp_path, monkeypatch)
    resp = client.get(f"/api/v1/capabilities/handles/{_AC4_UUID}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["handle"] == _AC4_UUID
    assert body["kind"] == "pipeline_async"
    assert body["state"] == "unknown"
    assert body["reason"] == "pipeline_system_unavailable"
    assert len(body["sources_consulted"]) == 1
    row = body["sources_consulted"][0]
    assert row["source"] == "pipeline_tracker"
    assert row["reason"] == "pipeline_system_unavailable"


def test_garbage_handle_422(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client(tmp_path, monkeypatch)
    resp = client.get("/api/v1/capabilities/handles/not-a-handle")
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "handle_invalid"


@pytest.mark.parametrize(
    "handle",
    [
        "ABCDEF0123456789ABCDEF0123456789",
        _AC4_UUID.upper(),
        f"urn:uuid:{_AC4_UUID}",
        f"{{{_AC4_UUID}}}",
        _AC4_UUID.replace("-", "", 1),
        "rs-0123456789ABCDEF",
        "rs-0123456789a",
        "rs-01234567-0123456789abc",
    ],
)
def test_near_miss_handles_422(
    tmp_path, monkeypatch: pytest.MonkeyPatch, handle: str
) -> None:
    assert parse_job_handle(handle) is None
    client = _client(tmp_path, monkeypatch)
    encoded = quote(handle, safe="")
    resp = client.get(f"/api/v1/capabilities/handles/{encoded}")
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "handle_invalid"


def test_route_precedence_not_satellite_relay(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(tmp_path, monkeypatch)
    resp = client.get("/api/v1/capabilities/handles/foo")
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "handle_invalid"


def test_openapi_job_handle_read(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client(tmp_path, monkeypatch)
    schema = client.get("/openapi.json").json()
    op = schema["paths"]["/api/v1/capabilities/handles/{handle}"]["get"]
    assert op["operationId"] == "job_handle_read"
    xmcp = op["x-mcp"]
    assert xmcp["tool"] == "pipeline"
    assert xmcp["op"] == "read"
    assert xmcp["readonly"] is True
    desc = op.get("description", "")
    assert "agent-bus dispatch links" in desc
    assert "jobs satellite" in desc
    assert "S1 stub" not in desc


@pytest.mark.parametrize(
    "handle",
    [
        "rs-01234567-0123456789ab",
        "rs-0123456789ab",
        _JOBS_RUN_ID,
        _AC4_UUID,
    ],
)
def test_trailing_newline_rejected(
    tmp_path, monkeypatch: pytest.MonkeyPatch, handle: str
) -> None:
    assert parse_job_handle(f"{handle}\n") is None
    client = _client(tmp_path, monkeypatch)
    resp = client.get(f"/api/v1/capabilities/handles/{handle}%0A")
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "handle_invalid"
