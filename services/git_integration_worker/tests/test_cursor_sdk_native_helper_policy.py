"""Native helper allow-set and deny spool policy."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from services.git_integration_worker.cursor_sdk_native_helper_policy import (
    NativeHelperPolicy,
    append_native_helper_attempt,
    harvest_native_helper_attempts,
    native_helper_hook_command,
    resolve_closeout_native_helper_enforcement,
    resolve_native_helper_policy,
)


def test_resolve_closeout_native_helper_enforcement_values() -> None:
    from implement_admission.closeout_models import (
        EffectEntry,
        EffectsManifest,
        SurfaceSection,
    )

    from services.git_integration_worker.cursor_sdk_subagent_capture import (
        SUBAGENT_TASK_EFFECT_OP,
        SUBAGENTS_SURFACE,
    )

    def _subagents_section(
        entries: list[EffectEntry],
    ) -> dict[str, SurfaceSection]:
        return {
            SUBAGENTS_SURFACE: SurfaceSection(
                surface=SUBAGENTS_SURFACE,
                source="stream",
                entries=entries,
            )
        }

    task_manifest = EffectsManifest(
        dispatch_id="d",
        thread_id="t",
        surfaces=_subagents_section(
            [
                EffectEntry(
                    op=SUBAGENT_TASK_EFFECT_OP,
                    target="explore",
                    identity="tc-1",
                ),
            ]
        ),
    )
    empty_subagents_manifest = EffectsManifest(
        dispatch_id="d-empty",
        thread_id="t",
        surfaces=_subagents_section([]),
    )
    assert (
        resolve_closeout_native_helper_enforcement(
            policy_enforcement="unenforced",
            attempts=[],
            manifest=task_manifest,
        )
        == "unenforced"
    )
    # (a) manifest or subagents surface absent
    assert (
        resolve_closeout_native_helper_enforcement(
            policy_enforcement="enforced",
            attempts=[],
            manifest=None,
        )
        == "indeterminate"
    )
    assert (
        resolve_closeout_native_helper_enforcement(
            policy_enforcement="enforced",
            attempts=[{"kind": "explore", "denied": False}],
            manifest=None,
        )
        == "indeterminate"
    )
    no_subagents_manifest = EffectsManifest(
        dispatch_id="d-no-surface",
        thread_id="t",
        surfaces={},
    )
    assert (
        resolve_closeout_native_helper_enforcement(
            policy_enforcement="enforced",
            attempts=[],
            manifest=no_subagents_manifest,
        )
        == "indeterminate"
    )
    # (b1) malformed subagent ops on the surface
    for bad_entry in (
        EffectEntry.model_construct(op=None, target="explore", identity="op-none"),
        EffectEntry(op="", target="explore", identity="op-empty"),
    ):
        malformed_manifest = EffectsManifest(
            dispatch_id="d-malformed-op",
            thread_id="t",
            surfaces=_subagents_section([bad_entry]),
        )
        assert (
            resolve_closeout_native_helper_enforcement(
                policy_enforcement="enforced",
                attempts=[],
                manifest=malformed_manifest,
            )
            == "indeterminate"
        )
    # (b) unrecognised subagent op on the surface
    bad_op_manifest = EffectsManifest(
        dispatch_id="d-bad-op",
        thread_id="t",
        surfaces=_subagents_section(
            [EffectEntry(op="SubagentRun", target="explore", identity="x")]
        ),
    )
    assert (
        resolve_closeout_native_helper_enforcement(
            policy_enforcement="enforced",
            attempts=[],
            manifest=bad_op_manifest,
        )
        == "indeterminate"
    )
    # (c) spool rows without Task entries on the surface
    assert (
        resolve_closeout_native_helper_enforcement(
            policy_enforcement="enforced",
            attempts=[{"kind": "explore", "denied": False}],
            manifest=empty_subagents_manifest,
        )
        == "indeterminate"
    )
    # (d) fewer hook decisions than Task entries
    two_task_manifest = EffectsManifest(
        dispatch_id="d-two",
        thread_id="t",
        surfaces=_subagents_section(
            [
                EffectEntry(
                    op=SUBAGENT_TASK_EFFECT_OP,
                    target="explore",
                    identity="tc-1",
                ),
                EffectEntry(
                    op=SUBAGENT_TASK_EFFECT_OP,
                    target="explore",
                    identity="tc-2",
                ),
            ]
        ),
    )
    assert (
        resolve_closeout_native_helper_enforcement(
            policy_enforcement="enforced",
            attempts=[{"kind": "explore", "denied": False}],
            manifest=two_task_manifest,
        )
        == "not_invoked"
    )
    assert (
        resolve_closeout_native_helper_enforcement(
            policy_enforcement="enforced",
            attempts=[],
            manifest=task_manifest,
        )
        == "not_invoked"
    )
    # (e) Task entries covered by spool decisions
    assert (
        resolve_closeout_native_helper_enforcement(
            policy_enforcement="enforced",
            attempts=[{"kind": "explore", "denied": True}],
            manifest=task_manifest,
        )
        == "enforced"
    )
    # (f) empty subagents surface, no spool rows
    assert (
        resolve_closeout_native_helper_enforcement(
            policy_enforcement="enforced",
            attempts=[],
            manifest=empty_subagents_manifest,
        )
        == "enforced"
    )


def test_native_helper_hook_entry_has_no_matcher_key() -> None:
    from services.git_integration_worker.cursor_sdk_native_helper_policy import (
        _native_helper_hook_entry,
    )

    entry = _native_helper_hook_entry(native_helper_hook_command())
    assert entry["failClosed"] is True
    assert entry["timeout"] == 5
    # Bug: matcher "task" skipped hook for capital Task and subagentStart explore — see
    # workspaces://universal-llm-gateway/tmp/reviews/closeouts/42dd4679-160e-44f1-a4f9-fe4fcb06afbf.md
    assert "matcher" not in entry


def test_default_deny_unknown_kind() -> None:
    policy = resolve_native_helper_policy(packet_text="", contract="implement")
    assert policy.allows("generalPurpose") is False
    assert policy.allows("unspecified") is False


def test_explore_allowed_when_packet_opt_in() -> None:
    packet = "native_helper_allow: explore\n"
    policy = resolve_native_helper_policy(packet_text=packet, contract="implement")
    assert policy.allows("explore") is True
    assert policy.allows("generalPurpose") is False


def test_packet_opt_in_intersect_allowlist() -> None:
    policy = resolve_native_helper_policy(
        packet_text="native_helper_allow: explore, generalPurpose\n",
        contract="implement",
        enforcement="enforced",
    )
    assert policy.allows("explore") is True
    assert policy.allows("generalPurpose") is False


def test_denial_recorded_in_spool_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from services.git_integration_worker import cursor_sdk_native_helper_policy as mod

    events: list = []
    monkeypatch.setattr(
        "services.git_integration_worker.cursor_sdk_run_limits_events.emit_frontier_event",
        lambda event: events.append(event),
    )
    monkeypatch.setattr(mod, "native_helper_spool_dir", lambda: tmp_path)
    append_native_helper_attempt(
        "d-test",
        {"kind": "generalPurpose", "denied": True},
    )
    attempts = harvest_native_helper_attempts("d-test")
    assert len(attempts) == 1
    assert attempts[0]["denied"] is True
    assert not events


def test_emit_native_helper_denials_for_harvest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from services.git_integration_worker import cursor_sdk_native_helper_policy as mod

    events: list = []
    monkeypatch.setattr(
        "services.git_integration_worker.cursor_sdk_run_limits_events.emit_frontier_event",
        lambda event: events.append(event),
    )
    attempts = [
        {"kind": "generalPurpose", "denied": True},
        {"kind": "explore", "denied": False},
    ]
    count = mod.emit_native_helper_denials_for_harvest(
        dispatch_id="d-deny-harvest",
        thread_id="t1",
        attempts=attempts,
    )
    assert count == 1
    denied = [e for e in events if e.signal == "frontier.sdk.native.helper.denied"]
    assert len(denied) == 1
    assert denied[0].payload["dispatch_id"] == "d-deny-harvest"
    assert denied[0].payload["kind"] == "generalpurpose"


def test_unenforced_stated_when_sdk_outside_probe_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from services.git_integration_worker.cursor_sdk_native_helper_policy import (
        resolve_native_helper_enforcement,
    )

    monkeypatch.setattr(
        "services.git_integration_worker.cursor_sdk_native_helper_policy.installed_cursor_sdk_version",
        lambda: "0.0.1",
    )
    assert resolve_native_helper_enforcement() == "unenforced"


def test_breach_emitted_for_disallowed_harvested_kind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from implement_admission.closeout_models import (
        EffectEntry,
        EffectsManifest,
        SurfaceSection,
    )

    from services.git_integration_worker import cursor_sdk_native_helper_policy as mod
    from services.git_integration_worker.cursor_sdk_subagent_capture import (
        SUBAGENTS_SURFACE,
    )

    events: list = []
    monkeypatch.setattr(
        "services.git_integration_worker.cursor_sdk_run_limits_events.emit_frontier_event",
        lambda event: events.append(event),
    )
    policy = NativeHelperPolicy(
        allow_kinds=frozenset({"explore"}),
        enforcement="enforced",
    )
    manifest = EffectsManifest(
        dispatch_id="d-breach",
        thread_id="24956",
        surfaces={
            SUBAGENTS_SURFACE: SurfaceSection(
                surface=SUBAGENTS_SURFACE,
                source="stream",
                entries=[
                    EffectEntry(
                        op="Task",
                        target="generalPurpose",
                        identity="tc-1",
                    )
                ],
            )
        },
    )
    mod.emit_native_helper_breaches_for_harvest(
        dispatch_id="d-breach",
        thread_id="24956",
        policy=policy,
        attempts=[],
        manifest=manifest,
    )
    breach = [e for e in events if e.signal == "frontier.sdk.native.helper.breach"]
    assert len(breach) == 1
    assert breach[0].payload["kind"] == "generalpurpose"


def test_breach_skipped_when_unenforced(monkeypatch: pytest.MonkeyPatch) -> None:
    from implement_admission.closeout_models import (
        EffectEntry,
        EffectsManifest,
        SurfaceSection,
    )

    from services.git_integration_worker import cursor_sdk_native_helper_policy as mod
    from services.git_integration_worker.cursor_sdk_subagent_capture import (
        SUBAGENTS_SURFACE,
    )

    events: list = []
    monkeypatch.setattr(
        "services.git_integration_worker.cursor_sdk_run_limits_events.emit_frontier_event",
        lambda event: events.append(event),
    )
    policy = NativeHelperPolicy(
        allow_kinds=frozenset({"explore"}),
        enforcement="unenforced",
    )
    manifest = EffectsManifest(
        dispatch_id="d-no-breach",
        thread_id="1",
        surfaces={
            SUBAGENTS_SURFACE: SurfaceSection(
                surface=SUBAGENTS_SURFACE,
                source="stream",
                entries=[
                    EffectEntry(
                        op="Task",
                        target="generalPurpose",
                        identity="tc-1",
                    )
                ],
            )
        },
    )
    mod.emit_native_helper_breaches_for_harvest(
        dispatch_id="d-no-breach",
        thread_id="1",
        policy=policy,
        attempts=[],
        manifest=manifest,
    )
    assert not [e for e in events if e.signal == "frontier.sdk.native.helper.breach"]


def test_install_writes_policy_file(tmp_path: Path) -> None:
    from services.git_integration_worker.cursor_sdk_native_helper_policy import (
        install_native_helper_hook,
    )

    cursor_dir = tmp_path / ".cursor"
    cursor_dir.mkdir()
    policy = NativeHelperPolicy(
        allow_kinds=frozenset({"explore"}),
        enforcement="enforced",
    )
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            "services.git_integration_worker.cursor_sdk_native_helper_policy.resolve_native_helper_enforcement",
            lambda: "enforced",
        )
        mp.setattr(
            "services.git_integration_worker.cursor_sdk_native_helper_policy.native_helper_hook_script_path",
            lambda: tmp_path / "hook.py",
        )
        (tmp_path / "hook.py").write_text("# stub\n", encoding="utf-8")
        install_native_helper_hook(cursor_dir, policy=policy)
    data = json.loads((cursor_dir / "hooks.json").read_text(encoding="utf-8"))
    assert "preToolUse" in data["hooks"]
    entry = data["hooks"]["preToolUse"][0]
    assert entry["failClosed"] is True
    # Regression: matcher "task" never ran for tool_name "Task" or subagent_type "explore"
    # (case-sensitive JS RegExp); omit matcher so the hook script filters every invocation.
    assert "matcher" not in entry


def test_spool_append_harvest_uses_operator_home_under_dispatch_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hook runs with dispatch HOME; GIW harvest uses operator_real_home spool."""
    import services.git_integration_worker.cursor_home as home_mod
    from services.git_integration_worker import cursor_sdk_native_helper_policy as mod

    dispatch_root = tmp_path / "cursor-dispatch-homes"
    dispatch_home = dispatch_root / "d-spool-home"
    dispatch_home.mkdir(parents=True)
    operator_home = tmp_path / "operator"
    operator_home.mkdir()
    monkeypatch.setenv("HOME", str(dispatch_home))
    monkeypatch.setenv("CURSOR_DISPATCH_HOME_ROOT", str(dispatch_root))
    monkeypatch.setattr(home_mod, "_DISPATCH_HOME_ROOT", dispatch_root)
    monkeypatch.setattr(home_mod, "_passwd_home", lambda: operator_home)

    mod.append_native_helper_attempt(
        "d-spool",
        {"kind": "generalPurpose", "denied": True},
    )
    attempts = mod.harvest_native_helper_attempts("d-spool")
    assert len(attempts) == 1
    spool = operator_home / ".gateway" / "native-helper-spool" / "d-spool.jsonl"
    assert spool.is_file()
    assert not (dispatch_home / ".gateway").exists()
