"""GET /api/v1/cursor/dispatch/{dispatch_id} — readable dispatch result."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from services.git_integration_worker.app import create_app
from services.git_integration_worker.cursor_dispatch_ledger import CursorDispatchLedger
from services.git_integration_worker.cursor_dispatch_read import (
    _project_usage_cost,
    _record_json_dict,
    project_dispatch_result,
    work_key_ledger_projection,
)
from services.git_integration_worker.routes.cursor_sdk import dispatch_result_href

pytestmark = pytest.mark.offline

_KEY = "todo:ledger-fixture"


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    CursorDispatchLedger._instance = None
    return TestClient(create_app())


@pytest.fixture(autouse=True)
def _reset_ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    CursorDispatchLedger._instance = None
    yield
    CursorDispatchLedger._instance = None


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _insert_dispatch(
    ledger: CursorDispatchLedger,
    *,
    dispatch_id: str,
    record_json: str = "{}",
    resolved_model: str = "cursor/composer-2.5",
    contract: str = "implement",
    caller_agent: str = "cursor-sdk",
    status: str = "completed",
    terminal_status: str | None = "completed",
) -> None:
    stamp = _now_iso()
    with ledger._connect() as conn:
        conn.execute(
            "INSERT INTO cursor_sdk_dispatches "
            "(dispatch_id, fingerprint, thread_id, execution_id, resolved_model, "
            "message_present, status, record_json, contract, work_key, queued_at, "
            "started_at, terminal_at, terminal_status, caller_agent) "
            "VALUES (?, ?, 't-read', ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                dispatch_id,
                dispatch_id,
                f"exec-{dispatch_id}",
                resolved_model,
                status,
                record_json,
                contract,
                _KEY,
                stamp,
                stamp,
                stamp,
                terminal_status,
                caller_agent,
            ),
        )


def _row_dict(ledger: CursorDispatchLedger, dispatch_id: str) -> dict:
    with ledger._connect() as conn:
        row = conn.execute(
            "SELECT * FROM cursor_sdk_dispatches WHERE dispatch_id=?",
            (dispatch_id,),
        ).fetchone()
    assert row is not None
    return {k: row[k] for k in row.keys()}


def test_project_dispatch_result_readback_separates_requested_and_observed(
    tmp_path: Path,
) -> None:
    ledger = CursorDispatchLedger.instance()
    record = json.dumps(
        {
            "model_requested": {"id": "grok-4.5", "params": []},
            "model_observed": {"id": "composer-2.5", "params": []},
            "model_observed_source": "sdk:RunResult.model",
        }
    )
    _insert_dispatch(
        ledger,
        dispatch_id="disp-readback",
        record_json=record,
        resolved_model="grok-4.5",
        contract="implement",
        caller_agent="lead-seat",
    )
    row = _row_dict(ledger, "disp-readback")
    result = project_dispatch_result(row)
    assert result.requested.model == "grok-4.5"
    assert result.requested.contract == "implement"
    assert result.requested.caller == "lead-seat"
    assert result.observed.model.value == "composer-2.5"
    assert result.observed.model.source == "sdk:RunResult.model"
    assert result.observed.status.source == "ledger"
    assert result.observed.error_code.value == "unknown"
    assert result.observed.error_code.source == "none"


def test_project_dispatch_result_no_readback_no_usage_all_unknown_pairs(
    tmp_path: Path,
) -> None:
    ledger = CursorDispatchLedger.instance()
    _insert_dispatch(ledger, dispatch_id="disp-empty", record_json="{}")
    row = _row_dict(ledger, "disp-empty")
    result = project_dispatch_result(row)
    assert result.observed.model.value == "unknown"
    assert result.observed.model.source == "none"
    assert result.observed.cost.value == "unknown"
    assert result.observed.cost.source == "none"
    assert result.observed.error_code.value == "unknown"
    assert result.observed.error_code.source == "none"
    dumped = result.model_dump()
    observed = dumped["observed"]
    for _name, pair in observed.items():
        assert "value" in pair and pair["value"] is not None
        assert "source" in pair and pair["source"] is not None


def test_project_dispatch_result_usage_null_leaves_become_unknown(
    tmp_path: Path,
) -> None:
    ledger = CursorDispatchLedger.instance()
    record = json.dumps(
        {
            "usage": {"input_tokens": 10, "output_tokens": None},
            "usage_capture_status": "partial",
        }
    )
    _insert_dispatch(
        ledger,
        dispatch_id="disp-usage-null",
        record_json=record,
        resolved_model="composer-2.5",
    )
    row = _row_dict(ledger, "disp-usage-null")
    rec = _record_json_dict(row)
    usage_cost, _ = _project_usage_cost(row, rec)
    assert usage_cost is not None
    expected_source = (
        str(usage_cost["cost_source"])
        if usage_cost.get("cost_source") is not None
        else "none"
    )
    result = project_dispatch_result(row)
    assert isinstance(result.observed.cost.value, dict)
    assert result.observed.cost.value["input_tokens"] == 10
    assert result.observed.cost.value["output_tokens"] == "unknown"
    assert result.observed.cost.source == expected_source


def test_get_dispatch_result_headers_and_links(
    client: TestClient, tmp_path: Path
) -> None:
    ledger = CursorDispatchLedger.instance()
    _insert_dispatch(ledger, dispatch_id="disp-http")
    resp = client.get("/api/v1/cursor/dispatch/disp-http")
    assert resp.status_code == 200
    href = dispatch_result_href("disp-http")
    assert resp.headers["content-location"] == href
    assert href in resp.headers.get("link", "")
    body = resp.json()
    assert body["dispatch_id"] == "disp-http"
    assert body["links"]["self"]["href"] == href


def test_get_dispatch_result_unknown_id_404(client: TestClient) -> None:
    resp = client.get("/api/v1/cursor/dispatch/no-such-dispatch-id")
    assert resp.status_code == 404


def test_latest_terminal_conductor_unaffected(
    client: TestClient, tmp_path: Path
) -> None:
    from services.git_integration_worker.models.cursor_api import (
        CursorDispatchRequest,
        CursorDispatchResponse,
    )

    ledger = CursorDispatchLedger.instance()
    req = CursorDispatchRequest(
        thread_id="12291",
        model="cursor/composer-2.5",
        dispatch_id="hop-fixture",
        execution_id="exec-hop-fixture",
        message="conductor",
    )
    ledger.admit(
        req=req,
        fingerprint=ledger.fingerprint(req),
        execution_id=req.execution_id,
        caller_agent="cursor",
        resolved_model="composer-2.5",
        admission=CursorDispatchResponse(
            admitted=True,
            dispatch_id="hop-fixture",
            thread_id="12291",
            model_id="composer-2.5",
        ),
        contract="conductor",
        source_repo="/repo",
        lease_key="/repo",
        work_key="todo:fixture",
        source_ref="todo:fixture",
        hop_seq=1,
    )
    ledger.merge_record_json(
        dispatch_id="hop-fixture",
        patch={
            "closeout_body": "stop: CONSULT_PENDING\n",
            "hop_seq": 1,
        },
    )
    ledger.mark_terminal(dispatch_id="hop-fixture", terminal_status="completed")

    resp = client.get(
        "/api/v1/cursor/dispatch/latest-terminal-conductor",
        params={"thread_id": "12291"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["found"] is True
    assert "closeout_body" in body
    assert "consult_pending_continue_owed" in body


def test_openapi_lists_dispatch_result_get(client: TestClient) -> None:
    schema = create_app().openapi()
    route_key = "/api/v1/cursor/dispatch/{dispatch_id}"
    assert route_key in schema["paths"]
    assert "get" in schema["paths"][route_key]
    ref = schema["paths"][route_key]["get"]["responses"]["200"]["content"][
        "application/json"
    ]["schema"].get("$ref", "")
    assert ref.endswith("CursorDispatchResult")
    assert "CursorDispatchResult" in schema.get("components", {}).get("schemas", {})


def test_work_key_ledger_fixture_unchanged(tmp_path: Path) -> None:
    """Same shape as test_cursor_dispatch_read_ledger minimal insert path."""
    ledger = CursorDispatchLedger.instance()
    stamp = _now_iso()
    with ledger._connect() as conn:
        conn.execute(
            "INSERT INTO cursor_sdk_dispatches "
            "(dispatch_id, fingerprint, thread_id, execution_id, resolved_model, "
            "message_present, status, record_json, contract, work_key, queued_at, "
            "started_at, terminal_at, terminal_status, source_repo) "
            "VALUES (?, ?, 't1', ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "disp-ledger-anchor",
                "disp-ledger-anchor",
                "exec-disp-ledger-anchor",
                "cursor/grok-4.7",
                "completed",
                "{}",
                "freeform",
                _KEY,
                stamp,
                stamp,
                stamp,
                "completed",
                str(tmp_path / "repo"),
            ),
        )
    payload = work_key_ledger_projection(_KEY, ledger=ledger)
    assert payload["work_key"] == _KEY
    assert payload["dispatches"][0]["dispatch_id"] == "disp-ledger-anchor"
    assert "usage_cost" in payload["dispatches"][0]
