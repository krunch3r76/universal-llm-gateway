"""Hermetic tests for cursor-sdk ``resume_of`` plane (Phase B)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient
from universal_event_bus import Event

from services.git_integration_worker import cursor_home
from services.git_integration_worker.admission import WorkAdmissionController
from services.git_integration_worker.app import create_app
from services.git_integration_worker.cursor_dispatch_ledger import (
    CursorDispatchLedger,
    _connect,
)
from services.git_integration_worker.cursor_home import dispatch_home_path
from services.git_integration_worker.cursor_sdk_closeout import SdkRunOutcome
from services.git_integration_worker.cursor_sdk_events import FrontierSdkWorkerResumed
from services.git_integration_worker.cursor_sdk_resume import (
    ResumeRunModelReadbackMismatch,
    build_run_model_readback_fields,
    closeout_qualifies_for_resume_retain,
    cursor_sdk_timeout_retain_s,
    dispatch_retain_active,
    emit_run_model_readback_mismatch_event,
    load_resume_run_context,
    merge_model_readback_into_closeout_body,
    model_readback_from_record,
    persist_resume_retain,
    persist_timeout_retain,
    reject_resume_if_ineligible,
    resume_eligibility_reason,
    resume_retain_active,
    start_or_resume_agent,
    timeout_retain_active,
)
from services.git_integration_worker.cursor_sdk_store_locus import (
    _iter_resume_lineage,
    record_resolved_store_roots,
    resolve_store_bearing_dispatch_id,
)
from services.git_integration_worker.cursor_sdk_worktree_prune import (
    prune_dispatch_worktree,
)
from services.git_integration_worker.cursor_sdk_worktree_registry import (
    lookup_dispatch_worktree,
    register_dispatch_worktree,
    touch_lane_worktree_dispatch,
)
from services.git_integration_worker.models.cursor_api import (
    CursorDispatchRequest,
    CursorDispatchResponse,
)


@pytest.fixture(autouse=True)
def _isolated_ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    CursorDispatchLedger._instance = None
    yield
    CursorDispatchLedger._instance = None


def _req(**overrides: object) -> CursorDispatchRequest:
    dispatch_id = str(overrides.pop("dispatch_id", "child-disp"))
    base = {
        "thread_id": "thread-resume",
        "model": "cursor/composer-2.5",
        "dispatch_id": dispatch_id,
        "execution_id": f"exec-{dispatch_id}",
        "message": f"continue-{dispatch_id}",
    }
    base.update(overrides)
    return CursorDispatchRequest(**base)


def _fake_repo_venv(tmp_path: Path) -> Path:
    venv = tmp_path / "repo-venv"
    bindir = venv / "bin"
    bindir.mkdir(parents=True)
    for exe in ("python", "pytest", "ruff"):
        (bindir / exe).touch()
    return venv


def _admit_running_dispatch(dispatch_id: str) -> None:
    ledger = CursorDispatchLedger.instance()
    req = _req(dispatch_id=dispatch_id)
    fp = ledger.fingerprint(req)
    ledger.admit(
        req=req,
        fingerprint=fp,
        execution_id=req.execution_id,
        caller_agent=None,
        resolved_model="composer-2.5",
        admission=CursorDispatchResponse(
            admitted=True,
            dispatch_id=dispatch_id,
            thread_id=req.thread_id,
            model_id="composer-2.5",
        ),
    )
    with ledger._connect() as conn:
        conn.execute(
            "UPDATE cursor_sdk_dispatches SET status=? WHERE dispatch_id=?",
            ("running", dispatch_id),
        )


def _install_fake_bridge_run_sdk_sync(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    result_model: object = None,
) -> Any:
    from cursor_sdk.types import AgentOptions, ModelSelection

    from services.git_integration_worker.cursor_sdk_stream_capture import StreamCapture
    from services.git_integration_worker.routes import cursor_sdk as route_mod

    repo_venv = _fake_repo_venv(tmp_path)
    dispatch_home = tmp_path / "dispatch-home"
    dispatch_home.mkdir(parents=True, exist_ok=True)
    default_model = ModelSelection(id="grok-4.5", params=[])
    monkeypatch.setattr(route_mod, "resolve_repo_venv", lambda **_: repo_venv)

    def _fake_launch_bridge(*_args: object, **_kwargs: object) -> MagicMock:
        class _Run:
            def stream(self) -> object:
                return iter([])

            def wait(self) -> MagicMock:
                return MagicMock(
                    result="ok",
                    status="finished",
                    duration_ms=100,
                    model=result_model,
                )

            def conversation(self) -> list[object]:
                return []

        class _Agent:
            id = "agent-1"

            def send(self, _prompt: str) -> _Run:
                return _Run()

            def list_artifacts(self) -> list[str]:
                return []

        client = MagicMock()
        client.create_agent.return_value = _Agent()
        client.close = MagicMock()
        return client

    monkeypatch.setattr(
        route_mod, "setup_cursor_dispatch_home", lambda _did, **_: dispatch_home
    )
    monkeypatch.setattr(route_mod, "validate_dispatch_context", lambda *_a, **_k: {})
    monkeypatch.setattr(
        route_mod, "resolve_cursor", lambda _mid: MagicMock(model_id="composer-2.5")
    )
    monkeypatch.setattr(
        route_mod, "build_model_selection", lambda _cfg, _ov: default_model
    )
    monkeypatch.setattr(
        route_mod,
        "build_agent_options",
        lambda *_a, **_k: AgentOptions(
            agent_id="agent-test", model=default_model, local=True
        ),
    )
    monkeypatch.setattr(route_mod, "launch_sdk_bridge", _fake_launch_bridge)
    monkeypatch.setattr(route_mod, "_start_heartbeat", lambda **_kw: (MagicMock(), MagicMock()))
    monkeypatch.setattr(
        route_mod,
        "observe_run_stream",
        lambda *_a, **_k: StreamCapture(tool_calls=()),
    )
    monkeypatch.setattr(route_mod, "capture_local_get_usage", lambda _agent: None)
    monkeypatch.setattr(
        route_mod,
        "finalize_dispatch_usage",
        lambda *_a, **_k: MagicMock(
            usage=None, usage_capture_status="missing", usage_total_derived=False
        ),
    )
    monkeypatch.setattr(route_mod, "persist_dispatch_usage", lambda *_a, **_k: None)
    monkeypatch.setattr(
        route_mod,
        "read_post_wait_snapshot",
        lambda **_kw: MagicMock(conversation=[], artifact_paths=(), sdk_git=None),
    )
    monkeypatch.setattr(
        route_mod, "release_or_restore_for_child_sync", lambda *_a, **_k: None
    )
    return route_mod


def _work_controller() -> WorkAdmissionController:
    return WorkAdmissionController(
        ledger=CursorDispatchLedger.instance(),
        worker_id="resume-readback-test",
        pid=0,
        worker_started_at="2026-12-06T00:00:00Z",
    )


def _insert_parent_row(
    *,
    dispatch_id: str = "parent-disp",
    status: str = "failed",
    state_root: str | None = "/tmp/state-root",
    sdk_agent_id: str | None = "agent-parent",
    record_json: dict | None = None,
    terminal_at: str | None = None,
    resume_of: str | None = None,
    thread_id: str | None = None,
    nest_under: str | None = None,
) -> None:
    if state_root:
        store = Path(state_root)
        store.mkdir(parents=True, exist_ok=True)
        (store / ".keep").write_text("")
    ledger = CursorDispatchLedger.instance()
    req_kwargs: dict[str, object] = {"dispatch_id": dispatch_id, "message": "parent"}
    if thread_id is not None:
        req_kwargs["thread_id"] = thread_id
    req = _req(**req_kwargs)
    fp = ledger.fingerprint(req)
    with ledger._connect() as conn:
        conn.execute(
            "INSERT INTO cursor_sdk_dispatches "
            "(dispatch_id, fingerprint, thread_id, execution_id, resolved_model, "
            "message_present, status, record_json, state_root, sdk_agent_id, "
            "terminal_status, terminal_at, resume_of, nest_under) "
            "VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                dispatch_id,
                fp,
                req.thread_id,
                req.execution_id,
                "composer-2.5",
                status,
                json.dumps(record_json or {}),
                state_root,
                sdk_agent_id,
                status if status in {"completed", "failed", "cancelled"} else None,
                terminal_at,
                resume_of,
                nest_under,
            ),
        )


def test_reject_resume_thread_mismatch() -> None:
    _insert_parent_row(dispatch_id="parent-disp", status="failed")
    child = _req(
        dispatch_id="child-disp",
        resume_of="parent-disp",
        thread_id="wrong-thread",
    )
    response = reject_resume_if_ineligible(child)
    assert response is not None
    body = json.loads(response.body.decode())
    assert body["code"] == "CURSOR_RESUME_INELIGIBLE"
    assert body["data"]["reason"] == "thread_mismatch"


def test_resume_of_nested_child_rejects_nest_parent_worker_thread(
    tmp_path: Path,
) -> None:
    """Breaks when resume_of on the nest parent's thread is admitted.

    friction:37432 — the child worker thread is the only eligible reuse_thread.
    The nest parent being terminal does not move that check.
    """
    store = tmp_path / "child-store"
    _insert_parent_row(
        dispatch_id="nest-parent",
        status="cancelled",
        state_root=str(tmp_path / "parent-store"),
        thread_id="14714",
    )
    _insert_parent_row(
        dispatch_id="nested-child",
        status="completed",
        state_root=str(store),
        thread_id="14716",
        nest_under="nest-parent",
    )
    response = reject_resume_if_ineligible(
        _req(
            dispatch_id="hand-resume",
            resume_of="nested-child",
            thread_id="14714",
        )
    )
    assert response is not None
    body = json.loads(response.body.decode())
    assert body["code"] == "CURSOR_RESUME_INELIGIBLE"
    assert body["data"]["reason"] == "thread_mismatch"


def test_resume_of_nested_child_on_child_thread_stays_eligible(
    tmp_path: Path,
) -> None:
    """Breaks when a terminal nest parent makes the nested child ineligible."""
    store = tmp_path / "child-store"
    _insert_parent_row(
        dispatch_id="nest-parent",
        status="cancelled",
        state_root=str(tmp_path / "parent-store"),
        thread_id="14714",
    )
    _insert_parent_row(
        dispatch_id="nested-child",
        status="completed",
        state_root=str(store),
        thread_id="14716",
        nest_under="nest-parent",
    )
    assert (
        reject_resume_if_ineligible(
            _req(
                dispatch_id="hand-resume",
                resume_of="nested-child",
                thread_id="14716",
            )
        )
        is None
    )


def test_reject_resume_same_thread_admits_eligibility() -> None:
    _insert_parent_row(dispatch_id="parent-disp", status="failed")
    child = _req(
        dispatch_id="child-disp",
        resume_of="parent-disp",
        thread_id="thread-resume",
    )
    assert reject_resume_if_ineligible(child) is None


def test_ledger_resume_of_column_on_child_insert() -> None:
    _insert_parent_row()
    ledger = CursorDispatchLedger.instance()
    child = _req(dispatch_id="child-disp", resume_of="parent-disp")
    fp = ledger.fingerprint(child)
    from services.git_integration_worker.models.cursor_api import (
        CursorDispatchResponse,
    )

    assert (
        ledger.admit(
            req=child,
            fingerprint=fp,
            execution_id=child.execution_id,
            caller_agent=None,
            resolved_model="composer-2.5",
            admission=CursorDispatchResponse(
                admitted=True,
                dispatch_id=child.dispatch_id,
                thread_id=child.thread_id,
                model_id="composer-2.5",
            ),
        )
        is None
    )
    with _connect() as conn:
        row = conn.execute(
            "SELECT resume_of FROM cursor_sdk_dispatches WHERE dispatch_id=?",
            ("child-disp",),
        ).fetchone()
    assert row["resume_of"] == "parent-disp"


@pytest.mark.parametrize(
    ("setup", "reason"),
    [
        ("missing", "parent_missing"),
        ("running", "parent_still_live"),
        ("no_state_root", "state_root_missing"),
        ("no_agent_id", "sdk_agent_id_missing"),
    ],
)
def test_resume_eligibility_reasons(
    setup: str,
    reason: str,
    tmp_path: Path,
) -> None:
    if setup == "running":
        _insert_parent_row(status="running")
    elif setup == "no_state_root":
        _insert_parent_row(state_root=None)
    elif setup == "no_agent_id":
        _insert_parent_row(sdk_agent_id=None)
    elif setup == "missing":
        pass
    ledger = CursorDispatchLedger.instance()
    assert resume_eligibility_reason(ledger, parent_id="parent-disp") == reason


def test_state_root_absent_on_disk_reason(tmp_path: Path) -> None:
    state_path = tmp_path / "missing-dir"
    ledger = CursorDispatchLedger.instance()
    req = _req(dispatch_id="parent-disp", message="parent")
    fp = ledger.fingerprint(req)
    with ledger._connect() as conn:
        conn.execute(
            "INSERT INTO cursor_sdk_dispatches "
            "(dispatch_id, fingerprint, thread_id, execution_id, resolved_model, "
            "message_present, status, state_root, sdk_agent_id) "
            "VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?)",
            (
                "parent-disp",
                fp,
                req.thread_id,
                req.execution_id,
                "composer-2.5",
                "failed",
                str(state_path),
                "agent-parent",
            ),
        )
    assert (
        resume_eligibility_reason(ledger, parent_id="parent-disp")
        == "state_root_absent_on_disk"
    )


def test_completed_parent_eligible_with_store(tmp_path: Path) -> None:
    store = tmp_path / "store"
    store.mkdir()
    (store / "agent.db").write_text("x")
    _insert_parent_row(status="completed", state_root=str(store))
    ledger = CursorDispatchLedger.instance()
    assert resume_eligibility_reason(ledger, parent_id="parent-disp") is None


def test_cancelled_parent_eligible_with_store(tmp_path: Path) -> None:
    store = tmp_path / "store"
    store.mkdir()
    (store / "agent.db").write_text("x")
    _insert_parent_row(status="cancelled", state_root=str(store))
    ledger = CursorDispatchLedger.instance()
    assert resume_eligibility_reason(ledger, parent_id="parent-disp") is None


def test_reject_resume_ineligible_envelope() -> None:
    child = _req(resume_of="missing-parent")
    response = reject_resume_if_ineligible(child)
    assert response is not None
    body = json.loads(response.body.decode())
    assert body["code"] == "CURSOR_RESUME_INELIGIBLE"
    assert body["data"]["reason"] == "parent_missing"
    assert body["retryable"] is False


def test_timeout_retain_blocks_prune(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_repo = tmp_path / "repo"
    source_repo.mkdir()
    wt_path = tmp_path / "wt"
    wt_path.mkdir()
    register_dispatch_worktree(
        source_repo=source_repo,
        dispatch_id="parent-disp",
        worktree_path=wt_path,
        branch_name="cursor-sdk/test",
        branch_point="abc123",
    )
    _insert_parent_row(
        dispatch_id="parent-disp",
        state_root=str(tmp_path / "state"),
        record_json={"timeout_retain": True},
        terminal_at=(datetime.now(UTC) - timedelta(seconds=10)).isoformat(),
    )
    monkeypatch.setenv("CURSOR_SDK_TIMEOUT_RETAIN_S", "3600")
    assert timeout_retain_active(dispatch_id="parent-disp")
    result = prune_dispatch_worktree(
        dispatch_id="parent-disp",
        source_repo=source_repo,
    )
    assert result.pruned is False
    assert lookup_dispatch_worktree(dispatch_id="parent-disp") is not None


def test_non_timeout_failed_still_prunes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_repo = tmp_path / "repo"
    source_repo.mkdir()
    (source_repo / ".git").mkdir()
    wt_path = tmp_path / "wt"
    wt_path.mkdir()
    register_dispatch_worktree(
        source_repo=source_repo,
        dispatch_id="fail-disp",
        worktree_path=wt_path,
        branch_name="cursor-sdk/fail",
        branch_point="abc123",
    )
    _insert_parent_row(
        dispatch_id="fail-disp",
        state_root=str(tmp_path / "state"),
        record_json={},
        terminal_at=datetime.now(UTC).isoformat(),
    )
    monkeypatch.setattr(
        "services.git_integration_worker.cursor_sdk_worktree_prune.subprocess.run",
        lambda *args, **kwargs: MagicMock(returncode=0, stdout="", stderr=""),
    )
    monkeypatch.setattr(
        "services.git_integration_worker.cursor_sdk_worktree_prune.is_worktree_dirty",
        lambda _path: False,
    )
    monkeypatch.setattr(
        "services.git_integration_worker.cursor_sdk_worktree_prune.branch_state",
        lambda *args, **kwargs: MagicMock(
            safe_to_delete=True, commits_ahead=0, head_sha="deadbeef"
        ),
    )
    assert not timeout_retain_active(dispatch_id="fail-disp")
    result = prune_dispatch_worktree(
        dispatch_id="fail-disp",
        source_repo=source_repo,
    )
    assert result.pruned is True


def test_parent_row_byte_stable_after_child_admit() -> None:
    _insert_parent_row(
        record_json={"note": "stable"},
        terminal_at=datetime.now(UTC).isoformat(),
    )
    ledger = CursorDispatchLedger.instance()
    with ledger._connect() as conn:
        before = conn.execute(
            "SELECT * FROM cursor_sdk_dispatches WHERE dispatch_id=?",
            ("parent-disp",),
        ).fetchone()
        before_blob = dict(before)

    child = _req(dispatch_id="child-disp", resume_of="parent-disp")
    fp = ledger.fingerprint(child)
    from services.git_integration_worker.models.cursor_api import CursorDispatchResponse

    ledger.admit(
        req=child,
        fingerprint=fp,
        execution_id=child.execution_id,
        caller_agent=None,
        resolved_model="composer-2.5",
        admission=CursorDispatchResponse(
            admitted=True,
            dispatch_id=child.dispatch_id,
            thread_id=child.thread_id,
            model_id="composer-2.5",
        ),
    )
    with ledger._connect() as conn:
        after = conn.execute(
            "SELECT * FROM cursor_sdk_dispatches WHERE dispatch_id=?",
            ("parent-disp",),
        ).fetchone()
        after_blob = dict(after)
    assert before_blob == after_blob


def test_lane_worktree_reuse_updates_last_dispatch(tmp_path: Path) -> None:
    source_repo = tmp_path / "repo"
    source_repo.mkdir()
    wt_path = tmp_path / "wt-lane"
    wt_path.mkdir()
    register_dispatch_worktree(
        source_repo=source_repo,
        dispatch_id="parent-disp",
        worktree_path=wt_path,
        branch_name="cursor-sdk/lane-t-reuse",
        branch_point="abc",
        thread_id="t-reuse",
    )
    touch_lane_worktree_dispatch(
        source_repo=source_repo,
        thread_id="t-reuse",
        dispatch_id="child-disp",
    )
    child = lookup_dispatch_worktree(
        dispatch_id="child-disp",
        source_repo=source_repo,
    )
    assert child is not None
    assert child.worktree_path == wt_path
    assert child.thread_id == "t-reuse"
    from services.git_integration_worker.cursor_sdk_worktree_registry import (
        lookup_lane_worktree,
    )

    lane = lookup_lane_worktree(thread_id="t-reuse", source_repo=source_repo)
    assert lane is not None
    assert lane.last_dispatch_id == "child-disp"


def test_start_or_resume_agent_branches() -> None:
    from cursor_sdk.types import LocalSendOptions, ModelSelection, SendOptions

    from services.git_integration_worker.cursor_sdk_resume import ResumeRunContext

    client = MagicMock()
    resume_agent = MagicMock(return_value=MagicMock(agent_id="agent-1"))
    create_agent = MagicMock(return_value=MagicMock(agent_id="agent-2"))
    client.resume_agent = resume_agent
    client.create_agent = create_agent
    run = MagicMock(id="run-1")
    resume_send = MagicMock(return_value=run)
    create_send = MagicMock(return_value=run)
    resume_agent.return_value.send = resume_send
    create_agent.return_value.send = create_send
    model = ModelSelection(id="grok-4.5", params=[])
    options = MagicMock(model=model)

    ctx = ResumeRunContext(
        resume_of="parent",
        state_root="/tmp/state",
        sdk_agent_id="agent-parent",
    )
    agent, got_run = start_or_resume_agent(
        client=client,
        agent_options=options,
        prompt="continue",
        resume_ctx=ctx,
    )
    resume_agent.assert_called_once_with("agent-parent", options)
    create_agent.assert_not_called()
    resume_send.assert_called_once_with(
        "continue",
        SendOptions(model=model, local=LocalSendOptions(force=True)),
    )
    assert got_run is run

    create_agent.reset_mock()
    resume_agent.reset_mock()
    resume_send.reset_mock()
    create_send.reset_mock()
    start_or_resume_agent(
        client=client,
        agent_options=options,
        prompt="fresh",
        resume_ctx=None,
    )
    create_agent.assert_called_once_with(options)
    resume_agent.assert_not_called()
    create_send.assert_called_once_with("fresh")


def test_load_resume_run_context() -> None:
    _insert_parent_row()
    ledger = CursorDispatchLedger.instance()
    child = _req(dispatch_id="child-disp", resume_of="parent-disp")
    fp = ledger.fingerprint(child)
    from services.git_integration_worker.models.cursor_api import CursorDispatchResponse

    ledger.admit(
        req=child,
        fingerprint=fp,
        execution_id=child.execution_id,
        caller_agent=None,
        resolved_model="composer-2.5",
        admission=CursorDispatchResponse(
            admitted=True,
            dispatch_id=child.dispatch_id,
            thread_id=child.thread_id,
            model_id="composer-2.5",
        ),
    )
    ctx = load_resume_run_context(dispatch_id="child-disp")
    assert ctx is not None
    assert ctx.resume_of == "parent-disp"
    assert ctx.sdk_agent_id == "agent-parent"


def test_empty_state_root_dir_eligible_via_home_store(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Empty bridge-state column + HOME sdk-agent-store → eligible; store rewritten."""
    homes_root = tmp_path / "homes"
    monkeypatch.setenv("CURSOR_DISPATCH_HOME_ROOT", str(homes_root))
    parent_id = "parent-empty-bridge"
    empty_bridge = tmp_path / "empty-bridge-state"
    empty_bridge.mkdir()
    parent_home = dispatch_home_path(parent_id)
    store = (
        parent_home
        / ".cursor"
        / "projects"
        / "mnt-torus-projects-repo"
        / "sdk-agent-store"
    )
    store.mkdir(parents=True, exist_ok=True)
    (store / "agents.db").write_text("x")

    ledger = CursorDispatchLedger.instance()
    req = _req(dispatch_id=parent_id, message="parent")
    fp = ledger.fingerprint(req)
    with ledger._connect() as conn:
        conn.execute(
            "INSERT INTO cursor_sdk_dispatches "
            "(dispatch_id, fingerprint, thread_id, execution_id, resolved_model, "
            "message_present, status, state_root, sdk_agent_id) "
            "VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?)",
            (
                parent_id,
                fp,
                req.thread_id,
                req.execution_id,
                "composer-2.5",
                "completed",
                str(empty_bridge),
                "agent-parent",
            ),
        )

    assert resume_eligibility_reason(ledger, parent_id=parent_id) is None

    child = _req(dispatch_id="child-resume", resume_of=parent_id)
    child_fp = ledger.fingerprint(child)
    from services.git_integration_worker.models.cursor_api import CursorDispatchResponse

    ledger.admit(
        req=child,
        fingerprint=child_fp,
        execution_id=child.execution_id,
        caller_agent=None,
        resolved_model="composer-2.5",
        admission=CursorDispatchResponse(
            admitted=True,
            dispatch_id=child.dispatch_id,
            thread_id=child.thread_id,
            model_id="composer-2.5",
        ),
    )
    ctx = load_resume_run_context(dispatch_id="child-resume")
    assert ctx is not None
    assert ctx.state_root == str(store)

    record_resolved_store_roots(
        parent_id=parent_id,
        child_id="child-resume",
        parent_state_root=str(empty_bridge),
    )
    with ledger._connect() as conn:
        parent_row = conn.execute(
            "SELECT state_root FROM cursor_sdk_dispatches WHERE dispatch_id=?",
            (parent_id,),
        ).fetchone()
        child_row = conn.execute(
            "SELECT state_root FROM cursor_sdk_dispatches WHERE dispatch_id=?",
            ("child-resume",),
        ).fetchone()
    assert parent_row["state_root"] == str(store)
    assert child_row["state_root"] == str(store)


def test_resume_of_bridge_death_parent_exempts_work_key_409(
    tmp_path: Path,
) -> None:
    """AC-S1-F2: resume_of parent with bridge_read_timeout + resume_eligible admits."""
    from services.git_integration_worker.models.cursor_api import CursorDispatchResponse

    work_key = "todo:dispatch-substrate-v2-s1"
    store = tmp_path / "store"
    store.mkdir()
    (store / "agent.db").write_text("x")
    ledger = CursorDispatchLedger.instance()
    parent_req = _req(dispatch_id="parent-bridge", message="parent")
    parent_fp = ledger.fingerprint(parent_req)
    with ledger._connect() as conn:
        conn.execute(
            "INSERT INTO cursor_sdk_dispatches "
            "(dispatch_id, fingerprint, thread_id, execution_id, resolved_model, "
            "message_present, status, work_key, state_root, sdk_agent_id, "
            "terminal_status, record_json) "
            "VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?)",
            (
                "parent-bridge",
                parent_fp,
                parent_req.thread_id,
                parent_req.execution_id,
                "composer-2.5",
                "running",
                work_key,
                str(store),
                "agent-parent",
                "failed",
                json.dumps(
                    {
                        "resume_eligible": True,
                        "bridge_death_degraded_reason": "bridge_read_timeout",
                    }
                ),
            ),
        )

    child = _req(
        dispatch_id="child-bridge-resume",
        resume_of="parent-bridge",
        work_key=work_key,
    )
    child_fp = ledger.fingerprint(child)
    ledger.admit(
        req=child,
        fingerprint=child_fp,
        execution_id=child.execution_id,
        caller_agent=None,
        resolved_model="composer-2.5",
        admission=CursorDispatchResponse(
            admitted=True,
            dispatch_id=child.dispatch_id,
            thread_id=child.thread_id,
            model_id="composer-2.5",
        ),
        work_key=work_key,
    )


def test_bridge_death_resume_eligible_while_parent_running(
    tmp_path: Path,
) -> None:
    store = tmp_path / "store"
    store.mkdir()
    (store / "agent.db").write_text("x")
    _insert_parent_row(
        status="running",
        state_root=str(store),
        record_json={
            "resume_eligible": True,
            "bridge_death_degraded_reason": "bridge_read_timeout",
        },
    )
    ledger = CursorDispatchLedger.instance()
    assert resume_eligibility_reason(ledger, parent_id="parent-disp") is None


def test_multi_hop_resume_of_finds_ancestor_home_store(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A→B→C chain: B has empty bridge-state; C resolves store via A HOME."""
    homes_root = tmp_path / "homes"
    monkeypatch.setenv("CURSOR_DISPATCH_HOME_ROOT", str(homes_root))
    monkeypatch.setattr(cursor_home, "_DISPATCH_HOME_ROOT", homes_root)
    empty_bridge = tmp_path / "empty-bridge"
    empty_bridge.mkdir()

    dispatch_a = "dispatch-a-create"
    dispatch_b = "dispatch-b-hop"
    dispatch_c = "dispatch-c-resume"

    store = (
        dispatch_home_path(dispatch_a)
        / ".cursor"
        / "projects"
        / "mnt-torus-projects-repo"
        / "sdk-agent-store"
    )
    store.mkdir(parents=True, exist_ok=True)
    (store / "agents.db").write_text("x")

    ledger = CursorDispatchLedger.instance()
    _insert_parent_row(
        dispatch_id=dispatch_a,
        status="completed",
        state_root=str(store),
        sdk_agent_id="agent-a",
    )

    req_b = _req(dispatch_id=dispatch_b, message="hop-b")
    fp_b = ledger.fingerprint(req_b)
    with ledger._connect() as conn:
        conn.execute(
            "INSERT INTO cursor_sdk_dispatches "
            "(dispatch_id, fingerprint, thread_id, execution_id, resolved_model, "
            "message_present, status, state_root, sdk_agent_id, resume_of) "
            "VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?)",
            (
                dispatch_b,
                fp_b,
                req_b.thread_id,
                req_b.execution_id,
                "composer-2.5",
                "completed",
                str(empty_bridge),
                "agent-b",
                dispatch_a,
            ),
        )

    assert resume_eligibility_reason(ledger, parent_id=dispatch_b) is None

    child = _req(dispatch_id=dispatch_c, resume_of=dispatch_b)
    child_fp = ledger.fingerprint(child)
    from services.git_integration_worker.models.cursor_api import CursorDispatchResponse

    ledger.admit(
        req=child,
        fingerprint=child_fp,
        execution_id=child.execution_id,
        caller_agent=None,
        resolved_model="composer-2.5",
        admission=CursorDispatchResponse(
            admitted=True,
            dispatch_id=child.dispatch_id,
            thread_id=child.thread_id,
            model_id="composer-2.5",
        ),
    )
    ctx = load_resume_run_context(dispatch_id=dispatch_c)
    assert ctx is not None
    assert ctx.resume_of == dispatch_b
    assert ctx.sdk_agent_id == "agent-b"
    assert ctx.state_root == str(store)

    record_resolved_store_roots(
        parent_id=dispatch_b,
        child_id=dispatch_c,
        parent_state_root=str(empty_bridge),
    )
    with ledger._connect() as conn:
        b_row = conn.execute(
            "SELECT state_root FROM cursor_sdk_dispatches WHERE dispatch_id=?",
            (dispatch_b,),
        ).fetchone()
        c_row = conn.execute(
            "SELECT state_root FROM cursor_sdk_dispatches WHERE dispatch_id=?",
            (dispatch_c,),
        ).fetchone()
    assert b_row["state_root"] == str(store)
    assert c_row["state_root"] == str(store)

    stray = (
        dispatch_home_path(dispatch_b)
        / ".cursor"
        / "projects"
        / "mnt-torus-projects-repo"
        / "sdk-agent-store"
    )
    stray.mkdir(parents=True, exist_ok=True)
    assert resolve_store_bearing_dispatch_id(parent_id=dispatch_b) == dispatch_a
    assert resolve_store_bearing_dispatch_id(parent_id=dispatch_c) == dispatch_a


def test_lineage_past_hop_cap_resolves_owning_home(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 13-link resume_of chain still resolves the ancestor HOME that holds the store."""
    homes_root = tmp_path / "homes"
    monkeypatch.setenv("CURSOR_DISPATCH_HOME_ROOT", str(homes_root))
    monkeypatch.setattr(cursor_home, "_DISPATCH_HOME_ROOT", homes_root)
    store = (
        dispatch_home_path("dispatch-a")
        / ".cursor"
        / "projects"
        / "mnt-torus-projects-repo"
        / "sdk-agent-store"
    )
    store.mkdir(parents=True)
    (store / "agents.db").write_text("x")

    chain = ["dispatch-a", *[f"hop-{i:02d}" for i in range(12, -1, -1)]]
    _insert_parent_row(
        dispatch_id="dispatch-a",
        status="completed",
        state_root=str(store),
        sdk_agent_id="agent-dispatch-a",
    )
    for child_id, ancestor_id in zip(chain[1:], chain[:-1], strict=True):
        _insert_parent_row(
            dispatch_id=child_id,
            status="completed",
            state_root=str(store),
            sdk_agent_id=f"agent-{child_id}",
            resume_of=ancestor_id,
        )

    parent_id = "hop-00"
    emitted: list[object] = []
    monkeypatch.setattr(
        "services.git_integration_worker.cursor_sdk_resume_store_events.emit_frontier_event",
        lambda event: emitted.append(event),
    )
    assert resolve_store_bearing_dispatch_id(parent_id=parent_id) == "dispatch-a"
    assert len(emitted) == 1
    event = emitted[0]
    assert event.signal == "giw.resume.store.owner.resolved"
    assert event.payload["mode"] == "home_contained"
    assert event.payload["owner_dispatch_id"] == "dispatch-a"
    assert event.payload["parent_id"] == parent_id


def test_resume_lineage_cycle_and_self_link_stop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A two-cycle and a self-link stop on the seen guard and still return."""
    homes_root = tmp_path / "homes"
    monkeypatch.setenv("CURSOR_DISPATCH_HOME_ROOT", str(homes_root))
    monkeypatch.setattr(cursor_home, "_DISPATCH_HOME_ROOT", homes_root)
    _insert_parent_row(dispatch_id="X", state_root=None, resume_of="Y")
    _insert_parent_row(dispatch_id="Y", state_root=None, resume_of="X")
    ledger = CursorDispatchLedger.instance()
    assert [d for d, _ in _iter_resume_lineage(ledger, start_id="X")] == ["X", "Y"]
    assert resolve_store_bearing_dispatch_id(parent_id="X") == "X"
    _insert_parent_row(dispatch_id="S", state_root=None, resume_of="S")
    assert [d for d, _ in _iter_resume_lineage(ledger, start_id="S")] == ["S"]


def test_resume_retain_blocks_prune_for_completed_conductor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_repo = tmp_path / "repo"
    source_repo.mkdir()
    wt_path = tmp_path / "wt"
    wt_path.mkdir()
    register_dispatch_worktree(
        source_repo=source_repo,
        dispatch_id="parent-disp",
        worktree_path=wt_path,
        branch_name="cursor-sdk/test",
        branch_point="abc123",
    )
    store = tmp_path / "state"
    _insert_parent_row(
        dispatch_id="parent-disp",
        status="completed",
        state_root=str(store),
        record_json={"resume_retain": True},
        terminal_at=(datetime.now(UTC) - timedelta(seconds=10)).isoformat(),
    )
    monkeypatch.setenv("CURSOR_SDK_TIMEOUT_RETAIN_S", "3600")
    assert resume_retain_active(dispatch_id="parent-disp")
    assert dispatch_retain_active(dispatch_id="parent-disp")
    result = prune_dispatch_worktree(
        dispatch_id="parent-disp",
        source_repo=source_repo,
    )
    assert result.pruned is False


def test_closeout_qualifies_for_resume_retain() -> None:
    assert closeout_qualifies_for_resume_retain(
        closeout_body="status: complete\nstop: ROW_PINNED",
    )
    assert closeout_qualifies_for_resume_retain(
        closeout_body="status: complete",
        packet_kind="conductor",
    )
    assert not closeout_qualifies_for_resume_retain(
        closeout_body="status: complete",
    )


def test_persist_resume_retain_merges_record_json() -> None:
    _insert_parent_row(record_json={"existing": True})
    persist_resume_retain(dispatch_id="parent-disp")
    with _connect() as conn:
        row = conn.execute(
            "SELECT record_json FROM cursor_sdk_dispatches WHERE dispatch_id=?",
            ("parent-disp",),
        ).fetchone()
    data = json.loads(row["record_json"])
    assert data["resume_retain"] is True
    assert data["existing"] is True


def test_persist_timeout_retain_merges_record_json() -> None:
    _insert_parent_row(record_json={"existing": True})
    persist_timeout_retain(dispatch_id="parent-disp")
    with _connect() as conn:
        row = conn.execute(
            "SELECT record_json FROM cursor_sdk_dispatches WHERE dispatch_id=?",
            ("parent-disp",),
        ).fetchone()
    data = json.loads(row["record_json"])
    assert data["timeout_retain"] is True
    assert data["resume_retain"] is True
    assert data["existing"] is True


def test_build_run_model_readback_fields_with_observed_model() -> None:
    from cursor_sdk.types import AgentOptions, ModelSelection

    requested = ModelSelection(id="grok-4.5", params=[])
    options = AgentOptions(agent_id="a1", model=requested, local=True)
    observed = ModelSelection(id="grok-4.5", params=[])
    result = MagicMock(model=observed)
    fields = build_run_model_readback_fields(agent_options=options, result=result)
    assert fields["model_requested"] == {"id": "grok-4.5", "params": []}
    assert fields["model_observed"] == {"id": "grok-4.5", "params": []}
    assert fields["model_observed_source"] == "sdk:RunResult.model"


def test_build_run_model_readback_fields_absent_model() -> None:
    from cursor_sdk.types import AgentOptions, ModelSelection

    options = AgentOptions(
        agent_id="a1", model=ModelSelection(id="composer-2.5", params=[]), local=True
    )
    result = MagicMock(model=None)
    fields = build_run_model_readback_fields(agent_options=options, result=result)
    assert fields["model_observed"] == "unknown"
    assert fields["model_observed_source"] == "none"


def test_merge_model_readback_into_closeout_body() -> None:
    closeout = json.dumps({"schema_version": 1, "status": "complete", "summary": "x"})
    merged = merge_model_readback_into_closeout_body(
        closeout,
        model_requested={"id": "grok-4.5", "params": []},
        model_observed={"id": "composer-2.5", "params": []},
        model_observed_source="sdk:RunResult.model",
    )
    payload = json.loads(merged)
    assert payload["model_requested"]["id"] == "grok-4.5"
    assert payload["model_observed"]["id"] == "composer-2.5"
    assert payload["model_observed_source"] == "sdk:RunResult.model"
    record = model_readback_from_record(payload)
    assert record is not None
    assert record["model_observed"]["id"] == "composer-2.5"


def test_emit_run_model_readback_mismatch_event(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[Event] = []

    def _capture(event: Event) -> None:
        captured.append(event)

    monkeypatch.setattr(
        "services.git_integration_worker.cursor_sdk_resume.emit_frontier_event",
        _capture,
    )
    readback = {
        "model_requested": {"id": "grok-4.5", "params": []},
        "model_observed": {"id": "composer-2.5", "params": []},
        "model_observed_source": "sdk:RunResult.model",
    }
    emit_run_model_readback_mismatch_event(
        dispatch_id="d1",
        thread_id="t1",
        readback=readback,
        execution_id="e1",
    )
    assert len(captured) == 1
    assert captured[0].signal == "giw.resume.run.model_readback_mismatch"
    mismatch = ResumeRunModelReadbackMismatch(
        dispatch_id="d1",
        thread_id="t1",
        model_requested=readback["model_requested"],
        model_observed=readback["model_observed"],
        model_observed_source="sdk:RunResult.model",
        execution_id="e1",
    )
    assert captured[0].payload == mismatch.payload


def test_run_sdk_sync_completes_when_model_readback_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from services.git_integration_worker.routes.cursor_sdk import SdkRunAbortedError
    from services.git_integration_worker.tests.conftest import _ctx

    route_mod = _install_fake_bridge_run_sdk_sync(monkeypatch, tmp_path)
    monkeypatch.setattr(
        route_mod,
        "build_run_model_readback_fields",
        lambda **_kw: (_ for _ in ()).throw(RuntimeError("readback boom")),
    )
    dispatch_id = "readback-abort-guard"
    _admit_running_dispatch(dispatch_id)
    outcome = route_mod._run_sdk_sync(
        ctx=_ctx(
            route_mod._CONFIG.source_repo,
            dispatch_id=dispatch_id,
            thread_id="thread-resume",
            dispatch_workspace=route_mod._CONFIG.dispatch_workspace,
        ),
        prompt="hello",
        config_model_id="cursor/composer-2.5",
        selection_overrides=None,
        resolved_model="composer-2.5",
        gate_loop=MagicMock(),
    )
    assert isinstance(outcome, SdkRunOutcome)
    assert not isinstance(outcome, SdkRunAbortedError)
    assert outcome.status == "finished"


def test_run_sdk_sync_writes_model_readback_to_record_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cursor_sdk.types import ModelSelection

    from services.git_integration_worker.tests.conftest import _ctx

    observed = ModelSelection(id="grok-4.5", params=[])
    route_mod = _install_fake_bridge_run_sdk_sync(
        monkeypatch, tmp_path, result_model=observed
    )
    dispatch_id = "readback-record-disp"
    _admit_running_dispatch(dispatch_id)
    route_mod._run_sdk_sync(
        ctx=_ctx(
            route_mod._CONFIG.source_repo,
            dispatch_id=dispatch_id,
            thread_id="thread-resume",
            dispatch_workspace=route_mod._CONFIG.dispatch_workspace,
        ),
        prompt="hello",
        config_model_id="cursor/composer-2.5",
        selection_overrides=None,
        resolved_model="composer-2.5",
        gate_loop=MagicMock(),
    )
    with _connect() as conn:
        row = conn.execute(
            "SELECT record_json FROM cursor_sdk_dispatches WHERE dispatch_id=?",
            (dispatch_id,),
        ).fetchone()
    assert row is not None
    data = json.loads(row["record_json"])
    assert data["model_requested"] == {"id": "grok-4.5", "params": []}
    assert data["model_observed"] == {"id": "grok-4.5", "params": []}
    assert data["model_observed_source"] == "sdk:RunResult.model"


@pytest.mark.asyncio
async def test_deliver_sdk_closeout_survives_record_readback_load_raise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from implement_admission.spec import CloseoutStatus

    from services.git_integration_worker.cursor_sdk_closeout.closeout_records import (
        CloseoutDelivery,
    )
    from services.git_integration_worker.routes import cursor_sdk as route_mod

    dispatch_id = "closeout-readback-disp"
    _admit_running_dispatch(dispatch_id)
    req = _req(dispatch_id=dispatch_id, execution_id=f"exec-{dispatch_id}")

    async def _prep(**_kw: Any) -> CloseoutDelivery:
        return CloseoutDelivery(
            body=json.dumps({"schema_version": 1, "status": "complete"}),
            sidecar_ref="cortex://notes/example.md",
            sidecar_path=tmp_path / "sidecar.md",
            full_result_bytes=20,
            closeout_status=CloseoutStatus.COMPLETE,
        )

    monkeypatch.setattr(route_mod, "prepare_closeout_delivery_async", _prep)
    monkeypatch.setattr(
        "services.git_integration_worker.cursor_sdk_closeout.conductor_closeout_pager."
        "page_conductor_silence",
        AsyncMock(),
    )
    monkeypatch.setattr(route_mod, "emit_implement_closeout_trigger", AsyncMock())
    monkeypatch.setattr(
        CursorDispatchLedger,
        "read_wt_baseline",
        lambda self, **_kw: {"files": {}, "codes": {}},
    )
    monkeypatch.setattr(
        route_mod, "release_or_restore_for_child", AsyncMock(return_value="released")
    )
    monkeypatch.setattr(route_mod, "maybe_prune_worktree_on_terminal", lambda **_kw: None)
    monkeypatch.setattr(route_mod, "_promote_queued_for_lease", AsyncMock())
    monkeypatch.setattr(route_mod, "merge_conductor_closeout_hop_authority", lambda **_k: None)
    monkeypatch.setattr(route_mod, "_terminate_link", AsyncMock())
    monkeypatch.setattr(route_mod, "emit_sdk_worker_completed", lambda **_k: None)

    load_calls = {"n": 0}

    def _boom_first_merge_load(**_kw: object) -> str:
        load_calls["n"] += 1
        if load_calls["n"] == 1:
            raise RuntimeError("record load boom")
        return "{}"

    monkeypatch.setattr(
        route_mod, "_load_dispatch_record_json_sync", _boom_first_merge_load
    )

    bus = AsyncMock()
    bus.reply = AsyncMock(return_value=MagicMock(status_code=201, body={"turn_number": 1}))

    await route_mod._deliver_sdk_closeout(
        req=req,
        source_repo=tmp_path / "repo",
        outcome=SdkRunOutcome(
            body="status: complete\n",
            status="finished",
            duration_ms=1,
            tool_call_count=0,
        ),
        degraded_reason=None,
        bus=bus,
        reply_to="dispatch",
        work_item_ref=None,
        controller=_work_controller(),
    )
    bus.reply.assert_awaited()
    with _connect() as conn:
        row = conn.execute(
            "SELECT status FROM cursor_sdk_dispatches WHERE dispatch_id=?",
            (dispatch_id,),
        ).fetchone()
    assert row is not None
    assert row["status"] == "completed"


def test_resume_of_unprobed_model_refused_at_admit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from dataclasses import replace

    import cursor_capabilities
    import cursor_capabilities.cursor_capabilities as cap_mod

    store = tmp_path / "parent-store"
    _insert_parent_row(dispatch_id="parent-disp", state_root=str(store))
    cap = cap_mod.CURSOR_MODEL_CAPABILITIES["composer-2.5"]
    unprobed = {
        **cap_mod.CURSOR_MODEL_CAPABILITIES,
        "composer-2.5": replace(cap, probed_at=None),
    }
    monkeypatch.setattr(cap_mod, "CURSOR_MODEL_CAPABILITIES", unprobed)
    monkeypatch.setattr(cursor_capabilities, "CURSOR_MODEL_CAPABILITIES", unprobed)
    bridge = MagicMock()
    monkeypatch.setattr(
        "services.git_integration_worker.routes.cursor_sdk.launch_sdk_bridge",
        bridge,
    )
    client = TestClient(create_app())
    response = client.post(
        "/api/v1/cursor/dispatch",
        json={
            "thread_id": "thread-resume",
            "model": "cursor/composer-2.5",
            "dispatch_id": "child-unprobed",
            "execution_id": "exec-child-unprobed",
            "message": "resume",
            "resume_of": "parent-disp",
        },
    )
    assert response.status_code == 422
    assert response.json()["code"] == "CURSOR_MODEL_UNPROBED"
    bridge.assert_not_called()


def test_resume_admission_http_422(client: TestClient | None = None) -> None:
    app = create_app()
    client = TestClient(app)
    response = client.post(
        "/api/v1/cursor/dispatch",
        json={
            "thread_id": "t",
            "model": "cursor/composer-2.5",
            "dispatch_id": "child-http",
            "execution_id": "exec-child-http",
            "message": "resume me",
            "resume_of": "missing-parent",
        },
    )
    assert response.status_code == 422
    body = response.json()
    assert body["code"] == "CURSOR_RESUME_INELIGIBLE"


def test_resumed_event_factory_payload() -> None:
    event = FrontierSdkWorkerResumed(
        dispatch_id="child",
        resume_of="parent",
        sdk_agent_id="agent-1",
        state_root="/tmp/state",
        thread_id="t1",
        execution_id="e1",
    )
    assert event.signal == "frontier.sdk.worker.resumed"
    assert event.payload["dispatch_id"] == "child"
    assert event.payload["resume_of"] == "parent"
    assert event.role == "observation"


def test_timeout_retain_default_matches_home_retention(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CURSOR_SDK_TIMEOUT_RETAIN_S", raising=False)
    monkeypatch.setenv("CURSOR_DISPATCH_HOME_RETENTION_DAYS", "7")
    assert cursor_sdk_timeout_retain_s() == 7 * 86400


def _insert_discard_parent(
    tmp_path: Path,
    *,
    dispatch_id: str = "discard-parent",
    record_json: dict | None = None,
) -> None:
    store = tmp_path / f"store-{dispatch_id}"
    store.mkdir(parents=True, exist_ok=True)
    (store / "agent.db").write_text("x")
    ledger = CursorDispatchLedger.instance()
    req = _req(dispatch_id=dispatch_id, message="parent")
    fp = ledger.fingerprint(req)
    payload = dict(record_json or {})
    with ledger._connect() as conn:
        conn.execute(
            "INSERT INTO cursor_sdk_dispatches "
            "(dispatch_id, fingerprint, thread_id, execution_id, resolved_model, "
            "message_present, status, record_json, state_root, sdk_agent_id, "
            "terminal_status, park_kind, parked_at) "
            "VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?)",
            (
                dispatch_id,
                fp,
                req.thread_id,
                req.execution_id,
                "composer-2.5",
                "cancelled",
                json.dumps(payload),
                str(store),
                "agent-parent",
                "cancelled",
                "cancel_discard",
                datetime.now(UTC).isoformat(),
            ),
        )


def test_resume_of_discard_parent_parent_discarded_422(
    tmp_path: Path,
) -> None:
    """MP4: discard parent with store + agent id is not resumable."""
    _insert_discard_parent(tmp_path)
    ledger = CursorDispatchLedger.instance()
    with ledger._connect() as conn:
        before = dict(
            conn.execute(
                "SELECT * FROM cursor_sdk_dispatches WHERE dispatch_id=?",
                ("discard-parent",),
            ).fetchone()
        )
    child = _req(dispatch_id="child-discard", resume_of="discard-parent")
    response = reject_resume_if_ineligible(child)
    assert response is not None
    body = json.loads(response.body.decode())
    assert body["code"] == "CURSOR_RESUME_INELIGIBLE"
    assert body["data"]["reason"] == "parent_discarded"
    with ledger._connect() as conn:
        after = dict(
            conn.execute(
                "SELECT * FROM cursor_sdk_dispatches WHERE dispatch_id=?",
                ("discard-parent",),
            ).fetchone()
        )
    assert before == after


def test_restart_park_then_discard_strips_resume_retain(tmp_path: Path) -> None:
    """MP4: mark_parked(cancel_discard) converges away restart resume_retain."""
    from services.git_integration_worker.cursor_sdk_park_ledger import (
        PARK_KIND_DISCARD,
        PARK_KIND_RESTART,
        mark_parked,
    )

    ledger = CursorDispatchLedger.instance()
    req = _req(dispatch_id="park-then-discard", message="work")
    fp = ledger.fingerprint(req)
    with ledger._connect() as conn:
        conn.execute(
            "INSERT INTO cursor_sdk_dispatches "
            "(dispatch_id, fingerprint, thread_id, execution_id, resolved_model, "
            "message_present, status) "
            "VALUES (?, ?, ?, ?, ?, 1, ?)",
            (
                "park-then-discard",
                fp,
                req.thread_id,
                req.execution_id,
                "composer-2.5",
                "running",
            ),
        )
    common = {
        "dispatch_id": "park-then-discard",
        "intent_id": None,
        "drain_epoch": None,
        "actor": "op",
        "reason": "r",
        "requested_at": "2026-09-15T00:00:00+00:00",
        "tool_call_count": 0,
        "last_tool_calls": [],
        "sidecar_uri": None,
    }
    mark_parked(**common, method="run-budget", park_kind=PARK_KIND_RESTART)
    mark_parked(**common, method="idle_discard", park_kind=PARK_KIND_DISCARD)
    with ledger._connect() as conn:
        row = conn.execute(
            "SELECT record_json, park_kind FROM cursor_sdk_dispatches "
            "WHERE dispatch_id=?",
            ("park-then-discard",),
        ).fetchone()
    rec = json.loads(row["record_json"])
    assert row["park_kind"] == PARK_KIND_DISCARD
    assert "resume_retain" not in rec
    assert rec["park"]["prior_resume_retain"] is True


def test_resume_retain_inactive_for_discard_with_legacy_flag(tmp_path: Path) -> None:
    """MP4: resume_retain_active is False when park_kind is cancel_discard."""
    _insert_discard_parent(
        tmp_path,
        record_json={"resume_retain": True},
    )
    assert not resume_retain_active(dispatch_id="discard-parent")


def test_discard_harvest_emits_resume_ineligible(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """MP4: discard park partial harvest reports resume_eligible=false."""
    from services.git_integration_worker.cursor_sdk_closeout.bridge_death_harvest import (
        emit_partial_harvest_on_park,
        read_sidecar_payload,
    )

    monkeypatch.setattr(
        "services.git_integration_worker.cursor_sdk_closeout.bridge_death_harvest."
        "cortex_files_root",
        lambda: tmp_path / "cortex",
    )
    monkeypatch.setattr(
        "services.git_integration_worker.cursor_sdk_closeout.bridge_death_harvest."
        "emit_sdk_bridge_partial_harvest",
        lambda **_kw: None,
    )
    result = emit_partial_harvest_on_park(
        "disp-harvest-discard",
        thread_id="t-harvest",
        intent_id=None,
        method="idle_discard",
        tool_call_count=0,
    )
    assert result["resume_eligible"] is False
    uri = result["sidecar_uri"]
    assert uri is not None
    payload = read_sidecar_payload(uri)
    assert payload is not None
    assert payload["resume_eligible"] is False
    assert payload["degraded_reason"] == "discard"
    assert (payload.get("forensics") or {}).get("cause") == "discard"


def test_mark_parked_discard_leaves_timeout_retain(tmp_path: Path) -> None:
    """AC2.6': cancel_discard does not strip timeout_retain."""
    from services.git_integration_worker.cursor_sdk_park_ledger import (
        PARK_KIND_DISCARD,
        mark_parked,
    )

    ledger = CursorDispatchLedger.instance()
    req = _req(dispatch_id="timeout-discard", message="work")
    fp = ledger.fingerprint(req)
    with ledger._connect() as conn:
        conn.execute(
            "INSERT INTO cursor_sdk_dispatches "
            "(dispatch_id, fingerprint, thread_id, execution_id, resolved_model, "
            "message_present, status, record_json) "
            "VALUES (?, ?, ?, ?, ?, 1, ?, ?)",
            (
                "timeout-discard",
                fp,
                req.thread_id,
                req.execution_id,
                "composer-2.5",
                "running",
                json.dumps({"timeout_retain": True, "resume_retain": True}),
            ),
        )
    mark_parked(
        dispatch_id="timeout-discard",
        intent_id=None,
        drain_epoch=None,
        actor="op",
        reason="kill",
        requested_at="2026-09-15T00:00:00+00:00",
        method="idle_discard",
        tool_call_count=0,
        last_tool_calls=[],
        sidecar_uri=None,
        park_kind=PARK_KIND_DISCARD,
    )
    with ledger._connect() as conn:
        row = conn.execute(
            "SELECT record_json FROM cursor_sdk_dispatches WHERE dispatch_id=?",
            ("timeout-discard",),
        ).fetchone()
    rec = json.loads(row["record_json"])
    assert rec.get("timeout_retain") is True
    assert "resume_retain" not in rec


def test_release_success_clear_preserves_lease_key_and_clears_registry_pin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Residual 5: success release deletes registry, releases pin, does not clear lease_key."""
    import subprocess

    from services.git_integration_worker.cursor_sdk_worktree import (
        mint_dispatch_worktree,
    )
    from services.git_integration_worker.cursor_sdk_worktree_live_guard import (
        ledger_connection,
    )
    from services.git_integration_worker.cursor_sdk_worktree_lock import (
        lock_lane_worktree,
    )
    from services.git_integration_worker.cursor_sdk_worktree_registry import (
        ensure_worktree_schema,
        pin_lane_worktree,
    )
    from services.git_integration_worker.cursor_sdk_worktree_release import (
        ReleaseRefusal,
        ReleaseResult,
        release_lane_worktree,
    )

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(
        ["git", "init", "-b", "master"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.email", "t@example.com"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "t"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    (repo / "f").write_text("x\n")
    subprocess.run(["git", "add", "f"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    worktree_root = tmp_path / "worktrees"
    dispatch_id = "rel-r5"
    thread_id = "t-r5"
    wt = mint_dispatch_worktree(
        source_repo=repo,
        worktree_root=worktree_root,
        dispatch_id=dispatch_id,
        thread_id=thread_id,
    )
    lease_key = str(wt.resolve())
    lock_outcome = lock_lane_worktree(
        repo, wt, dispatch_id=dispatch_id, thread_id=thread_id
    )
    with ledger_connection() as conn:
        ensure_worktree_schema(conn)
        pin_lane_worktree(
            conn,
            source_repo=repo,
            thread_id=thread_id,
            dispatch_id=dispatch_id,
            worktree_path=wt,
            lock_reason=lock_outcome.lock_reason,
        )
    from services.git_integration_worker.models.cursor_api import CursorDispatchResponse

    ledger = CursorDispatchLedger.instance()
    req = _req(dispatch_id=dispatch_id, message="work")
    ledger.admit(
        req=req,
        fingerprint=ledger.fingerprint(req),
        execution_id=req.execution_id,
        caller_agent=None,
        resolved_model="composer-2.5",
        admission=CursorDispatchResponse(
            admitted=True,
            dispatch_id=dispatch_id,
            thread_id=thread_id,
            model_id="composer-2.5",
        ),
        lease_key=lease_key,
        source_repo=str(repo.resolve()),
    )
    ledger.mark_terminal(dispatch_id=dispatch_id, terminal_status="completed")
    with ledger._connect() as conn:
        lease_before = conn.execute(
            "SELECT lease_key FROM cursor_sdk_dispatches WHERE dispatch_id=?",
            (dispatch_id,),
        ).fetchone()["lease_key"]
    monkeypatch.setattr(
        "services.git_integration_worker.cursor_sdk_worktree_live_guard."
        "worktree_held_by_live_bridge",
        lambda **kwargs: None,
    )
    result = release_lane_worktree(
        source_repo=repo,
        dispatch_id=dispatch_id,
        reason="reap",
        allow_unharvested=True,
    )
    assert isinstance(result, ReleaseResult)
    assert result.released
    assert result.refusal is None
    assert not isinstance(result.refusal, ReleaseRefusal)
    with ledger._connect() as conn:
        lease_after = conn.execute(
            "SELECT lease_key FROM cursor_sdk_dispatches WHERE dispatch_id=?",
            (dispatch_id,),
        ).fetchone()["lease_key"]
        reg = conn.execute(
            "SELECT 1 FROM cursor_sdk_lane_worktrees "
            "WHERE source_repo=? AND thread_id=?",
            (str(repo.resolve()), thread_id),
        ).fetchone()
        pin = conn.execute(
            "SELECT released_at, release_reason FROM cursor_sdk_lane_worktree_pins "
            "WHERE source_repo=? AND thread_id=? AND dispatch_id=?",
            (str(repo.resolve()), thread_id, dispatch_id),
        ).fetchone()
    assert lease_before == lease_after == lease_key
    assert reg is None
    assert pin["released_at"] is not None


def test_release_refusal_not_registered_for_unregistered_worktree(
    tmp_path: Path,
) -> None:
    """ReleaseRefusal shape on refusal path: registry miss for an on-disk worktree dir."""
    import subprocess

    from services.git_integration_worker.cursor_sdk_worktree_release import (
        ReleaseRefusal,
        ReleaseResult,
        release_lane_worktree,
    )

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(
        ["git", "init", "-b", "master"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    result = release_lane_worktree(
        source_repo=repo,
        dispatch_id="not-in-registry",
        reason="unit_test",
    )
    assert isinstance(result, ReleaseResult)
    assert not result.released
    assert isinstance(result.refusal, ReleaseRefusal)
    assert result.refusal == ReleaseRefusal.NOT_REGISTERED
