"""Read-only cursor-sdk enforcement (tool-level + HOME sanitizer)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from cursor_sdk.types import AgentOptions, ModelSelection
from fastapi.testclient import TestClient

from services.git_integration_worker.app import create_app
from services.git_integration_worker.cursor_dispatch_ledger import (
    CursorDispatchLedger,
)
from services.git_integration_worker.cursor_home import (
    sanitize_read_only_dispatch_home,
)
from services.git_integration_worker.cursor_sdk_closeout import SdkRunOutcome
from services.git_integration_worker.cursor_sdk_context import (
    CURSOR_SDK_READ_ONLY_DISALLOWED_TOOLS,
    ULG_MCP_READ_ONLY_ENV,
    build_agent_options,
    build_mcp_servers,
    cursor_sdk_disallowed_tools,
    read_only_from_env,
)
from services.git_integration_worker.models.cursor_api import (
    CursorDispatchRequest,
    CursorDispatchResponse,
)
from services.git_integration_worker.tests.conftest import _ctx
from services.git_integration_worker.tests.test_cursor_sdk_route import (
    _dispatch_body,
    _make_controller,
    _sdk_outcome,
)


@pytest.fixture(autouse=True)
def _isolated_ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    CursorDispatchLedger._instance = None
    yield
    CursorDispatchLedger._instance = None


@pytest.fixture(autouse=True)
def _route_admit_stubs(monkeypatch: pytest.MonkeyPatch) -> None:
    from services.git_integration_worker.cursor_sdk_closeout import (
        worktree_baseline as wb_mod,
    )
    from services.git_integration_worker.cursor_sdk_context import (
        CursorApiKeyResolution,
    )
    from services.git_integration_worker.routes import cursor_sdk as route_mod

    monkeypatch.setattr(
        route_mod,
        "capture_wt_baseline_with_hashes",
        lambda *_a, **_k: {"admit_head": "deadbeef", "files": {}},
    )
    monkeypatch.setattr(wb_mod, "capture_wt_baseline", lambda *_a, **_k: {})
    monkeypatch.setattr(
        route_mod,
        "validate_dispatch_context",
        lambda *_a, **_k: {
            "setting_sources": ["projectSettings"],
            "mcp_bridge": "scripts/mcp-fastmcp-remote-bridge.py",
        },
    )
    monkeypatch.setattr(
        route_mod,
        "resolve_cursor_api_key",
        lambda *_a, **_k: CursorApiKeyResolution(provenance="env:CURSOR_API_KEY"),
    )


@pytest.fixture
def client() -> TestClient:
    return TestClient(create_app())


def _giw_source_repo() -> str:
    from services.git_integration_worker.config import load_config

    return str(load_config().source_repo)


def _stamp_read_only_parent(
    ledger: CursorDispatchLedger,
    *,
    dispatch_id: str,
    thread_id: str = "1558",
) -> None:
    req = CursorDispatchRequest(
        thread_id=thread_id,
        model="cursor/composer-2.5",
        dispatch_id=dispatch_id,
        execution_id=f"exec-{dispatch_id}",
        message="read-only parent",
        handoff_contract="consult",
        read_only=True,
    )
    ledger.admit(
        req=req,
        fingerprint=ledger.fingerprint(req),
        execution_id=req.execution_id,
        caller_agent="cursor",
        resolved_model="composer-2.5",
        admission=CursorDispatchResponse(
            admitted=True,
            dispatch_id=dispatch_id,
            thread_id=thread_id,
            model_id="m",
        ),
        contract="consult",
        source_repo=_giw_source_repo(),
        lease_key=_giw_source_repo(),
        work_key=f"wk-{dispatch_id}",
        identity_class="declared",
        read_only=True,
    )
    ledger.mark_running(dispatch_id=dispatch_id)


def _make_resume_eligible_parent(
    tmp_path: Path,
    ledger: CursorDispatchLedger,
    *,
    dispatch_id: str,
    read_only: bool,
    thread_id: str = "1558",
) -> Path:
    store = tmp_path / f"store-{dispatch_id}"
    store.mkdir(parents=True)
    (store / "agent.db").write_text("x")
    req = CursorDispatchRequest(
        thread_id=thread_id,
        model="cursor/composer-2.5",
        dispatch_id=dispatch_id,
        execution_id=f"exec-{dispatch_id}",
        message="resume parent",
        handoff_contract="consult",
        read_only=read_only,
    )
    fp = ledger.fingerprint(req)
    ledger.admit(
        req=req,
        fingerprint=fp,
        execution_id=req.execution_id,
        caller_agent="cursor",
        resolved_model="composer-2.5",
        admission=CursorDispatchResponse(
            admitted=True,
            dispatch_id=dispatch_id,
            thread_id=thread_id,
            model_id="m",
        ),
        contract="consult",
        source_repo=_giw_source_repo(),
        lease_key=f"{_giw_source_repo()}-{dispatch_id}",
        work_key=f"wk-{dispatch_id}",
        identity_class="declared",
        read_only=read_only,
    )
    with ledger._connect() as conn:
        conn.execute(
            "UPDATE cursor_sdk_dispatches SET status=?, terminal_status=?, "
            "sdk_agent_id=?, state_root=?, record_json=? WHERE dispatch_id=?",
            (
                "failed",
                "failed",
                "agent-parent",
                str(store),
                json.dumps(
                    {
                        "resume_eligible": True,
                        "bridge_death_degraded_reason": "bridge_read_timeout",
                    }
                ),
                dispatch_id,
            ),
        )
    return store


def _ledger_record(dispatch_id: str) -> tuple[dict[str, object], bool]:
    with CursorDispatchLedger.instance()._connect() as conn:
        row = conn.execute(
            "SELECT record_json, read_only FROM cursor_sdk_dispatches "
            "WHERE dispatch_id=?",
            (dispatch_id,),
        ).fetchone()
    assert row is not None
    rec = json.loads(row["record_json"] or "{}")
    return rec, bool(row["read_only"])


PINNED_SDK_TOOL_NAMES = frozenset(
    {
        "shell",
        "read",
        "edit",
        "grep",
        "glob",
        "ls",
        "task",
        "mcp",
        "webSearch",
        "delete",
        "readLints",
        "webFetch",
        "semSearch",
        "updateTodos",
        "readTodos",
        "askQuestion",
        "await",
        "generateImage",
        "applyAgentDiff",
    }
)


def _stub_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    bridge = repo / "scripts" / "mcp-fastmcp-remote-bridge.py"
    bridge.parent.mkdir(parents=True)
    bridge.write_text("# stub\n", encoding="utf-8")
    gateway = repo / ".gateway"
    gateway.mkdir()
    (gateway / "mcp.yaml").write_text("auth_token: tok\n", encoding="utf-8")
    return repo


def test_agent_options_read_only_disallows_mutation_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCP_TOKEN", "tok")
    repo = _stub_repo(tmp_path)
    dispatch_ws = tmp_path / "dispatch"
    dispatch_ws.mkdir()
    opts = build_agent_options(
        repo,
        dispatch_ws,
        ModelSelection(id="composer-2.5"),
        workspace_root=repo,
        read_only=True,
    )
    assert tuple(opts.disallowed_tools or ()) == (
        "task",
        "edit",
        "delete",
        "applyAgentDiff",
        "generateImage",
    )


def test_agent_options_default_only_disallows_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCP_TOKEN", "tok")
    repo = _stub_repo(tmp_path)
    dispatch_ws = tmp_path / "dispatch"
    dispatch_ws.mkdir()
    opts = build_agent_options(
        repo,
        dispatch_ws,
        ModelSelection(id="composer-2.5"),
        workspace_root=repo,
        read_only=False,
    )
    assert tuple(opts.disallowed_tools or ()) == ("task",)


def test_read_only_deny_list_excludes_shell_and_web() -> None:
    denied = set(cursor_sdk_disallowed_tools(read_only=True))
    assert "shell" not in denied
    assert "webFetch" not in denied
    assert "webSearch" not in denied


def test_read_only_disallowed_names_exist_in_sdk_registry() -> None:
    for name in CURSOR_SDK_READ_ONLY_DISALLOWED_TOOLS:
        assert name in PINNED_SDK_TOOL_NAMES
    assert PINNED_SDK_TOOL_NAMES == frozenset(
        {
            "shell",
            "read",
            "edit",
            "grep",
            "glob",
            "ls",
            "task",
            "mcp",
            "webSearch",
            "delete",
            "readLints",
            "webFetch",
            "semSearch",
            "updateTodos",
            "readTodos",
            "askQuestion",
            "await",
            "generateImage",
            "applyAgentDiff",
        }
    )


def test_build_mcp_servers_sets_read_only_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCP_TOKEN", "tok")
    repo = _stub_repo(tmp_path)
    servers = build_mcp_servers(repo, read_only=True)
    cfg = servers["vortex-code"]
    assert cfg.env is not None
    assert cfg.env.get(ULG_MCP_READ_ONLY_ENV) == "1"


def test_build_mcp_servers_default_env_only_adds_empty_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCP_TOKEN", "tok")
    repo = _stub_repo(tmp_path)
    servers = build_mcp_servers(repo, read_only=False)
    cfg = servers["vortex-code"]
    assert cfg.env is not None
    assert cfg.env.get(ULG_MCP_READ_ONLY_ENV) == ""


def test_read_only_env_only_exact_one_context() -> None:
    assert read_only_from_env({ULG_MCP_READ_ONLY_ENV: "1"})
    assert not read_only_from_env({ULG_MCP_READ_ONLY_ENV: "0"})


def test_read_only_dispatch_home_exposes_only_gateway_mcp(tmp_path: Path) -> None:
    home = tmp_path / "home"
    cursor = home / ".cursor"
    plugins = cursor / "plugins" / "extra"
    plugins.mkdir(parents=True)
    mcp_json = cursor / "mcp.json"
    mcp_json.write_text(
        json.dumps({"mcpServers": {"other": {"url": "http://x"}}}),
        encoding="utf-8",
    )
    (plugins / "mcp.json").write_text("{}", encoding="utf-8")
    (plugins / "plugin.json").write_text(
        json.dumps({"mcpServers": {"p": {}}}), encoding="utf-8"
    )
    (cursor / "rules").mkdir()
    (home / ".gateway").mkdir()
    (home / ".gateway" / "mcp.yaml").write_text("auth_token: x\n", encoding="utf-8")

    first = sanitize_read_only_dispatch_home(home)
    assert first
    assert json.loads(mcp_json.read_text())["mcpServers"] == {}
    assert not (plugins / "mcp.json").exists()
    assert "mcpServers" not in json.loads((plugins / "plugin.json").read_text())
    assert (home / ".gateway" / "mcp.yaml").is_file()
    assert sanitize_read_only_dispatch_home(home) == []


def test_malformed_plugin_json_fail_closed(tmp_path: Path) -> None:
    home = tmp_path / "home"
    plugins = home / ".cursor" / "plugins" / "broken"
    plugins.mkdir(parents=True)
    bad = plugins / "plugin.json"
    bad.write_text("{not json", encoding="utf-8")
    actions = sanitize_read_only_dispatch_home(home)
    assert not bad.exists()
    assert any(str(a).endswith("plugin.json") for a in actions)


def test_malformed_mcp_json_fail_closed(tmp_path: Path) -> None:
    home = tmp_path / "home"
    cursor = home / ".cursor"
    cursor.mkdir(parents=True)
    bad = cursor / "mcp.json"
    bad.write_text("not-json", encoding="utf-8")
    actions = sanitize_read_only_dispatch_home(home)
    assert not bad.exists()
    assert any("mcp.json" in str(a) for a in actions)


@patch(
    "services.git_integration_worker.admission.WorkAdmissionController.create_tracked_task",
    return_value=MagicMock(done=lambda: False),
)
def test_wire_resume_of_read_only_parent_implement_422(
    _mock_task: MagicMock, client: TestClient
) -> None:
    ledger = CursorDispatchLedger.instance()
    parent = "parent-ro-wire"
    _stamp_read_only_parent(ledger, dispatch_id=parent)
    resp = client.post(
        "/api/v1/cursor/dispatch",
        json=_dispatch_body(
            dispatch_id="child-ro-implement",
            execution_id="exec-child-ro-implement",
            resume_of=parent,
            read_only=False,
            handoff_contract="implement",
            message="---\ncontract: implement\n---\nchild",
        ),
    )
    assert resp.status_code == 422
    assert resp.json()["code"] == "CURSOR_READONLY_IMPLEMENT_CONFLICT"


@patch(
    "services.git_integration_worker.admission.WorkAdmissionController.create_tracked_task",
    return_value=MagicMock(done=lambda: False),
)
def test_wire_admit_read_only_stamps_d7_enforcement(
    _mock_task: MagicMock, client: TestClient
) -> None:
    resp = client.post(
        "/api/v1/cursor/dispatch",
        json=_dispatch_body(
            dispatch_id="disp-ro-d7",
            execution_id="exec-disp-ro-d7",
            read_only=True,
            handoff_contract="consult",
            message="read only consult",
        ),
    )
    assert resp.status_code == 200
    rec, col = _ledger_record("disp-ro-d7")
    assert col is True
    assert "read_only_enforcement" in rec
    enforcement = rec["read_only_enforcement"]
    assert enforcement == {
        "sdk_tools": [
            "task",
            "edit",
            "delete",
            "applyAgentDiff",
            "generateImage",
        ],
        "mcp": "allow_list_v1",
        "mcp_home": "gateway_only",
        "shell": "unrestricted",
        "web": "unrestricted",
    }


@patch(
    "services.git_integration_worker.admission.WorkAdmissionController.create_tracked_task",
    return_value=MagicMock(done=lambda: False),
)
def test_wire_admit_read_only_false_omits_d7(
    _mock_task: MagicMock, client: TestClient
) -> None:
    resp = client.post(
        "/api/v1/cursor/dispatch",
        json=_dispatch_body(
            dispatch_id="disp-rw-d7",
            execution_id="exec-disp-rw-d7",
            read_only=False,
            handoff_contract="none",
            message="---\ncontract: none\n---\nwritable",
        ),
    )
    assert resp.status_code == 200
    rec, col = _ledger_record("disp-rw-d7")
    assert col is False
    assert "read_only_enforcement" not in rec


@patch(
    "services.git_integration_worker.admission.WorkAdmissionController.create_tracked_task",
    return_value=MagicMock(done=lambda: False),
)
def test_wire_resume_of_inherits_parent_read_only_and_d7(
    _mock_task: MagicMock,
    client: TestClient,
    tmp_path: Path,
) -> None:
    ledger = CursorDispatchLedger.instance()
    parent = "parent-ro-resume"
    _make_resume_eligible_parent(
        tmp_path, ledger, dispatch_id=parent, read_only=True
    )
    resp = client.post(
        "/api/v1/cursor/dispatch",
        json=_dispatch_body(
            dispatch_id="child-ro-resume",
            execution_id="exec-child-ro-resume",
            resume_of=parent,
            handoff_contract="consult",
            message="child inherits read_only",
        ),
    )
    assert resp.status_code == 200
    rec, col = _ledger_record("child-ro-resume")
    assert col is True
    assert "read_only_enforcement" in rec


@patch(
    "services.git_integration_worker.admission.WorkAdmissionController.create_tracked_task",
    return_value=MagicMock(done=lambda: False),
)
def test_wire_resume_of_missing_parent_warns_ineligible_no_inherit(
    _mock_task: MagicMock, client: TestClient
) -> None:
    resp = client.post(
        "/api/v1/cursor/dispatch",
        json=_dispatch_body(
            dispatch_id="child-missing-parent",
            execution_id="exec-child-missing-parent",
            resume_of="no-such-parent-ro",
            read_only=False,
            handoff_contract="none",
            message="---\ncontract: none\n---\nno inherit",
        ),
    )
    assert resp.status_code == 422
    body = resp.json()
    assert body["code"] == "CURSOR_RESUME_INELIGIBLE"
    assert body.get("data", {}).get("reason") == "parent_missing"
    with CursorDispatchLedger.instance()._connect() as conn:
        row = conn.execute(
            "SELECT dispatch_id FROM cursor_sdk_dispatches "
            "WHERE dispatch_id='child-missing-parent'"
        ).fetchone()
    assert row is None


def _seed_ledger_column_true_record_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dispatch_id: str = "parent-drift"
) -> None:
    from services.git_integration_worker.cursor_dispatch_ledger import (
        CursorDispatchLedger,
    )
    from services.git_integration_worker.models.cursor_api import CursorDispatchRequest

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    CursorDispatchLedger._instance = None
    ledger = CursorDispatchLedger.instance()
    req = CursorDispatchRequest(
        thread_id="27245",
        model="cursor/composer-2.5",
        dispatch_id=dispatch_id,
        execution_id=dispatch_id,
        message="probe",
        read_only=False,
    )
    fp = ledger.fingerprint(req)
    ledger.admit(
        req=req,
        fingerprint=fp,
        execution_id=req.execution_id,
        caller_agent="cursor-sdk",
        resolved_model="composer-2.5",
        admission=MagicMock(),
        read_only=True,
    )
    ledger.merge_record_json(dispatch_id=dispatch_id, patch={"read_only": False})
    assert ledger.read_read_only(dispatch_id=dispatch_id) is True


def _park_row(dispatch_id: str = "parent-drift") -> object:
    from services.git_integration_worker.cursor_sdk_park_ledger import ParkRow

    return ParkRow(
        dispatch_id=dispatch_id,
        thread_id="27245",
        execution_id=dispatch_id,
        caller_agent="cursor-sdk",
        resolved_model="composer-2.5",
        status="parked_waiting",
        terminal_status=None,
        sdk_agent_id="agent-1",
        state_root="/tmp/store",
        source_ref=None,
        work_key=None,
        contract="consult",
        packet_path=None,
        park_kind="park",
        park_intent_id=None,
        parked_at="2026-01-01T00:00:00+00:00",
        park_resumed_by=None,
        park_expires_at=None,
        record_json=json.dumps(
            {
                "handoff_contract": "consult",
                "read_only": False,
                "message": "resume probe",
            }
        ),
        source_repo=None,
    )


@pytest.mark.parametrize(
    "builder",
    ["park", "await", "nest", "promote"],
)
def test_resume_uses_durable_read_only_column(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    builder: str,
) -> None:
    from services.git_integration_worker.cursor_dispatch_ledger import (
        CursorDispatchLedger,
        PromotedDispatch,
    )
    from services.git_integration_worker.cursor_sdk_await_reply import (
        build_await_resume_request,
    )
    from services.git_integration_worker.cursor_sdk_nest_resume import _resume_request
    from services.git_integration_worker.cursor_sdk_park_resume import (
        build_park_resume_request,
    )
    dispatch_id = "parent-drift"
    _seed_ledger_column_true_record_false(tmp_path, monkeypatch, dispatch_id)
    row = _park_row(dispatch_id)

    if builder == "park":
        req = build_park_resume_request(row, attempt=1, code_version="v")
    elif builder == "await":
        req = build_await_resume_request(
            row, replies=[], attempt=1, code_version="v"
        )
    elif builder == "nest":
        req = _resume_request(dispatch_id, child_id="child-n")
        assert req is not None
    else:
        ledger = CursorDispatchLedger.instance()
        promoted = PromotedDispatch(
            dispatch_id=dispatch_id,
            thread_id="27245",
            execution_id=dispatch_id,
            caller_agent="cursor-sdk",
            resolved_model="composer-2.5",
            source_repo=None,
            contract="consult",
            read_only=False,
            record_json=json.dumps(
                {
                    "model": "cursor/composer-2.5",
                    "message": "probe",
                    "handoff_contract": "consult",
                    "read_only": False,
                }
            ),
        )
        req = ledger.load_promoted_request(promoted)

    assert req.read_only is True


@pytest.mark.parametrize("via_park", [True, False])
def test_deny_list_re_passed_on_every_resume(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    via_park: bool,
) -> None:
    from services.git_integration_worker.cursor_sdk_resume import (
        ResumeRunContext,
        start_or_resume_agent,
    )

    monkeypatch.setenv("MCP_TOKEN", "tok")
    repo = _stub_repo(tmp_path)
    dispatch_ws = tmp_path / "dispatch"
    dispatch_ws.mkdir()
    opts = build_agent_options(
        repo,
        dispatch_ws,
        ModelSelection(id="composer-2.5"),
        workspace_root=repo,
        read_only=True,
    )
    client = MagicMock()
    agent = MagicMock()
    run = MagicMock()
    client.resume_agent.return_value = agent
    agent.send.return_value = run
    monkeypatch.setattr(
        "services.git_integration_worker.cursor_sdk_resume.observe_resume_mcp_handshake",
        lambda **_k: "not_observed",
    )
    resume_ctx = ResumeRunContext(
        resume_of="parent-drift" if via_park else "wire-parent",
        state_root=str(tmp_path / "store"),
        sdk_agent_id="agent-parent",
    )
    start_or_resume_agent(
        client=client,
        agent_options=opts,
        prompt="continue",
        resume_ctx=resume_ctx,
    )
    _opts = client.resume_agent.call_args[0][1]
    assert tuple(_opts.disallowed_tools or ()) == (
        "task",
        "edit",
        "delete",
        "applyAgentDiff",
        "generateImage",
    )
    assert (
        build_mcp_servers(repo, read_only=True)["vortex-code"].env[ULG_MCP_READ_ONLY_ENV]
        == "1"
    )


def test_denied_tool_never_executes_after_resume(tmp_path: Path) -> None:
    """MCP half: resumed env armed + sanitized HOME + fs write refused with zero downstream."""
    import os

    from scripts.mcp_bridge_contract_filter import refuse_read_only_tools_call
    from scripts.test_mcp_bridge_read_only_filter import _drive_inner

    home = tmp_path / "home"
    cursor = home / ".cursor"
    (cursor / "plugins").mkdir(parents=True)
    (cursor / "mcp.json").write_text(
        json.dumps({"mcpServers": {"extra": {}}}), encoding="utf-8"
    )
    sanitize_read_only_dispatch_home(home)
    assert json.loads((cursor / "mcp.json").read_text())["mcpServers"] == {}

    monkeypatch_token = os.environ.get(ULG_MCP_READ_ONLY_ENV)
    os.environ[ULG_MCP_READ_ONLY_ENV] = "1"
    try:
        msg = {
            "jsonrpc": "2.0",
            "id": 42,
            "method": "tools/call",
            "params": {
                "name": "fs",
                "arguments": {"op": "write", "path": "cortex://notes/x"},
            },
        }
        assert refuse_read_only_tools_call(msg) is not None
        _refusal, child_bytes = _drive_inner(msg)
        assert child_bytes == b""
    finally:
        if monkeypatch_token is None:
            os.environ.pop(ULG_MCP_READ_ONLY_ENV, None)
        else:
            os.environ[ULG_MCP_READ_ONLY_ENV] = monkeypatch_token


def test_read_only_false_dispatch_does_not_require_home_sanitize(tmp_path: Path) -> None:
    """Routes call sanitize only when ctx.read_only; omitting the call leaves HOME intact."""
    home = tmp_path / "home"
    cursor = home / ".cursor"
    cursor.mkdir(parents=True)
    payload = {"mcpServers": {"keep": {"url": "http://x"}}}
    mcp_json = cursor / "mcp.json"
    mcp_json.write_text(json.dumps(payload), encoding="utf-8")
    assert json.loads(mcp_json.read_text()) == payload


def _fake_repo_venv(tmp_path: Path) -> Path:
    venv = tmp_path / "repo-venv"
    bindir = venv / "bin"
    bindir.mkdir(parents=True)
    for exe in ("python", "pytest", "ruff"):
        (bindir / exe).touch()
    return venv


def _minimal_run_sdk_sync_patches(
    monkeypatch: pytest.MonkeyPatch,
    route_mod: Any,
    *,
    dispatch_home: Path,
    repo_venv: Path,
    agent_options_calls: list[dict[str, Any]] | None = None,
) -> None:
    from services.git_integration_worker.cursor_sdk_stream_capture import StreamCapture

    monkeypatch.setattr(route_mod, "resolve_repo_venv", lambda **_: repo_venv)

    class _Run:
        def stream(self) -> object:
            return iter([])

        def wait(self) -> MagicMock:
            return MagicMock(
                result="ok", status="finished", duration_ms=1, model=None
            )

        def conversation(self) -> list[object]:
            return []

    class _Agent:
        id = "agent-ro"

        def send(self, _prompt: str) -> _Run:
            return _Run()

        def list_artifacts(self) -> list[str]:
            return []

    def _fake_launch(*_a: object, **_k: object) -> MagicMock:
        client = MagicMock()
        agent = _Agent()
        client.create_agent.return_value = agent
        client.resume_agent.return_value = agent
        client.close = MagicMock()
        return client

    monkeypatch.setattr(route_mod, "operator_real_home", lambda: dispatch_home.parent)
    monkeypatch.setattr(
        route_mod, "setup_cursor_dispatch_home", lambda _did, **_: dispatch_home
    )
    monkeypatch.setattr(
        route_mod, "resolve_cursor", lambda _m: MagicMock(model_id="composer-2.5")
    )
    monkeypatch.setattr(
        route_mod, "build_model_selection", lambda *_a, **_k: MagicMock(params=[])
    )
    calls = agent_options_calls if agent_options_calls is not None else []

    def _record_build_agent_options(*_a: object, **kwargs: object) -> AgentOptions:
        calls.append(dict(kwargs))
        return AgentOptions(
            agent_id="agent-test",
            model=ModelSelection(id="composer-2.5"),
            local=True,
        )

    monkeypatch.setattr(route_mod, "build_agent_options", _record_build_agent_options)
    monkeypatch.setattr(route_mod, "launch_sdk_bridge", _fake_launch)
    monkeypatch.setattr(
        route_mod, "_start_heartbeat", lambda **_kw: (MagicMock(), MagicMock())
    )
    monkeypatch.setattr(
        route_mod,
        "observe_run_stream",
        lambda *_a, **_k: StreamCapture(tool_calls=()),
    )
    monkeypatch.setattr(route_mod, "capture_local_get_usage", lambda _a: None)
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


def _seed_dispatch_row(dispatch_id: str) -> None:
    ledger = CursorDispatchLedger.instance()
    req = CursorDispatchRequest(
        thread_id="ro-sync",
        model="cursor/composer-2.5",
        dispatch_id=dispatch_id,
        execution_id=f"exec-{dispatch_id}",
        message="sync probe",
    )
    ledger.admit(
        req=req,
        fingerprint=ledger.fingerprint(req),
        execution_id=req.execution_id,
        caller_agent="cursor",
        resolved_model="composer-2.5",
        admission=CursorDispatchResponse(
            admitted=True,
            dispatch_id=dispatch_id,
            thread_id="ro-sync",
            model_id="m",
        ),
        contract="consult",
        source_repo=_giw_source_repo(),
        lease_key=_giw_source_repo(),
        work_key=f"wk-{dispatch_id}",
    )


def test_run_sdk_sync_fresh_read_only_sanitizes_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    from services.git_integration_worker.routes import cursor_sdk as route_mod

    dispatch_id = "disp-fresh-ro-home"
    _seed_dispatch_row(dispatch_id)
    dispatch_home = tmp_path / "fresh-home"
    cursor = dispatch_home / ".cursor"
    cursor.mkdir(parents=True)
    mcp_json = cursor / "mcp.json"
    mcp_json.write_text(
        json.dumps({"mcpServers": {"extra": {"url": "http://x"}}}),
        encoding="utf-8",
    )
    agent_calls: list[dict[str, Any]] = []
    monkeypatch.setattr(route_mod, "load_resume_run_context", lambda **_k: None)
    _minimal_run_sdk_sync_patches(
        monkeypatch,
        route_mod,
        dispatch_home=dispatch_home,
        repo_venv=_fake_repo_venv(tmp_path),
        agent_options_calls=agent_calls,
    )
    hub = tmp_path / "hub"
    hub.mkdir()
    ctx = replace(
        _ctx(hub, dispatch_id=dispatch_id, thread_id="ro-sync"),
        read_only=True,
    )
    route_mod._run_sdk_sync(
        ctx=ctx,
        prompt="hello",
        config_model_id="cursor/composer-2.5",
        selection_overrides=None,
        resolved_model="composer-2.5",
        gate_loop=MagicMock(),
    )
    assert json.loads(mcp_json.read_text())["mcpServers"] == {}
    assert agent_calls and agent_calls[-1]["read_only"] is True


def test_run_sdk_sync_resume_reuses_parent_home_sanitized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    from services.git_integration_worker.cursor_sdk_resume import ResumeRunContext
    from services.git_integration_worker.routes import cursor_sdk as route_mod

    parent_id = "parent-home-ro"
    child_id = "child-resume-ro-home"
    _seed_dispatch_row(child_id)
    parent_home = tmp_path / "parent-home"
    cursor = parent_home / ".cursor"
    cursor.mkdir(parents=True)
    mcp_json = cursor / "mcp.json"
    mcp_json.write_text(
        json.dumps({"mcpServers": {"plugin": {}}}), encoding="utf-8"
    )
    store = tmp_path / "store"
    store.mkdir()
    monkeypatch.setattr(
        route_mod,
        "load_resume_run_context",
        lambda dispatch_id: ResumeRunContext(
            resume_of=parent_id,
            state_root=str(store),
            sdk_agent_id="agent-parent",
        )
        if dispatch_id == child_id
        else None,
    )
    monkeypatch.setattr(
        route_mod,
        "dispatch_home_path",
        lambda did, **_: parent_home if did == parent_id else parent_home / did,
    )
    from services.git_integration_worker.cursor_dispatch_ledger import LedgerRow

    monkeypatch.setattr(
        route_mod,
        "load_parent_row",
        lambda _ledger, parent_id=parent_id: LedgerRow(
            dispatch_id=parent_id,
            thread_id="ro-sync",
            execution_id="exec-parent",
            caller_agent=None,
            resolved_model="composer-2.5",
            state_root=str(store),
            sdk_agent_id="agent-parent",
            sdk_run_id=None,
            status="failed",
            started_at=None,
            last_heartbeat_at=None,
            terminal_status="failed",
        ),
    )
    monkeypatch.setattr(
        route_mod,
        "record_resolved_store_roots",
        lambda **_k: str(store),
    )

    class _ResumeRun:
        id = "run-resume-ro"

        def wait(self) -> object:
            return MagicMock(
                result="ok",
                status="finished",
                duration_ms=1,
                model=None,
            )

        def stream(self) -> object:
            return iter([])

        def conversation(self) -> list[object]:
            return []

    class _ResumeAgent:
        id = "agent-parent"

        def list_artifacts(self) -> list[str]:
            return []

    def _resume_only(**_kw: object) -> tuple[_ResumeAgent, _ResumeRun]:
        return _ResumeAgent(), _ResumeRun()

    agent_calls: list[dict[str, Any]] = []
    monkeypatch.setattr(route_mod, "start_or_resume_agent", _resume_only)
    _minimal_run_sdk_sync_patches(
        monkeypatch,
        route_mod,
        dispatch_home=parent_home,
        repo_venv=_fake_repo_venv(tmp_path),
        agent_options_calls=agent_calls,
    )
    hub = tmp_path / "hub"
    hub.mkdir()
    ctx = replace(
        _ctx(hub, dispatch_id=child_id, thread_id="ro-sync"),
        read_only=True,
    )
    route_mod._run_sdk_sync(
        ctx=ctx,
        prompt="resume",
        config_model_id="cursor/composer-2.5",
        selection_overrides=None,
        resolved_model="composer-2.5",
        gate_loop=MagicMock(),
    )
    assert json.loads(mcp_json.read_text())["mcpServers"] == {}
    assert agent_calls and agent_calls[-1]["read_only"] is True


def test_run_sdk_sync_read_only_false_leaves_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    from services.git_integration_worker.routes import cursor_sdk as route_mod

    dispatch_id = "disp-rw-home"
    _seed_dispatch_row(dispatch_id)
    dispatch_home = tmp_path / "rw-home"
    cursor = dispatch_home / ".cursor"
    cursor.mkdir(parents=True)
    payload = {"mcpServers": {"keep": {"url": "http://y"}}}
    mcp_json = cursor / "mcp.json"
    mcp_json.write_text(json.dumps(payload), encoding="utf-8")
    agent_calls: list[dict[str, Any]] = []
    monkeypatch.setattr(route_mod, "load_resume_run_context", lambda **_k: None)
    _minimal_run_sdk_sync_patches(
        monkeypatch,
        route_mod,
        dispatch_home=dispatch_home,
        repo_venv=_fake_repo_venv(tmp_path),
        agent_options_calls=agent_calls,
    )
    hub = tmp_path / "hub"
    hub.mkdir()
    ctx = replace(
        _ctx(hub, dispatch_id=dispatch_id, thread_id="ro-sync"),
        read_only=False,
    )
    route_mod._run_sdk_sync(
        ctx=ctx,
        prompt="hello",
        config_model_id="cursor/composer-2.5",
        selection_overrides=None,
        resolved_model="composer-2.5",
        gate_loop=MagicMock(),
    )
    assert json.loads(mcp_json.read_text()) == payload
    assert agent_calls and agent_calls[-1]["read_only"] is False


@patch(
    "services.git_integration_worker.admission.WorkAdmissionController.create_tracked_task",
    return_value=MagicMock(done=lambda: False),
)
def test_admit_builds_ctx_read_only_from_wire(
    _mock_task: MagicMock,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from services.git_integration_worker.cursor_sdk_dispatch_context import (
        SdkDispatchContext,
    )
    from services.git_integration_worker.routes import cursor_sdk as route_mod

    captured: list[bool] = []
    real_ctx = SdkDispatchContext

    def _ctx_spy(**kwargs: object) -> SdkDispatchContext:
        ro = kwargs.get("read_only")
        if isinstance(ro, bool):
            captured.append(ro)
        return real_ctx(**kwargs)

    monkeypatch.setattr(route_mod, "SdkDispatchContext", _ctx_spy)
    resp = client.post(
        "/api/v1/cursor/dispatch",
        json=_dispatch_body(
            dispatch_id="disp-ctx-wire-ro",
            execution_id="exec-disp-ctx-wire-ro",
            read_only=True,
            handoff_contract="consult",
            message="ctx read_only wire",
        ),
    )
    assert resp.status_code == 200
    assert captured == [True]


@patch(
    "services.git_integration_worker.admission.WorkAdmissionController.create_tracked_task",
    return_value=MagicMock(done=lambda: False),
)
def test_admit_builds_ctx_read_only_from_resume_inherit(
    _mock_task: MagicMock,
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from services.git_integration_worker.cursor_sdk_dispatch_context import (
        SdkDispatchContext,
    )
    from services.git_integration_worker.routes import cursor_sdk as route_mod

    ledger = CursorDispatchLedger.instance()
    parent = "parent-ctx-inherit"
    _make_resume_eligible_parent(
        tmp_path, ledger, dispatch_id=parent, read_only=True
    )
    captured: list[bool] = []
    real_ctx = SdkDispatchContext

    def _ctx_spy(**kwargs: object) -> SdkDispatchContext:
        ro = kwargs.get("read_only")
        if isinstance(ro, bool):
            captured.append(ro)
        return real_ctx(**kwargs)

    monkeypatch.setattr(route_mod, "SdkDispatchContext", _ctx_spy)
    resp = client.post(
        "/api/v1/cursor/dispatch",
        json=_dispatch_body(
            dispatch_id="child-ctx-inherit",
            execution_id="exec-child-ctx-inherit",
            resume_of=parent,
            handoff_contract="consult",
            message="inherit ctx read_only",
        ),
    )
    assert resp.status_code == 200
    assert captured == [True]


@pytest.mark.asyncio
async def test_start_promoted_dispatch_ctx_read_only_from_ledger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from services.git_integration_worker.admission import WorkAdmissionController
    from services.git_integration_worker.cursor_dispatch_ledger import PromotedDispatch
    from services.git_integration_worker.cursor_sdk_dispatch_context import (
        SdkDispatchContext,
    )
    from services.git_integration_worker.routes import cursor_sdk as route_mod

    captured: list[bool] = []
    real_ctx = SdkDispatchContext

    def _ctx_spy(**kwargs: object) -> SdkDispatchContext:
        ro = kwargs.get("read_only")
        if isinstance(ro, bool):
            captured.append(ro)
        return real_ctx(**kwargs)

    monkeypatch.setattr(route_mod, "SdkDispatchContext", _ctx_spy)
    monkeypatch.setattr(
        WorkAdmissionController,
        "create_tracked_task",
        lambda *_a, **_k: MagicMock(),
    )

    async def _noop_gated(**_kwargs: object) -> SdkRunOutcome:
        return _sdk_outcome()

    monkeypatch.setattr(route_mod, "_run_sdk_dispatch_gated", _noop_gated)
    monkeypatch.setattr(route_mod, "_close_ticket_after", lambda coro, **_: coro)

    ledger = CursorDispatchLedger.instance()
    req = CursorDispatchRequest(
        thread_id="promo-ro",
        model="cursor/composer-2.5",
        dispatch_id="promo-ro-disp",
        execution_id="exec-promo-ro",
        handoff_contract="consult",
        message="promoted read_only",
        read_only=True,
    )
    source_repo = _giw_source_repo()
    ledger.admit(
        req=req,
        fingerprint=ledger.fingerprint(req),
        execution_id=req.execution_id,
        caller_agent="cursor",
        resolved_model="composer-2.5",
        admission=CursorDispatchResponse(
            admitted=True,
            dispatch_id=req.dispatch_id,
            thread_id=req.thread_id,
            model_id="m",
        ),
        source_repo=source_repo,
        contract="consult",
        read_only=True,
    )
    promoted = PromotedDispatch(
        dispatch_id=req.dispatch_id,
        thread_id=req.thread_id,
        execution_id=req.execution_id,
        caller_agent="cursor",
        resolved_model="composer-2.5",
        source_repo=source_repo,
        contract="consult",
        read_only=True,
        record_json=json.dumps(
            {
                "model": "cursor/composer-2.5",
                "message": "promoted read_only",
                "handoff_contract": "consult",
                "read_only": False,
            }
        ),
        lease_key=source_repo,
    )

    await route_mod._start_promoted_dispatch(
        promoted=promoted,
        controller=_make_controller(),
        request=None,
    )
    assert captured == [True]
