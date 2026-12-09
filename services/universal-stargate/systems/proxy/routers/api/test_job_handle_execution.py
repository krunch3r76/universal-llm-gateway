"""S3–S4 pipeline, CDP, and bus observations for GET /capabilities/handles/{uuid}."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from agent_bus_store import create_app
from agent_bus_store.auth import require_token
from agent_bus_store.db import (
    admit_dispatch,
    create_thread_with_turn,
    init_db,
    terminate_dispatch,
)
from agent_bus_store.turns_models import DispatchLinkByExecution
from fastapi import FastAPI
from fastapi.testclient import TestClient

from systems.pipeline.core.execution.async_tracker import PipelineExecutionRecord
from systems.proxy.dependencies import get_auth_dependency, get_proxy
from systems.proxy.routers.api.capabilities import router
from systems.proxy.routers.api.capability_vocabulary import reset_vocabulary_cache
from systems.proxy.routers.api.execution_authority_read import AuthorityReadResult
from systems.proxy.routers.api.job_handle_execution import merge_execution_observations
from systems.proxy.routers.api.job_handle_read import SourceConsultedRow

_EXEC_ID = "01234567-0123-4012-8012-0123456789ab"
_AS_OF = "2026-04-01T12:00:00Z"
_STORE_RUNNING = {"status": "running"}


def _default_bus_client_factory(url: str, *, timeout: float = 10.0):
    class _Bus404Client:
        async def get(self, path: str, headers=None):
            if "/dispatch-links/" in path:
                return SimpleNamespace(status_code=404)
            raise AssertionError(f"unexpected bus path {path}")

        async def aclose(self) -> None:
            return None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args) -> None:
            return None

    return _Bus404Client()


@pytest.fixture(autouse=True)
def _patch_default_bus_404(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "systems.proxy.routers.api.job_handle_execution.make_async_client",
        _default_bus_client_factory,
    )


def _ready_proxy(*, tracker: SimpleNamespace | None = None) -> SimpleNamespace:
    if tracker is None:
        tracker = SimpleNamespace(
            wait_for_terminal=AsyncMock(return_value=None),
            _agent_bus_url="http://test-bus",
            _agent_bus_token="bus-test-token",
        )
    return SimpleNamespace(
        pipeline_registry=object(),
        is_pipeline_system_ready=True,
        pipeline_dispatch_tracker=tracker,
        event_bus=None,
    )


def _client(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    ready: bool = True,
    tracker: SimpleNamespace | None = None,
) -> TestClient:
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
    if ready:
        app.dependency_overrides[get_proxy] = lambda: _ready_proxy(tracker=tracker)
    else:
        app.dependency_overrides[get_proxy] = lambda: SimpleNamespace(
            pipeline_registry=None,
            is_pipeline_system_ready=False,
            event_bus=None,
        )
    return TestClient(app)


def _tracker_record(status: str) -> PipelineExecutionRecord:
    return PipelineExecutionRecord(
        execution_id=_EXEC_ID,
        pipeline="p",
        status=status,
        started_at=_AS_OF,
        started_at_monotonic=0.0,
    )


def _authority_ok(
    *,
    state: str,
    freshness: str = "live",
    store: dict | None = _STORE_RUNNING,
) -> dict:
    return {
        "execution_state": {"state": state, "updated_at": 1_714_000_000},
        "execution_state_freshness": freshness,
        "store": store,
        "as_of": _AS_OF,
    }


@pytest.fixture
def exec_mocks(monkeypatch: pytest.MonkeyPatch):
    tracker = SimpleNamespace(
        wait_for_terminal=AsyncMock(return_value=None),
        _agent_bus_url="http://test-bus",
        _agent_bus_token="bus-test-token",
    )
    fetch = AsyncMock(return_value=None)
    monkeypatch.setattr(
        "systems.proxy.routers.api.job_handle_execution.fetch_record",
        fetch,
    )
    authority = AsyncMock(
        return_value=AuthorityReadResult(ok=False, payload=None, reason="row_missing")
    )
    monkeypatch.setattr(
        "systems.proxy.routers.api.job_handle_execution.read_execution_authority",
        authority,
    )
    monkeypatch.setattr(
        "systems.proxy.routers.api.job_handle_execution.make_async_client",
        _default_bus_client_factory,
    )
    return tracker, fetch, authority


def test_tracker_hit_maps_running(
    tmp_path, monkeypatch: pytest.MonkeyPatch, exec_mocks
) -> None:
    tracker, fetch, authority = exec_mocks
    tracker.wait_for_terminal = AsyncMock(
        return_value=_tracker_record("running"),
    )
    authority.return_value = AuthorityReadResult(
        ok=True,
        payload={"as_of": _AS_OF},
    )
    client = _client(tmp_path, monkeypatch, tracker=tracker)
    resp = client.get(f"/api/v1/capabilities/handles/{_EXEC_ID}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["state"] == "running"
    assert body["source"] == "pipeline_tracker"
    assert body["status"] == "running"
    assert body["reason"] is None


def test_journal_hit_maps_done(
    tmp_path, monkeypatch: pytest.MonkeyPatch, exec_mocks
) -> None:
    tracker, fetch, authority = exec_mocks
    fetch.return_value = {
        "status": "completed",
        "source": "pipeline_dispatch_journal",
        "as_of": _AS_OF,
    }
    authority.return_value = AuthorityReadResult(
        ok=True,
        payload=_authority_ok(state="finished"),
    )
    client = _client(tmp_path, monkeypatch, tracker=tracker)
    resp = client.get(f"/api/v1/capabilities/handles/{_EXEC_ID}")
    body = resp.json()
    assert body["state"] == "done"
    assert body["source"] == "pipeline_dispatch_journal"


def test_cdp_only_finished_maps_done(
    tmp_path, monkeypatch: pytest.MonkeyPatch, exec_mocks
) -> None:
    tracker, _fetch, authority = exec_mocks
    authority.return_value = AuthorityReadResult(
        ok=True,
        payload=_authority_ok(state="finished"),
    )
    client = _client(tmp_path, monkeypatch, tracker=tracker)
    resp = client.get(f"/api/v1/capabilities/handles/{_EXEC_ID}")
    body = resp.json()
    assert body["state"] == "done"
    assert body["source"] == "cdp_registry.execution_state"
    assert body["reason"] is None


def test_cdp_awaiting_wake_maps_idle(
    tmp_path, monkeypatch: pytest.MonkeyPatch, exec_mocks
) -> None:
    tracker, _fetch, authority = exec_mocks
    authority.return_value = AuthorityReadResult(
        ok=True,
        payload=_authority_ok(state="awaiting_wake"),
    )
    client = _client(tmp_path, monkeypatch, tracker=tracker)
    body = client.get(f"/api/v1/capabilities/handles/{_EXEC_ID}").json()
    assert body["state"] == "idle"
    assert body["reason"] is None


def test_cdp_transferred_reason(
    tmp_path, monkeypatch: pytest.MonkeyPatch, exec_mocks
) -> None:
    tracker, _fetch, authority = exec_mocks
    authority.return_value = AuthorityReadResult(
        ok=True,
        payload=_authority_ok(state="transferred"),
    )
    client = _client(tmp_path, monkeypatch, tracker=tracker)
    body = client.get(f"/api/v1/capabilities/handles/{_EXEC_ID}").json()
    assert body["state"] == "unknown"
    assert body["reason"] == "execution_state_transferred"


def test_cdp_stored_expired_reason(
    tmp_path, monkeypatch: pytest.MonkeyPatch, exec_mocks
) -> None:
    tracker, _fetch, authority = exec_mocks
    authority.return_value = AuthorityReadResult(
        ok=True,
        payload=_authority_ok(state="expired"),
    )
    client = _client(tmp_path, monkeypatch, tracker=tracker)
    body = client.get(f"/api/v1/capabilities/handles/{_EXEC_ID}").json()
    assert body["reason"] == "execution_state_expired"


def test_cdp_ttl_only_in_flight(
    tmp_path, monkeypatch: pytest.MonkeyPatch, exec_mocks
) -> None:
    tracker, _fetch, authority = exec_mocks
    authority.return_value = AuthorityReadResult(
        ok=True,
        payload=_authority_ok(state="seated", freshness="expired_by_ttl"),
    )
    client = _client(tmp_path, monkeypatch, tracker=tracker)
    body = client.get(f"/api/v1/capabilities/handles/{_EXEC_ID}").json()
    assert body["reason"] == "execution_state_expired_by_ttl"

    authority.return_value = AuthorityReadResult(
        ok=True,
        payload=_authority_ok(state="awaiting_wake", freshness="expired_by_ttl"),
    )
    body2 = client.get(f"/api/v1/capabilities/handles/{_EXEC_ID}").json()
    assert body2["state"] == "idle"
    assert body2["reason"] is None


def test_cdp_authority_store_down_reasons(
    tmp_path, monkeypatch: pytest.MonkeyPatch, exec_mocks
) -> None:
    tracker, _fetch, authority = exec_mocks
    client = _client(tmp_path, monkeypatch, tracker=tracker)
    for reason, expected in [
        ("project_ask_url_unset", "project_ask_url_unset"),
        ("transport_error:ConnectionError('refused')", "transport_error"),
        ("http_502", "http_502"),
    ]:
        authority.return_value = AuthorityReadResult(
            ok=False,
            payload=None,
            reason=reason,
            degraded=True,
        )
        body = client.get(f"/api/v1/capabilities/handles/{_EXEC_ID}").json()
        assert body["state"] == "unknown"
        assert body["reason"] == expected


def test_transport_error_semicolon_top_level() -> None:
    from systems.proxy.routers.api.job_handle_execution import _Observation
    from systems.proxy.routers.api.job_handle_read import SourceConsultedRow

    row = SourceConsultedRow(
        source="cdp_registry.execution_state",
        status=None,
        state="unknown",
        as_of=_AS_OF,
        reason="transport_error:foo;bar",
    )
    merged = merge_execution_observations(
        _EXEC_ID,
        [_Observation(row=row, votes=False)],
    )
    assert merged.reason == "transport_error"


def test_expired_by_ttl_alone_top_level(
    tmp_path, monkeypatch: pytest.MonkeyPatch, exec_mocks
) -> None:
    tracker, _fetch, authority = exec_mocks
    authority.return_value = AuthorityReadResult(
        ok=True,
        payload=_authority_ok(state="seated", freshness="expired_by_ttl"),
    )
    client = _client(tmp_path, monkeypatch, tracker=tracker)
    body = client.get(f"/api/v1/capabilities/handles/{_EXEC_ID}").json()
    assert body["reason"] == "execution_state_expired_by_ttl"


def test_pipeline_not_ready_maps_unknown(
    tmp_path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(tmp_path, monkeypatch, ready=False)
    resp = client.get(f"/api/v1/capabilities/handles/{_EXEC_ID}")
    assert resp.status_code == 200
    assert resp.status_code != 503
    body = resp.json()
    assert body["state"] == "unknown"
    assert body["reason"] == "pipeline_system_unavailable"
    assert body["status"] is None
    assert body["source"] == "pipeline_tracker"
    assert len(body["sources_consulted"]) == 1
    row = body["sources_consulted"][0]
    assert row["reason"] == "pipeline_system_unavailable"


def test_all_miss_execution_id_expired_or_unknown(
    tmp_path, monkeypatch: pytest.MonkeyPatch, exec_mocks
) -> None:
    tracker, _fetch, authority = exec_mocks
    authority.return_value = AuthorityReadResult(
        ok=True,
        payload={"as_of": _AS_OF},
    )
    client = _client(tmp_path, monkeypatch, tracker=tracker)
    body = client.get(f"/api/v1/capabilities/handles/{_EXEC_ID}").json()
    assert body["reason"] == "execution_id_expired_or_unknown"
    cdp_rows = [
        r
        for r in body["sources_consulted"]
        if r["source"].startswith("cdp_")
    ]
    assert len(cdp_rows) == 2
    assert all(r["reason"] == "row_missing" for r in cdp_rows)


def test_conflicting_observations(
    tmp_path, monkeypatch: pytest.MonkeyPatch, exec_mocks
) -> None:
    tracker, fetch, authority = exec_mocks
    tracker.wait_for_terminal = AsyncMock(
        return_value=_tracker_record("running"),
    )
    fetch.return_value = {
        "status": "completed",
        "source": "pipeline_dispatch_journal",
        "as_of": _AS_OF,
    }
    authority.return_value = AuthorityReadResult(
        ok=True,
        payload=_authority_ok(state="finished"),
    )
    client = _client(tmp_path, monkeypatch, tracker=tracker)
    body = client.get(f"/api/v1/capabilities/handles/{_EXEC_ID}").json()
    assert body["reason"] == "conflicting_observations"
    assert body["status"] is None
    assert len(body["sources_consulted"]) >= 2


def test_sources_consulted_includes_miss_rows(
    tmp_path, monkeypatch: pytest.MonkeyPatch, exec_mocks
) -> None:
    tracker, fetch, authority = exec_mocks
    tracker.wait_for_terminal = AsyncMock(
        return_value=_tracker_record("running"),
    )
    authority.return_value = AuthorityReadResult(
        ok=True,
        payload=_authority_ok(state="finished"),
    )
    client = _client(tmp_path, monkeypatch, tracker=tracker)
    body = client.get(f"/api/v1/capabilities/handles/{_EXEC_ID}").json()
    reasons = {r["reason"] for r in body["sources_consulted"]}
    assert "row_missing" in reasons
    assert len(body["sources_consulted"]) >= 2


@pytest.mark.parametrize("ready", [True, False])
def test_handle_route_never_5xx(
    tmp_path, monkeypatch: pytest.MonkeyPatch, ready: bool
) -> None:
    client = _client(tmp_path, monkeypatch, ready=ready)
    with patch(
        "systems.proxy.routers.api.job_handle_execution.read_execution_authority",
        AsyncMock(
            return_value=AuthorityReadResult(
                ok=False,
                payload=None,
                reason="project_ask_url_unset",
                degraded=True,
            )
        ),
    ):
        resp = client.get(f"/api/v1/capabilities/handles/{_EXEC_ID}")
    assert resp.status_code not in {500, 503}


def test_logs_exclude_secrets(
    tmp_path, monkeypatch: pytest.MonkeyPatch, exec_mocks, caplog
) -> None:
    tracker, _fetch, authority = exec_mocks
    authority.return_value = AuthorityReadResult(
        ok=False,
        payload=None,
        reason="transport_error:SECRET bearer=xyzzy body=leak",
        degraded=True,
    )
    import logging

    caplog.set_level(
        logging.WARNING, logger="systems.proxy.routers.api.job_handle_execution"
    )
    client = _client(tmp_path, monkeypatch, tracker=tracker)
    client.get(f"/api/v1/capabilities/handles/{_EXEC_ID}")
    combined = " ".join(r.message for r in caplog.records)
    assert "bearer" not in combined.lower()
    assert "leak" not in combined


def test_journal_started_unmapped(
    tmp_path, monkeypatch: pytest.MonkeyPatch, exec_mocks
) -> None:
    tracker, fetch, authority = exec_mocks
    fetch.return_value = {
        "status": "started",
        "source": "pipeline_dispatch_journal",
        "as_of": _AS_OF,
    }
    authority.return_value = AuthorityReadResult(
        ok=True,
        payload=_authority_ok(state="finished"),
    )
    client = _client(tmp_path, monkeypatch, tracker=tracker)
    resp = client.get(f"/api/v1/capabilities/handles/{_EXEC_ID}")
    assert resp.status_code == 200
    journal_rows = [
        r
        for r in resp.json()["sources_consulted"]
        if r["source"] == "pipeline_dispatch_journal"
    ]
    assert journal_rows
    assert journal_rows[0]["state"] == "unknown"
    assert journal_rows[0]["status"] == "started"
    assert journal_rows[0]["reason"] == "unmapped_native_state"


def test_transport_error_semicolon_keeps_other_reasons() -> None:
    from systems.proxy.routers.api.job_handle_execution import _Observation
    from systems.proxy.routers.api.job_handle_read import SourceConsultedRow

    journal = SourceConsultedRow(
        source="pipeline_dispatch_journal",
        status="started",
        state="unknown",
        as_of=_AS_OF,
        reason="unmapped_native_state",
    )
    registry = SourceConsultedRow(
        source="cdp_registry.execution_state",
        status=None,
        state="unknown",
        as_of=_AS_OF,
        reason="transport_error:foo;bar",
    )
    merged = merge_execution_observations(
        _EXEC_ID,
        [
            _Observation(row=journal, votes=False),
            _Observation(row=registry, votes=False),
        ],
    )
    assert merged.reason == "unmapped_native_state;transport_error"


def test_journal_read_raises_is_not_5xx(
    tmp_path, monkeypatch: pytest.MonkeyPatch, exec_mocks
) -> None:
    import sqlite3

    tracker, fetch, _authority = exec_mocks
    fetch.side_effect = sqlite3.OperationalError("database is locked")
    app = _client(tmp_path, monkeypatch, tracker=tracker).app
    client = TestClient(app, raise_server_exceptions=False)
    resp = client.get(f"/api/v1/capabilities/handles/{_EXEC_ID}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["state"] == "unknown"
    assert "pipeline_system_unavailable" in body["reason"].split(";")


def test_authority_read_raises_is_not_5xx(
    tmp_path, monkeypatch: pytest.MonkeyPatch, exec_mocks
) -> None:
    tracker, _fetch, authority = exec_mocks
    authority.side_effect = RuntimeError("inflight leg read failed")
    app = _client(tmp_path, monkeypatch, tracker=tracker).app
    client = TestClient(app, raise_server_exceptions=False)
    resp = client.get(f"/api/v1/capabilities/handles/{_EXEC_ID}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["state"] == "unknown"
    assert "transport_error" in body["reason"].split(";")


@pytest.fixture
def bus_asgi(tmp_path, monkeypatch: pytest.MonkeyPatch):
    db_path = tmp_path / "bus.db"
    monkeypatch.setenv("AGENT_BUS_DB_PATH", str(db_path))
    monkeypatch.setenv("ALLOW_UNSET_AGENT_BUS_TOKEN", "1")
    init_db()
    app = create_app(db_path=str(db_path))
    app.dependency_overrides[require_token] = lambda: None
    transport = httpx.ASGITransport(app=app)

    def _client_factory(url: str, *, timeout: float = 10.0) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=transport, base_url="http://test", timeout=timeout
        )

    monkeypatch.setattr(
        "systems.proxy.routers.api.job_handle_execution.make_async_client",
        _client_factory,
    )
    return db_path, transport


def _seed_thread(bus_db) -> str:
    thread_row, *_ = create_thread_with_turn(
        slug="handle-bus",
        from_agent="dispatch",
        to_agent="cursor-sdk:dispatch",
        subject="cursor-sdk generate",
        body="pointer",
        lifecycle_state="pending",
    )
    return thread_row["id"]


def _bus_row(body: dict) -> dict:
    sources = [
        r
        for r in body["sources_consulted"]
        if r["source"] == "thread_dispatch_links"
    ]
    assert len(sources) == 1, body
    return sources[0]


def test_bus_completed_maps_done(
    tmp_path, monkeypatch: pytest.MonkeyPatch, exec_mocks, bus_asgi
) -> None:
    tracker, _fetch, authority = exec_mocks
    bus_db, _ = bus_asgi
    thread_id = _seed_thread(bus_db)
    admit_dispatch(
        thread_id=thread_id,
        execution_id=_EXEC_ID,
        pipeline_id="cursor-sdk-generate",
    )
    terminate_dispatch(
        thread_id=thread_id,
        terminal_status="completed",
        execution_id=_EXEC_ID,
        fan_out=True,
    )
    authority.return_value = AuthorityReadResult(
        ok=True,
        payload={"as_of": _AS_OF},
    )
    client = _client(tmp_path, monkeypatch, tracker=tracker)
    body = client.get(f"/api/v1/capabilities/handles/{_EXEC_ID}").json()
    row = _bus_row(body)
    assert row["state"] == "done"
    assert row["status"] == "completed"
    assert row["reason"] is None
    bus_app = create_app(db_path=str(bus_db))
    bus_app.dependency_overrides[require_token] = lambda: None
    link_json = TestClient(bus_app).get(f"/dispatch-links/{_EXEC_ID}").json()
    assert set(link_json) == set(DispatchLinkByExecution.model_fields)


def test_bus_failed_maps_failed(
    tmp_path, monkeypatch: pytest.MonkeyPatch, exec_mocks, bus_asgi
) -> None:
    tracker, _fetch, authority = exec_mocks
    bus_db, _ = bus_asgi
    thread_id = _seed_thread(bus_db)
    admit_dispatch(thread_id=thread_id, execution_id=_EXEC_ID, pipeline_id="p")
    terminate_dispatch(
        thread_id=thread_id,
        terminal_status="failed",
        execution_id=_EXEC_ID,
        fan_out=True,
    )
    authority.return_value = AuthorityReadResult(ok=True, payload={"as_of": _AS_OF})
    body = _client(tmp_path, monkeypatch, tracker=tracker).get(
        f"/api/v1/capabilities/handles/{_EXEC_ID}"
    ).json()
    assert _bus_row(body)["state"] == "failed"


def test_bus_cancelled_maps_failed(
    tmp_path, monkeypatch: pytest.MonkeyPatch, exec_mocks, bus_asgi
) -> None:
    tracker, _fetch, authority = exec_mocks
    bus_db, _ = bus_asgi
    thread_id = _seed_thread(bus_db)
    admit_dispatch(thread_id=thread_id, execution_id=_EXEC_ID, pipeline_id="p")
    terminate_dispatch(
        thread_id=thread_id,
        terminal_status="cancelled",
        execution_id=_EXEC_ID,
        fan_out=True,
    )
    authority.return_value = AuthorityReadResult(ok=True, payload={"as_of": _AS_OF})
    body = _client(tmp_path, monkeypatch, tracker=tracker).get(
        f"/api/v1/capabilities/handles/{_EXEC_ID}"
    ).json()
    assert _bus_row(body)["state"] == "failed"


def test_bus_in_flight_admit_grace_maps_running(
    tmp_path, monkeypatch: pytest.MonkeyPatch, exec_mocks, bus_asgi
) -> None:
    tracker, _fetch, authority = exec_mocks
    bus_db, _ = bus_asgi
    thread_id = _seed_thread(bus_db)
    admit_dispatch(thread_id=thread_id, execution_id=_EXEC_ID, pipeline_id="p")
    authority.return_value = AuthorityReadResult(ok=True, payload={"as_of": _AS_OF})
    body = _client(tmp_path, monkeypatch, tracker=tracker).get(
        f"/api/v1/capabilities/handles/{_EXEC_ID}"
    ).json()
    row = _bus_row(body)
    assert row["state"] == "running"
    assert row["status"] == "in_flight"
    assert row["reason"] is None


def test_bus_404_maps_no_row(
    tmp_path, monkeypatch: pytest.MonkeyPatch, exec_mocks, bus_asgi
) -> None:
    tracker, _fetch, authority = exec_mocks
    _seed_thread(bus_asgi[0])
    authority.return_value = AuthorityReadResult(ok=True, payload={"as_of": _AS_OF})
    body = _client(tmp_path, monkeypatch, tracker=tracker).get(
        f"/api/v1/capabilities/handles/{_EXEC_ID}"
    ).json()
    assert _bus_row(body)["reason"] == "no_row"


def test_bus_all_miss_execution_id_expired_or_unknown(
    tmp_path, monkeypatch: pytest.MonkeyPatch, exec_mocks, bus_asgi
) -> None:
    tracker, _fetch, authority = exec_mocks
    _seed_thread(bus_asgi[0])
    authority.return_value = AuthorityReadResult(ok=True, payload={"as_of": _AS_OF})
    body = _client(tmp_path, monkeypatch, tracker=tracker).get(
        f"/api/v1/capabilities/handles/{_EXEC_ID}"
    ).json()
    assert body["reason"] == "execution_id_expired_or_unknown"


def test_bus_unreachable_store_down(
    tmp_path, monkeypatch: pytest.MonkeyPatch, exec_mocks
) -> None:
    tracker, _fetch, authority = exec_mocks
    authority.return_value = AuthorityReadResult(ok=True, payload={"as_of": _AS_OF})

    class _Client502:
        async def get(self, path: str, headers=None):
            return SimpleNamespace(status_code=502)

        async def aclose(self) -> None:
            return None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args) -> None:
            return None

    monkeypatch.setattr(
        "systems.proxy.routers.api.job_handle_execution.make_async_client",
        lambda *a, **k: _Client502(),
    )
    body = _client(tmp_path, monkeypatch, tracker=tracker).get(
        f"/api/v1/capabilities/handles/{_EXEC_ID}"
    ).json()
    assert _bus_row(body)["reason"] == "agent_bus_unreachable"


def test_bus_conflict_known_states(
    tmp_path, monkeypatch: pytest.MonkeyPatch, exec_mocks, bus_asgi
) -> None:
    tracker, _fetch, authority = exec_mocks
    bus_db, _ = bus_asgi
    thread_id = _seed_thread(bus_db)
    admit_dispatch(thread_id=thread_id, execution_id=_EXEC_ID, pipeline_id="p")
    terminate_dispatch(
        thread_id=thread_id,
        terminal_status="failed",
        execution_id=_EXEC_ID,
        fan_out=True,
    )
    tracker.wait_for_terminal = AsyncMock(return_value=_tracker_record("running"))
    authority.return_value = AuthorityReadResult(ok=True, payload={"as_of": _AS_OF})
    body = _client(tmp_path, monkeypatch, tracker=tracker).get(
        f"/api/v1/capabilities/handles/{_EXEC_ID}"
    ).json()
    assert body["reason"] == "conflicting_observations"


def test_lost_conflicts_with_known() -> None:
    from systems.proxy.routers.api.job_handle_execution import _Observation

    lost = SourceConsultedRow(
        source="pipeline_dispatch_journal",
        status="lost",
        state="lost",
        as_of=_AS_OF,
        reason=None,
    )
    done = SourceConsultedRow(
        source="thread_dispatch_links",
        status="completed",
        state="done",
        as_of=_AS_OF,
        reason=None,
    )
    merged = merge_execution_observations(
        _EXEC_ID,
        [
            _Observation(row=lost, votes=True),
            _Observation(row=done, votes=True),
        ],
    )
    assert merged.reason == "conflicting_observations"


def test_sources_consulted_includes_bus_row(
    tmp_path, monkeypatch: pytest.MonkeyPatch, exec_mocks, bus_asgi
) -> None:
    tracker, _fetch, authority = exec_mocks
    bus_db, _ = bus_asgi
    thread_id = _seed_thread(bus_db)
    admit_dispatch(thread_id=thread_id, execution_id=_EXEC_ID, pipeline_id="p")
    authority.return_value = AuthorityReadResult(ok=True, payload={"as_of": _AS_OF})
    body = _client(tmp_path, monkeypatch, tracker=tracker).get(
        f"/api/v1/capabilities/handles/{_EXEC_ID}"
    ).json()
    sources = {r["source"] for r in body["sources_consulted"]}
    assert "thread_dispatch_links" in sources
    assert len(body["sources_consulted"]) >= 2


def test_rule4_label_prefers_tracker_over_bus(
    tmp_path, monkeypatch: pytest.MonkeyPatch, exec_mocks, bus_asgi
) -> None:
    tracker, _fetch, authority = exec_mocks
    bus_db, _ = bus_asgi
    thread_id = _seed_thread(bus_db)
    admit_dispatch(thread_id=thread_id, execution_id=_EXEC_ID, pipeline_id="p")
    terminate_dispatch(
        thread_id=thread_id,
        terminal_status="completed",
        execution_id=_EXEC_ID,
        fan_out=True,
    )
    tracker.wait_for_terminal = AsyncMock(
        return_value=_tracker_record("completed"),
    )
    authority.return_value = AuthorityReadResult(ok=True, payload={"as_of": _AS_OF})
    body = _client(tmp_path, monkeypatch, tracker=tracker).get(
        f"/api/v1/capabilities/handles/{_EXEC_ID}"
    ).json()
    assert body["source"] == "pipeline_tracker"
    assert body["status"] == "completed"


def test_rule4_label_prefers_cdp_over_bus(
    tmp_path, monkeypatch: pytest.MonkeyPatch, exec_mocks, bus_asgi
) -> None:
    tracker, _fetch, authority = exec_mocks
    bus_db, _ = bus_asgi
    thread_id = _seed_thread(bus_db)
    admit_dispatch(thread_id=thread_id, execution_id=_EXEC_ID, pipeline_id="p")
    terminate_dispatch(
        thread_id=thread_id,
        terminal_status="completed",
        execution_id=_EXEC_ID,
        fan_out=True,
    )
    authority.return_value = AuthorityReadResult(
        ok=True,
        payload=_authority_ok(state="finished"),
    )
    body = _client(tmp_path, monkeypatch, tracker=tracker).get(
        f"/api/v1/capabilities/handles/{_EXEC_ID}"
    ).json()
    assert body["source"] == "cdp_registry.execution_state"
    assert body["status"] == "finished"


def test_rule4_bus_only_label(
    tmp_path, monkeypatch: pytest.MonkeyPatch, exec_mocks, bus_asgi
) -> None:
    tracker, _fetch, authority = exec_mocks
    bus_db, _ = bus_asgi
    thread_id = _seed_thread(bus_db)
    admit_dispatch(thread_id=thread_id, execution_id=_EXEC_ID, pipeline_id="p")
    terminate_dispatch(
        thread_id=thread_id,
        terminal_status="completed",
        execution_id=_EXEC_ID,
        fan_out=True,
    )
    authority.return_value = AuthorityReadResult(ok=True, payload={"as_of": _AS_OF})
    body = _client(tmp_path, monkeypatch, tracker=tracker).get(
        f"/api/v1/capabilities/handles/{_EXEC_ID}"
    ).json()
    assert body["source"] == "thread_dispatch_links"
    assert body["status"] == "completed"


def test_rule7_label_store_native_status(
    tmp_path, monkeypatch: pytest.MonkeyPatch, exec_mocks, bus_asgi
) -> None:
    tracker, fetch, authority = exec_mocks
    bus_db, _ = bus_asgi
    thread_id = _seed_thread(bus_db)
    admit_dispatch(thread_id=thread_id, execution_id=_EXEC_ID, pipeline_id="p")
    terminate_dispatch(
        thread_id=thread_id,
        terminal_status="completed",
        execution_id=_EXEC_ID,
        fan_out=True,
    )
    tracker.wait_for_terminal = AsyncMock(
        return_value=_tracker_record("completed"),
    )
    fetch.return_value = {
        "status": "completed",
        "source": "pipeline_dispatch_journal",
        "as_of": _AS_OF,
    }
    authority.return_value = AuthorityReadResult(
        ok=True,
        payload=_authority_ok(state="finished"),
    )
    body = _client(tmp_path, monkeypatch, tracker=tracker).get(
        f"/api/v1/capabilities/handles/{_EXEC_ID}"
    ).json()
    assert body["status"] == "completed"
    assert body["source"] == "pipeline_tracker"


def test_no_liveness_signal_compounds_rule6(
    tmp_path, monkeypatch: pytest.MonkeyPatch, exec_mocks, bus_asgi
) -> None:
    tracker, _fetch, authority = exec_mocks
    bus_db, _ = bus_asgi
    thread_id = _seed_thread(bus_db)
    admit_dispatch(thread_id=thread_id, execution_id=_EXEC_ID, pipeline_id="p")
    stale = (
        (datetime.now(UTC) - timedelta(seconds=400))
        .isoformat()
        .replace("+00:00", "Z")
    )
    with sqlite3.connect(bus_db) as conn:
        conn.execute(
            "UPDATE thread_dispatch_links SET linked_at = ? WHERE execution_id = ?",
            (stale, _EXEC_ID),
        )
        conn.commit()
    authority.return_value = AuthorityReadResult(
        ok=True,
        payload=_authority_ok(state="transferred"),
    )
    body = _client(tmp_path, monkeypatch, tracker=tracker).get(
        f"/api/v1/capabilities/handles/{_EXEC_ID}"
    ).json()
    assert body["reason"] == "execution_state_transferred;no_liveness_signal"


def test_ttl_plus_bus_down_compound(
    tmp_path, monkeypatch: pytest.MonkeyPatch, exec_mocks
) -> None:
    tracker, _fetch, authority = exec_mocks
    authority.return_value = AuthorityReadResult(
        ok=True,
        payload=_authority_ok(state="seated", freshness="expired_by_ttl"),
    )

    class _Client502:
        async def get(self, path: str, headers=None):
            return SimpleNamespace(status_code=502)

        async def aclose(self) -> None:
            return None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args) -> None:
            return None

    monkeypatch.setattr(
        "systems.proxy.routers.api.job_handle_execution.make_async_client",
        lambda *a, **k: _Client502(),
    )
    body = _client(tmp_path, monkeypatch, tracker=tracker).get(
        f"/api/v1/capabilities/handles/{_EXEC_ID}"
    ).json()
    assert body["reason"] == "execution_state_expired_by_ttl;agent_bus_unreachable"


def test_kind_team_dispatch_when_only_bus(
    tmp_path, monkeypatch: pytest.MonkeyPatch, exec_mocks, bus_asgi
) -> None:
    tracker, _fetch, authority = exec_mocks
    bus_db, _ = bus_asgi
    thread_id = _seed_thread(bus_db)
    admit_dispatch(thread_id=thread_id, execution_id=_EXEC_ID, pipeline_id="p")
    authority.return_value = AuthorityReadResult(ok=True, payload={"as_of": _AS_OF})
    body = _client(tmp_path, monkeypatch, tracker=tracker).get(
        f"/api/v1/capabilities/handles/{_EXEC_ID}"
    ).json()
    assert body["kind"] == "team_dispatch"
    assert body["state"] == "running"


def test_kind_pipeline_async_when_tracker_hit(
    tmp_path, monkeypatch: pytest.MonkeyPatch, exec_mocks, bus_asgi
) -> None:
    tracker, _fetch, authority = exec_mocks
    bus_db, _ = bus_asgi
    thread_id = _seed_thread(bus_db)
    admit_dispatch(thread_id=thread_id, execution_id=_EXEC_ID, pipeline_id="p")
    tracker.wait_for_terminal = AsyncMock(return_value=_tracker_record("running"))
    authority.return_value = AuthorityReadResult(ok=True, payload={"as_of": _AS_OF})
    body = _client(tmp_path, monkeypatch, tracker=tracker).get(
        f"/api/v1/capabilities/handles/{_EXEC_ID}"
    ).json()
    assert body["kind"] == "pipeline_async"


def test_no_liveness_not_all_miss(
    tmp_path, monkeypatch: pytest.MonkeyPatch, exec_mocks, bus_asgi
) -> None:
    tracker, _fetch, authority = exec_mocks
    bus_db, _ = bus_asgi
    thread_id = _seed_thread(bus_db)
    admit_dispatch(thread_id=thread_id, execution_id=_EXEC_ID, pipeline_id="p")
    stale = (
        (datetime.now(UTC) - timedelta(seconds=400))
        .isoformat()
        .replace("+00:00", "Z")
    )
    with sqlite3.connect(bus_db) as conn:
        conn.execute(
            "UPDATE thread_dispatch_links SET linked_at = ? WHERE execution_id = ?",
            (stale, _EXEC_ID),
        )
        conn.commit()
    authority.return_value = AuthorityReadResult(ok=True, payload={"as_of": _AS_OF})
    body = _client(tmp_path, monkeypatch, tracker=tracker).get(
        f"/api/v1/capabilities/handles/{_EXEC_ID}"
    ).json()
    assert body["reason"] == "no_liveness_signal"
    assert body["reason"] != "execution_id_expired_or_unknown"


def test_bus_classify_injects_execution_id(
    tmp_path, monkeypatch: pytest.MonkeyPatch, exec_mocks, bus_asgi
) -> None:
    from agent_bus_store.producer_projection import classify_producer_link

    tracker, _fetch, authority = exec_mocks
    bus_db, _ = bus_asgi
    thread_id = _seed_thread(bus_db)
    admit_dispatch(thread_id=thread_id, execution_id=_EXEC_ID, pipeline_id="p")
    authority.return_value = AuthorityReadResult(ok=True, payload={"as_of": _AS_OF})
    body = _client(tmp_path, monkeypatch, tracker=tracker).get(
        f"/api/v1/capabilities/handles/{_EXEC_ID}"
    ).json()
    row = _bus_row(body)
    assert row["state"] == "running"
    assert row["reason"] is None
    out = classify_producer_link(
        execution_id=_EXEC_ID,
        dispatch_links=[{"execution_id": _EXEC_ID, "pipeline_id": "p"}],
    )
    assert out["execution_id"] == _EXEC_ID


def test_bus_logs_exclude_token(
    tmp_path, monkeypatch: pytest.MonkeyPatch, exec_mocks, caplog
) -> None:
    import logging

    tracker, _fetch, authority = exec_mocks
    secret = "super-secret-bus-token-xyzzy"
    tracker._agent_bus_token = secret
    authority.return_value = AuthorityReadResult(ok=True, payload={"as_of": _AS_OF})

    class _ClientErr:
        async def get(self, path: str, headers=None):
            raise httpx.ConnectError("refused")

        async def aclose(self) -> None:
            return None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args) -> None:
            return None

    monkeypatch.setattr(
        "systems.proxy.routers.api.job_handle_execution.make_async_client",
        lambda *a, **k: _ClientErr(),
    )
    caplog.set_level(
        logging.WARNING, logger="systems.proxy.routers.api.job_handle_execution"
    )
    body = _client(tmp_path, monkeypatch, tracker=tracker).get(
        f"/api/v1/capabilities/handles/{_EXEC_ID}"
    ).json()
    combined = " ".join(r.message for r in caplog.records)
    assert secret not in combined
    assert secret not in str(body)


@pytest.mark.parametrize(
    "patch_client",
    [
        "no_url",
        "no_token",
        "transport_raise",
        "bad_json",
    ],
)
def test_handle_route_never_5xx_bus_errors(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    exec_mocks,
    patch_client: str,
) -> None:
    tracker, _fetch, authority = exec_mocks
    authority.return_value = AuthorityReadResult(ok=True, payload={"as_of": _AS_OF})
    if patch_client == "no_url":
        tracker._agent_bus_url = None
    elif patch_client == "no_token":
        tracker._agent_bus_token = ""
    elif patch_client == "transport_raise":

        class _ClientErr:
            async def get(self, path: str, headers=None):
                raise RuntimeError("boom")

            async def aclose(self) -> None:
                return None

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args) -> None:
                return None

        monkeypatch.setattr(
            "systems.proxy.routers.api.job_handle_execution.make_async_client",
            lambda *a, **k: _ClientErr(),
        )
    elif patch_client == "bad_json":

        class _ClientJson:
            async def get(self, path: str, headers=None):
                return SimpleNamespace(status_code=200, json=lambda: 1 / 0)

            async def aclose(self) -> None:
                return None

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args) -> None:
                return None

        monkeypatch.setattr(
            "systems.proxy.routers.api.job_handle_execution.make_async_client",
            lambda *a, **k: _ClientJson(),
        )

    app = _client(tmp_path, monkeypatch, tracker=tracker).app
    resp = TestClient(app, raise_server_exceptions=False).get(
        f"/api/v1/capabilities/handles/{_EXEC_ID}"
    )
    assert resp.status_code not in {500, 503}


def test_bus_after_grace_reads_no_liveness_signal(
    tmp_path, monkeypatch: pytest.MonkeyPatch, exec_mocks, bus_asgi
) -> None:
    tracker, _fetch, authority = exec_mocks
    bus_db, _ = bus_asgi
    thread_id = _seed_thread(bus_db)
    admit_dispatch(thread_id=thread_id, execution_id=_EXEC_ID, pipeline_id="p")
    stale = (
        (datetime.now(UTC) - timedelta(seconds=400))
        .isoformat()
        .replace("+00:00", "Z")
    )
    with sqlite3.connect(bus_db) as conn:
        conn.execute(
            "UPDATE thread_dispatch_links SET linked_at = ? WHERE execution_id = ?",
            (stale, _EXEC_ID),
        )
        conn.commit()
    authority.return_value = AuthorityReadResult(ok=True, payload={"as_of": _AS_OF})
    body = _client(tmp_path, monkeypatch, tracker=tracker).get(
        f"/api/v1/capabilities/handles/{_EXEC_ID}"
    ).json()
    assert body["state"] == "unknown"
    assert body["reason"] == "no_liveness_signal"
    assert body["kind"] == "team_dispatch"


def test_bus_admit_grace_vs_tracker_done_conflicts(
    tmp_path, monkeypatch: pytest.MonkeyPatch, exec_mocks, bus_asgi
) -> None:
    tracker, _fetch, authority = exec_mocks
    bus_db, _ = bus_asgi
    thread_id = _seed_thread(bus_db)
    admit_dispatch(thread_id=thread_id, execution_id=_EXEC_ID, pipeline_id="p")
    tracker.wait_for_terminal = AsyncMock(
        return_value=_tracker_record("completed"),
    )
    authority.return_value = AuthorityReadResult(ok=True, payload={"as_of": _AS_OF})
    body = _client(tmp_path, monkeypatch, tracker=tracker).get(
        f"/api/v1/capabilities/handles/{_EXEC_ID}"
    ).json()
    assert body["reason"] == "conflicting_observations"


def test_cdp_store_projection_still_non_voting_on_registry_hit(
    tmp_path, monkeypatch: pytest.MonkeyPatch, exec_mocks
) -> None:
    tracker, _fetch, authority = exec_mocks
    authority.return_value = AuthorityReadResult(
        ok=True,
        payload={
            "execution_state": {"state": "finished", "updated_at": 1},
            "execution_state_freshness": "live",
            "store": {"status": "running"},
            "as_of": _AS_OF,
        },
    )
    body = _client(tmp_path, monkeypatch, tracker=tracker).get(
        f"/api/v1/capabilities/handles/{_EXEC_ID}"
    ).json()
    assert body["state"] == "done"
    assert body["reason"] is None


@pytest.mark.parametrize(
    "bad_body",
    [{}, {"detail": "not found"}, {"thread_id": "1", "pipeline_id": 7}],
)
def test_bus_wrong_shape_200_is_unreachable(
    tmp_path, monkeypatch: pytest.MonkeyPatch, exec_mocks, bad_body
) -> None:
    tracker, _fetch, authority = exec_mocks
    authority.return_value = AuthorityReadResult(ok=True, payload={"as_of": _AS_OF})

    class _ClientShape:
        async def get(self, path: str, headers=None):
            return SimpleNamespace(status_code=200, json=lambda: bad_body)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args) -> None:
            return None

    monkeypatch.setattr(
        "systems.proxy.routers.api.job_handle_execution.make_async_client",
        lambda *a, **k: _ClientShape(),
    )
    body = _client(tmp_path, monkeypatch, tracker=tracker).get(
        f"/api/v1/capabilities/handles/{_EXEC_ID}"
    ).json()
    assert _bus_row(body)["reason"] == "agent_bus_unreachable"
    assert body["kind"] == "pipeline_async"


def test_bus_tracker_attr_raise_is_not_5xx(
    tmp_path, monkeypatch: pytest.MonkeyPatch, exec_mocks
) -> None:
    _tracker, _fetch, authority = exec_mocks
    authority.return_value = AuthorityReadResult(ok=True, payload={"as_of": _AS_OF})

    class _RaisingTracker:
        wait_for_terminal = AsyncMock(return_value=None)
        _agent_bus_token = "bus-test-token"

        @property
        def _agent_bus_url(self) -> str:
            raise RuntimeError("config")

    app = _client(tmp_path, monkeypatch, tracker=_RaisingTracker()).app
    resp = TestClient(app, raise_server_exceptions=False).get(
        f"/api/v1/capabilities/handles/{_EXEC_ID}"
    )
    assert resp.status_code == 200
    assert _bus_row(resp.json())["reason"] == "agent_bus_unreachable"
