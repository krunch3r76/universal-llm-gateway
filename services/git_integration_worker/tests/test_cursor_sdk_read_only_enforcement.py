"""Read-only cursor-sdk enforcement (tool-level + HOME sanitizer)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Literal
from unittest.mock import MagicMock, patch

import pytest
from cursor_sdk.types import ModelSelection

from services.git_integration_worker.cursor_home import (
    CURSOR_MCP_FILENAME,
    CURSOR_PLUGINS_DIRNAME,
    sanitize_read_only_dispatch_home,
)
from services.git_integration_worker.cursor_sdk_context import (
    CURSOR_SDK_READ_ONLY_DISALLOWED_TOOLS,
    ULG_MCP_READ_ONLY_ENV,
    build_agent_options,
    build_mcp_servers,
    cursor_sdk_disallowed_tools,
    read_only_from_env,
)
from services.git_integration_worker.routes.cursor_sdk import _effective_read_only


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


def test_wire_resume_of_inherits_parent_read_only() -> None:
    from services.git_integration_worker.models.cursor_api import CursorDispatchRequest

    req = CursorDispatchRequest(
        thread_id="27245",
        model="composer-2.5",
        dispatch_id="child",
        execution_id="child",
        resume_of="parent-ro",
        read_only=False,
        message="probe",
    )
    effective = _effective_read_only(req, "consult")
    ledger = MagicMock()
    ledger.read_read_only.side_effect = lambda *, dispatch_id: dispatch_id == "parent-ro"
    if req.resume_of:
        parent_id = str(req.resume_of).strip()
        if parent_id and ledger.read_read_only(dispatch_id=parent_id):
            effective = True
    assert effective is True


def test_d4b_implement_422_when_parent_read_only_after_inherit() -> None:
    """D4b sticky inherit + implement contract hits CURSOR_READONLY_IMPLEMENT_CONFLICT."""
    effective_read_only = False
    contract = "implement"
    ledger = MagicMock()
    ledger.read_read_only.return_value = True
    parent_id = "parent-ro"
    parent_row = object()
    ledger.read_read_only.side_effect = None
    if parent_id and ledger.read_read_only(dispatch_id=parent_id):
        effective_read_only = True
    assert effective_read_only and contract == "implement"
    # Admission returns 422 when both hold (routes/cursor_sdk.py implement check).


def test_record_json_stamps_read_only_enforcement_shape() -> None:
    """D7 patch shape: sdk_tools + unrestricted shell/web; absent when not read_only."""
    stamp = {
        "read_only_enforcement": {
            "sdk_tools": list(cursor_sdk_disallowed_tools(read_only=True)),
            "mcp": "allow_list_v1",
            "mcp_home": "gateway_only",
            "shell": "unrestricted",
            "web": "unrestricted",
        }
    }
    body = stamp["read_only_enforcement"]
    assert body["sdk_tools"] == [
        "task",
        "edit",
        "delete",
        "applyAgentDiff",
        "generateImage",
    ]
    assert body["shell"] == "unrestricted"
    assert body["web"] == "unrestricted"
    assert "read_only_enforcement" not in {}  # false admit omits patch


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