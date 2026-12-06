"""Live hook script probes for Task deny and team_dispatch pass-through."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
_HOOK = _REPO / "scripts" / "cursor_sdk_native_helper_hook.py"

_spec = importlib.util.spec_from_file_location("cursor_sdk_native_helper_hook", _HOOK)
assert _spec is not None and _spec.loader is not None
_hook_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_hook_mod)
decide = _hook_mod.decide


def _run_hook(payload: dict) -> dict:
    proc = subprocess.run(
        [sys.executable, str(_HOOK)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=False,
        cwd=str(_REPO),
    )
    text = proc.stdout or ""
    for line in reversed(text.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            return json.loads(line)
    return json.loads(text or "{}")


@pytest.fixture()
def enforced_policy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    policy = tmp_path / ".cursor" / "native_helper_policy.json"
    policy.parent.mkdir(parents=True)
    policy.write_text(
        json.dumps({"allow_kinds": ["explore"], "enforcement": "enforced"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(tmp_path))


@pytest.fixture()
def deny_all_enforced_policy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    policy = tmp_path / ".cursor" / "native_helper_policy.json"
    policy.parent.mkdir(parents=True)
    policy.write_text(
        json.dumps({"allow_kinds": [], "enforcement": "enforced"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path


def test_task_general_purpose_denied_pre_start(enforced_policy: None) -> None:
    out = _run_hook(
        {
            "tool_name": "Task",
            "tool_input": {"subagent_type": "generalPurpose"},
        }
    )
    assert out.get("permission") == "deny"


def test_team_dispatch_unmatched_by_native_helper_hook(enforced_policy: None) -> None:
    out = _run_hook(
        {
            "tool_name": "MCP",
            "tool_input": {
                "tool": "team_dispatch",
                "arguments": '{"op": "generate"}',
            },
        }
    )
    assert out.get("permission") == "allow"


def test_ordinary_tools_and_allowed_explore(enforced_policy: None) -> None:
    explore = _run_hook(
        {
            "tool_name": "Task",
            "tool_input": {"subagent_type": "explore"},
        }
    )
    assert explore.get("permission") == "allow"
    shell = _run_hook({"tool_name": "Shell", "tool_input": {}})
    assert shell.get("permission") == "allow"


def test_missing_policy_fail_closed_denies_task(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))  # no .cursor/native_helper_policy.json
    out = decide({"tool_name": "Task", "tool_input": {"subagent_type": "explore"}})
    assert out["permission"] == "deny"


def test_task_with_team_dispatch_in_name_still_denied(
    deny_all_enforced_policy: Path,
) -> None:
    out = decide(
        {
            "tool_name": "Task",
            "tool_input": {
                "subagent_type": "generalPurpose",
                "name": "team_dispatch_recon",
            },
        }
    )
    assert out["permission"] == "deny"


def test_decide_denies_pre_tool_use_task_capital_t_empty_allow_list(
    deny_all_enforced_policy: Path,
) -> None:
    out = decide(
        {"tool_name": "Task", "tool_input": {"subagent_type": "explore"}}
    )
    assert out["permission"] == "deny"


def test_decide_denies_subagent_start_without_tool_name(
    deny_all_enforced_policy: Path,
) -> None:
    out = decide({"subagent_type": "explore"})
    assert out["permission"] == "deny"


def test_decide_allows_ordinary_non_task_tool(deny_all_enforced_policy: Path) -> None:
    out = decide({"tool_name": "Read", "tool_input": {}})
    assert out["permission"] == "allow"


def test_allowed_task_class_spools_without_denial_event(
    enforced_policy: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from services.git_integration_worker import cursor_sdk_native_helper_policy as mod

    events: list = []
    monkeypatch.setattr(
        "services.git_integration_worker.cursor_sdk_run_limits_events.emit_frontier_event",
        lambda event: events.append(event),
    )
    monkeypatch.setattr(mod, "native_helper_spool_dir", lambda: tmp_path)
    monkeypatch.setenv("CURSOR_SDK_DISPATCH_ID", "d-allow-spool")

    out = decide(
        {"tool_name": "Task", "tool_input": {"subagent_type": "explore"}}
    )
    assert out["permission"] == "allow"
    spool_path = tmp_path / "d-allow-spool.jsonl"
    assert spool_path.is_file()
    line = json.loads(spool_path.read_text(encoding="utf-8").strip())
    assert line["denied"] is False
    assert line["reason"] == "allowed_kind"
    denied = [e for e in events if e.signal == "frontier.sdk.native.helper.denied"]
    assert denied == []


def test_denied_task_class_spools_and_emits_denial_event(
    deny_all_enforced_policy: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from services.git_integration_worker import cursor_sdk_native_helper_policy as mod

    events: list = []
    monkeypatch.setattr(
        "services.git_integration_worker.cursor_sdk_run_limits_events.emit_frontier_event",
        lambda event: events.append(event),
    )
    monkeypatch.setattr(mod, "native_helper_spool_dir", lambda: tmp_path)
    monkeypatch.setenv("CURSOR_SDK_DISPATCH_ID", "d-deny-spool")

    out = decide(
        {"tool_name": "Task", "tool_input": {"subagent_type": "generalPurpose"}}
    )
    assert out["permission"] == "deny"
    spool_path = tmp_path / "d-deny-spool.jsonl"
    assert spool_path.is_file()
    line = json.loads(spool_path.read_text(encoding="utf-8").strip())
    assert line["denied"] is True
    assert line["reason"] == "not_in_allow_kinds"
    denied = [e for e in events if e.signal == "frontier.sdk.native.helper.denied"]
    assert len(denied) == 1
    assert denied[0].payload["dispatch_id"] == "d-deny-spool"


@pytest.mark.parametrize(
    "policy_body",
    ["{}", '{"allow_kinds": []}', '{"allow_kinds": [], "enforcement": "Enforced"}'],
)
def test_policy_without_explicit_unenforced_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, policy_body: str
) -> None:
    policy = tmp_path / ".cursor" / "native_helper_policy.json"
    policy.parent.mkdir(parents=True)
    policy.write_text(policy_body, encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path))
    out = decide(
        {"tool_name": "Task", "tool_input": {"subagent_type": "generalPurpose"}}
    )
    assert out["permission"] == "deny"


def test_subagent_start_event_without_type_denied(
    deny_all_enforced_policy: Path,
) -> None:
    out = decide({"hook_event_name": "subagentStart", "subagent_type": ""})
    assert out["permission"] == "deny"
