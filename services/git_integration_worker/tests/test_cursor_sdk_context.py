"""Tests for cursor_sdk_context — IDE-parity agent options."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import pytest
from cursor_sdk.types import AgentOptions, ModelSelection

from services.git_integration_worker.config import _DIFF_SCOPED_GATE_SCRIPT, load_config
from services.git_integration_worker.cursor_sdk_capture_binding import CaptureBinding
from services.git_integration_worker.cursor_sdk_context import (
    CURSOR_SDK_DISALLOWED_BUILTIN_TOOLS,
    CURSOR_SDK_DISPATCH_ID_ENV,
    ULG_STEER_SPOOL_DIR_ENV,
    CursorSdkParityError,
    build_agent_options,
    build_local_agent_options,
    build_mcp_servers,
    resolve_fastmcp_remote_cmd,
    resolve_mcp_token,
    validate_dispatch_context,
)
from services.git_integration_worker.cursor_sdk_resume import (
    ResumeRunContext,
    start_or_resume_agent,
)
from services.git_integration_worker.cursor_sdk_substrate_tools import (
    SubstrateDispatchContext,
)


def _stub_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "universal-llm-gateway"
    scripts = repo / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "mcp-fastmcp-remote-bridge.py").write_text("# stub\n", encoding="utf-8")
    return repo


@pytest.fixture(autouse=True)
def _fastmcp_remote_on_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "services.git_integration_worker.cursor_sdk_context.shutil.which",
        lambda cmd: "/usr/bin/fastmcp-remote" if cmd == "fastmcp-remote" else None,
    )


def test_local_agent_options_cwd_is_dispatch_workspace(tmp_path: Path) -> None:
    """cwd must equal dispatch_workspace, NOT source_repo."""
    dispatch_ws = tmp_path / "dispatch"
    dispatch_ws.mkdir()
    opts = build_local_agent_options(dispatch_ws)
    assert opts.cwd == str(dispatch_ws.resolve())


def test_local_agent_options_load_all_setting_sources(tmp_path: Path) -> None:
    dispatch_ws = tmp_path / "dispatch"
    dispatch_ws.mkdir()
    opts = build_local_agent_options(dispatch_ws)
    assert opts.cwd == str(dispatch_ws.resolve())
    assert list(opts.setting_sources or ()) == ["all"]


def test_local_agent_options_dirs_when_source_repo_differs(tmp_path: Path) -> None:
    """Multi-root dispatches expose git identity via local.dirs, not a cwd list."""
    dispatch_ws = tmp_path / "projects-root"
    dispatch_ws.mkdir()
    workspace_root = tmp_path / "universal-llm-gateway"
    workspace_root.mkdir()
    opts = build_local_agent_options(dispatch_ws, workspace_root=workspace_root)
    assert opts.cwd == str(dispatch_ws.resolve())
    assert list(opts.dirs or ()) == [str(workspace_root.resolve())]


def test_local_agent_options_omits_dirs_when_paths_match(tmp_path: Path) -> None:
    dispatch_ws = tmp_path / "repo"
    dispatch_ws.mkdir()
    opts = build_local_agent_options(dispatch_ws, workspace_root=dispatch_ws)
    assert opts.cwd == str(dispatch_ws.resolve())
    assert opts.dirs is None


def test_local_agent_options_lane_b_omits_dirs_when_write_tree_matches_cwd(
    tmp_path: Path,
) -> None:
    """Lane-B: write_tree == dispatch_workspace ⇒ no extra dirs entry."""
    worktree = tmp_path / "lane-worktree"
    worktree.mkdir()
    opts = build_local_agent_options(worktree, workspace_root=worktree)
    assert opts.cwd == str(worktree.resolve())
    assert opts.dirs is None


def test_local_agent_options_satellite_workspace_root(tmp_path: Path) -> None:
    """Lane-A satellite: cwd=projects-root, workspace_root=satellite ⇒ dirs=(satellite,)."""
    projects_root = tmp_path / "projects"
    projects_root.mkdir()
    satellite = tmp_path / "satellite-repo"
    satellite.mkdir()
    opts = build_local_agent_options(projects_root, workspace_root=satellite)
    assert opts.cwd == str(projects_root.resolve())
    assert list(opts.dirs or ()) == [str(satellite.resolve())]


def test_local_agent_options_hub_lane_a_workspace_root(tmp_path: Path) -> None:
    """Hub Lane-A: cwd=projects-root, workspace_root=hub ⇒ dirs=(hub,)."""
    projects_root = tmp_path / "projects"
    projects_root.mkdir()
    hub = tmp_path / "universal-llm-gateway"
    hub.mkdir()
    opts = build_local_agent_options(projects_root, workspace_root=hub)
    assert opts.cwd == str(projects_root.resolve())
    assert list(opts.dirs or ()) == [str(hub.resolve())]


def test_mcp_bridge_anchors_to_source_repo(tmp_path: Path) -> None:
    """MCP stdio bridge path stays anchored to source_repo even when dispatch_workspace differs."""
    source_repo = tmp_path / "repo"
    source_repo.mkdir()
    bridge_dir = source_repo / "scripts"
    bridge_dir.mkdir(parents=True)
    bridge = bridge_dir / "mcp-fastmcp-remote-bridge.py"
    bridge.touch()
    servers = build_mcp_servers(source_repo)
    assert "vortex-code" in servers
    assert str(bridge.resolve()) in servers["vortex-code"].args


def test_green_gate_cmd_independent_of_dispatch_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GIT_INTEGRATION_DISPATCH_WORKSPACE must not appear in or influence green_gate_cmd."""
    fake_dispatch_ws = "/mnt/torus/projects/some-unrelated-path"
    monkeypatch.setenv("GIT_INTEGRATION_DISPATCH_WORKSPACE", fake_dispatch_ws)
    cfg = load_config()
    gate_script = " ".join(cfg.green_gate_cmd)
    assert "refs/heads/master...HEAD" in gate_script
    assert fake_dispatch_ws not in gate_script
    assert _DIFF_SCOPED_GATE_SCRIPT in gate_script


def test_mcp_servers_use_stdio_bridge(tmp_path: Path) -> None:
    repo = _stub_repo(tmp_path)
    bridge = repo / "scripts" / "mcp-fastmcp-remote-bridge.py"

    servers = build_mcp_servers(repo, real_home=tmp_path / "home")
    assert set(servers) == {"vortex-code"}
    assert "user-vortex" not in servers
    assert "vortex-life" not in servers
    cfg = servers["vortex-code"]
    assert cfg.args == [str(bridge.resolve())]
    assert cfg.env is not None


def test_mcp_servers_missing_bridge_raises(tmp_path: Path) -> None:
    repo = tmp_path / "universal-llm-gateway"
    repo.mkdir()
    with pytest.raises(CursorSdkParityError, match="vortex MCP bridge missing"):
        build_mcp_servers(repo)


def test_resolve_fastmcp_remote_falls_back_to_sys_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """a:26890 — PATH may omit the venv bin while the package lives there."""
    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    remote = venv_bin / "fastmcp-remote"
    remote.write_text("#!/bin/sh\n", encoding="utf-8")
    remote.chmod(0o755)
    monkeypatch.setattr(
        "services.git_integration_worker.cursor_sdk_context.shutil.which",
        lambda _cmd: None,
    )
    monkeypatch.setattr(
        "services.git_integration_worker.cursor_sdk_context.sys.prefix",
        str(tmp_path / "venv"),
    )
    assert resolve_fastmcp_remote_cmd() == str(remote)


def test_resolve_fastmcp_remote_missing_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "services.git_integration_worker.cursor_sdk_context.shutil.which",
        lambda _cmd: None,
    )
    monkeypatch.setattr(
        "services.git_integration_worker.cursor_sdk_context.sys.prefix",
        "/tmp/does-not-exist-venv",
    )
    monkeypatch.setattr(
        "services.git_integration_worker.cursor_sdk_context.sys.executable",
        "/tmp/does-not-exist-venv/bin/python",
    )
    with pytest.raises(CursorSdkParityError, match="fastmcp-remote"):
        resolve_fastmcp_remote_cmd()


def test_mcp_token_env_mirrors_auth_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo = _stub_repo(tmp_path)
    monkeypatch.delenv("MCP_TOKEN", raising=False)
    monkeypatch.setenv("MCP_AUTH_TOKEN", "tok-from-auth")
    monkeypatch.setenv("PROBE_PARENT_ENV", "parent-survives")

    env = build_mcp_servers(repo)["vortex-code"].env or {}
    assert env.get("MCP_TOKEN") == "tok-from-auth"
    assert "MCP_AUTH_TOKEN" not in env
    assert env.get("PROBE_PARENT_ENV") == "parent-survives"


def test_mcp_token_from_yaml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    gateway = home / ".gateway"
    gateway.mkdir(parents=True)
    (gateway / "mcp.yaml").write_text("auth_token: yaml-token\n", encoding="utf-8")
    monkeypatch.delenv("MCP_TOKEN", raising=False)
    monkeypatch.delenv("MCP_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("CURSOR_API_KEY", raising=False)

    token, source = resolve_mcp_token(real_home=home)
    assert token == "yaml-token"
    assert source == "yaml:auth_token"


def test_validate_dispatch_context_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MCP_TOKEN", raising=False)
    monkeypatch.delenv("MCP_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("CURSOR_API_KEY", raising=False)
    home = tmp_path / "home"
    cursor_rules = home / ".cursor" / "rules"
    cursor_rules.mkdir(parents=True)
    xdg = home / ".config" / "cursor"
    xdg.mkdir(parents=True)
    (xdg / "auth.json").write_text("{}", encoding="utf-8")
    gateway = home / ".gateway"
    gateway.mkdir(parents=True)
    (gateway / "mcp.yaml").write_text("auth_token: yaml-token\n", encoding="utf-8")

    repo = _stub_repo(tmp_path)
    report = validate_dispatch_context(repo, real_home=home)
    assert report["mcp_token_source"] == "yaml:auth_token"
    assert report["cursor_auth_source"].startswith("file:")
    assert report["user_rules_dir_present"] is True
    assert report["observed_home_kind"] == "operator"


def test_validate_dispatch_context_missing_mcp_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MCP_TOKEN", raising=False)
    monkeypatch.delenv("MCP_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("CURSOR_API_KEY", raising=False)
    home = tmp_path / "home"
    xdg = home / ".config" / "cursor"
    xdg.mkdir(parents=True)
    (xdg / "auth.json").write_text("{}", encoding="utf-8")
    repo = _stub_repo(tmp_path)

    with pytest.raises(CursorSdkParityError, match="observed_home_kind=operator"):
        validate_dispatch_context(repo, real_home=home)


def test_validate_dispatch_context_missing_cursor_auth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MCP_TOKEN", raising=False)
    monkeypatch.delenv("MCP_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("CURSOR_API_KEY", raising=False)
    home = tmp_path / "home"
    gateway = home / ".gateway"
    gateway.mkdir(parents=True)
    (gateway / "mcp.yaml").write_text("auth_token: yaml-token\n", encoding="utf-8")
    repo = _stub_repo(tmp_path)

    with pytest.raises(CursorSdkParityError, match="Cursor credential"):
        validate_dispatch_context(repo, real_home=home)


def _build_agent_options_minimal(
    tmp_path: Path,
    *,
    sdk_mode: Literal["agent", "plan"] = "agent",
    handoff_contract: str | None = None,
) -> AgentOptions:
    repo = _stub_repo(tmp_path)
    dispatch_ws = tmp_path / "dispatch"
    dispatch_ws.mkdir()
    return build_agent_options(
        repo,
        dispatch_ws,
        ModelSelection(id="composer-2.5"),
        workspace_root=repo,
        sdk_mode=sdk_mode,
        handoff_contract=handoff_contract,
    )


def test_build_agent_options_disallowed_tools_contains_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCP_TOKEN", "tok")
    opts = _build_agent_options_minimal(tmp_path)
    assert list(opts.disallowed_tools or ()) == ["task"]


def test_build_agent_options_disallowed_tools_serializes_task_on_wire(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guard: emptying the denied list must not pass silently (wire omits empty lists)."""
    monkeypatch.setenv("MCP_TOKEN", "tok")
    opts = _build_agent_options_minimal(tmp_path)
    assert opts.to_json().get("disallowedTools") == ["task"]
    assert list(CURSOR_SDK_DISALLOWED_BUILTIN_TOOLS) == ["task"]


def test_build_agent_options_disallowed_tools_all_contract_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCP_TOKEN", "tok")
    repo = _stub_repo(tmp_path)
    dispatch_ws = tmp_path / "dispatch"
    dispatch_ws.mkdir()
    model = ModelSelection(id="composer-2.5")
    for contract in (None, "bare", "implement"):
        opts = build_agent_options(
            repo,
            dispatch_ws,
            model,
            workspace_root=repo,
            handoff_contract=contract,
        )
        assert list(opts.disallowed_tools or ()) == ["task"]
    opts_plan = build_agent_options(
        repo,
        dispatch_ws,
        model,
        workspace_root=repo,
        sdk_mode="plan",
    )
    assert list(opts_plan.disallowed_tools or ()) == ["task"]


def test_start_or_resume_agent_resume_carries_disallowed_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import MagicMock

    monkeypatch.setenv("MCP_TOKEN", "tok")
    options = _build_agent_options_minimal(tmp_path)
    assert list(options.disallowed_tools or ()) == ["task"]

    client = MagicMock()
    agent = MagicMock()
    run = MagicMock()
    client.resume_agent.return_value = agent
    agent.send.return_value = run

    resume_ctx = ResumeRunContext(
        resume_of="parent-disp",
        state_root="/tmp/store",
        sdk_agent_id="agent-parent",
    )
    start_or_resume_agent(
        client=client,
        agent_options=options,
        prompt="continue",
        resume_ctx=resume_ctx,
    )
    client.resume_agent.assert_called_once_with("agent-parent", options)


def test_build_agent_options_wires_model_and_local(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCP_TOKEN", "tok")
    repo = _stub_repo(tmp_path)
    dispatch_ws = tmp_path / "dispatch"
    dispatch_ws.mkdir()
    model = ModelSelection(id="composer-2.5")

    binding = CaptureBinding(
        lane="A",
        write_tree=repo.resolve(),
        receipt_tree=repo.resolve(),
        mount_root=repo.resolve(),
        repo_roots=(repo.resolve(),),
    )
    opts = build_agent_options(
        repo, dispatch_ws, model, workspace_root=binding.write_tree
    )
    assert opts.model == model
    assert opts.mode == "agent"
    assert opts.api_key is None
    assert opts.agent_id is not None and opts.agent_id.startswith("agent-")
    assert opts.local is not None
    assert opts.mcp_servers is not None
    assert "vortex-code" in opts.mcp_servers


def test_build_agent_options_plan_mode_wired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-1: sdk_mode=plan reaches AgentOptions.mode == plan."""
    monkeypatch.setenv("MCP_TOKEN", "tok")
    repo = _stub_repo(tmp_path)
    dispatch_ws = tmp_path / "dispatch"
    dispatch_ws.mkdir()
    model = ModelSelection(id="composer-2.5")
    binding = CaptureBinding(
        lane="A",
        write_tree=repo.resolve(),
        receipt_tree=repo.resolve(),
        mount_root=repo.resolve(),
        repo_roots=(repo.resolve(),),
    )
    opts = build_agent_options(
        repo,
        dispatch_ws,
        model,
        workspace_root=binding.write_tree,
        sdk_mode="plan",
    )
    assert opts.mode == "plan"


def test_mcp_servers_set_contract_env_for_implement(tmp_path: Path) -> None:
    repo = _stub_repo(tmp_path)
    env = build_mcp_servers(repo, handoff_contract="implement")["vortex-code"].env or {}
    assert env.get("ULG_MCP_CONTRACT") == "implement"


def test_mcp_servers_set_contract_env_for_pure_mechanical(tmp_path: Path) -> None:
    repo = _stub_repo(tmp_path)
    env = (
        build_mcp_servers(repo, handoff_contract="pure-mechanical")["vortex-code"].env
        or {}
    )
    assert env.get("ULG_MCP_CONTRACT") == "pure-mechanical"


def test_mcp_servers_omit_contract_env_for_residual(tmp_path: Path) -> None:
    repo = _stub_repo(tmp_path)
    env = build_mcp_servers(repo, handoff_contract="none")["vortex-code"].env or {}
    assert "ULG_MCP_CONTRACT" not in env


def test_mcp_servers_omit_contract_env_when_unset(tmp_path: Path) -> None:
    repo = _stub_repo(tmp_path)
    env = build_mcp_servers(repo)["vortex-code"].env or {}
    assert "ULG_MCP_CONTRACT" not in env


def test_mcp_servers_stamp_steer_env_from_substrate_ctx(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    repo = _stub_repo(tmp_path)
    ctx = SubstrateDispatchContext(dispatch_id="disp-steer", thread_id="10479")
    env = build_mcp_servers(repo, substrate_ctx=ctx)["vortex-code"].env or {}
    assert env.get(CURSOR_SDK_DISPATCH_ID_ENV) == "disp-steer"
    assert env.get(ULG_STEER_SPOOL_DIR_ENV) == str(tmp_path / "steer-spool")
    assert env.get("ULG_DISPATCH_THREAD_ID") == "10479"


def test_whitespace_thread_id_sets_empty_dispatch_thread_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ULG_DISPATCH_THREAD_ID", "inherited")
    repo = _stub_repo(tmp_path)
    ctx = SubstrateDispatchContext(dispatch_id="disp-ws", thread_id="  ")
    env = (
        build_mcp_servers(repo, handoff_contract="implement", substrate_ctx=ctx)[
            "vortex-code"
        ].env
        or {}
    )
    assert env.get("ULG_DISPATCH_THREAD_ID") == ""


def test_blank_thread_on_implement_overrides_inherited_dispatch_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ULG_DISPATCH_THREAD_ID", "X")
    repo = _stub_repo(tmp_path)
    ctx = SubstrateDispatchContext(dispatch_id="disp-blank", thread_id="")
    env = (
        build_mcp_servers(repo, handoff_contract="implement", substrate_ctx=ctx)[
            "vortex-code"
        ].env
        or {}
    )
    assert env.get("ULG_DISPATCH_THREAD_ID") == ""


def test_gate_off_launch_leaves_inherited_dispatch_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ULG_DISPATCH_THREAD_ID", "X")
    repo = _stub_repo(tmp_path)
    ctx = SubstrateDispatchContext(dispatch_id="disp-off", thread_id="")
    env = (
        build_mcp_servers(repo, handoff_contract="none", substrate_ctx=ctx)[
            "vortex-code"
        ].env
        or {}
    )
    assert env.get("ULG_DISPATCH_THREAD_ID") == "X"


def test_build_agent_options_passes_substrate_to_mcp_servers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCP_TOKEN", "tok")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    repo = _stub_repo(tmp_path)
    dispatch_ws = tmp_path / "dispatch"
    dispatch_ws.mkdir()
    ctx = SubstrateDispatchContext(dispatch_id="disp-agent", thread_id="10479")
    opts = build_agent_options(
        repo,
        dispatch_ws,
        ModelSelection(id="composer-2.5"),
        workspace_root=repo,
        substrate_ctx=ctx,
    )
    env = opts.mcp_servers["vortex-code"].env or {}
    assert env.get(CURSOR_SDK_DISPATCH_ID_ENV) == "disp-agent"


def test_build_agent_options_bare_contract_sets_user_only_setting_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """handoff_contract='bare' restricts setting_sources to ('user',) while keeping vortex-code MCP."""
    monkeypatch.setenv("MCP_TOKEN", "tok")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    repo = _stub_repo(tmp_path)
    dispatch_ws = tmp_path / "dispatch"
    dispatch_ws.mkdir()
    opts = build_agent_options(
        repo,
        dispatch_ws,
        ModelSelection(id="grok-4.7"),
        workspace_root=repo,
        handoff_contract="bare",
    )
    assert opts.local is not None
    assert opts.local.setting_sources == ("user",)
    assert "vortex-code" in opts.mcp_servers

