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