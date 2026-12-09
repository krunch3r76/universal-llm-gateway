"""S3 pipeline + CDP observations for GET /capabilities/handles/{uuid}."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from systems.pipeline.core.execution.async_tracker import PipelineExecutionRecord
from systems.proxy.dependencies import get_auth_dependency, get_proxy
from systems.proxy.routers.api.capabilities import router
from systems.proxy.routers.api.capability_vocabulary import reset_vocabulary_cache
from systems.proxy.routers.api.execution_authority_read import AuthorityReadResult
from systems.proxy.routers.api.job_handle_execution import merge_execution_observations

_EXEC_ID = "01234567-0123-4012-8012-0123456789ab"
_AS_OF = "2026-04-01T12:00:00Z"
_STORE_RUNNING = {"status": "running"}


def _ready_proxy(*, tracker: SimpleNamespace | None = None) -> SimpleNamespace:
    if tracker is None:
        tracker = SimpleNamespace(
            wait_for_terminal=AsyncMock(return_value=None),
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

    caplog.set_level(logging.WARNING, logger="systems.proxy.routers.api.job_handle_execution")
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
