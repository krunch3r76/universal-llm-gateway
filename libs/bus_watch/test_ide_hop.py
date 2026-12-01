"""IDE hop defaults (:8 Xvfb) and hop message bindings."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from bus_watch.digest_budget import (
    POLICY_DEFAULTS,
    _IDE_TOOL_CALLS_BACKSTOP,
    _IDE_TOOL_CALLS_THRESHOLD,
    _IDE_TOOL_RESULT_TOKENS_THRESHOLD,
)
from bus_watch.ide_context_hop_monitor import check_cursor_ide_context_hops
from bus_watch.ide_hop import (
    OPERATOR_LOOP,
    build_ide_hop_message,
    cleanup_xvfb_sidebar_on_holder_claim,
    fire_ide_hop,
    policy_gui_host,
    policy_hop_model_knobs,
    policy_judgment_posture,
    validate_hop_model_knobs,
)

pytestmark = pytest.mark.offline

_REPO = Path(__file__).resolve().parents[2]
_TID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


def test_policy_defaults_gui_host_is_xvfb_eight() -> None:
    assert POLICY_DEFAULTS["gui_host"] == ":8"


def test_policy_defaults_judgment_posture_is_distributed() -> None:
    assert POLICY_DEFAULTS["judgment_posture"] == "distributed"


def test_hop_prose_names_tool_result_rule() -> None:
    msg = build_ide_hop_message(
        "18291",
        row="R1 test row",
        arm_labels=[],
        register="attended",
    )
    assert f"tool-result tokens >= {_IDE_TOOL_RESULT_TOKENS_THRESHOLD}" in msg
    assert f"tool_calls >= {_IDE_TOOL_CALLS_THRESHOLD}" in msg
    assert f"backstop tool_calls >= {_IDE_TOOL_CALLS_BACKSTOP}" in msg


def test_build_ide_hop_message_default_includes_advisor_triggers() -> None:
    msg = build_ide_hop_message(
        "18291",
        row="R1 test row",
        arm_labels=[],
        register="attended",
    )
    assert "intent to plan" in msg
    assert "Use the lean-dispatch skill" in msg
    assert "You advise the next move" in msg
    assert "cursor/gemini-4-argon" in msg
    assert "no live argon call while K73" not in msg
    assert "2026-11-13" not in msg


def test_in_seat_posture_keeps_in_seat_ladder() -> None:
    msg = build_ide_hop_message(
        "18460",
        row="R1 test row",
        arm_labels=[],
        register="attended",
        judgment_posture="in_seat",
    )
    assert "judgment_posture=in_seat" in msg
    assert "no Argon confer" in msg
    assert "outsource regular judgment/design/advice" not in msg
    assert "§ Peer-house:" in msg
    assert "cursor/gemini-4-argon" not in msg


def test_operator_loop_and_hop_message_bind_proactive_offer_on_issue() -> None:
    assert "confirming or describing" in OPERATOR_LOOP
    assert "proactively state concrete actions" in OPERATOR_LOOP
    msg = build_ide_hop_message(
        "17934",
        row="quiet",
        arm_labels=[],
        register="attended",
        judgment_posture="in_seat",
    )
    assert "advisor consult" in msg
    assert "proactively offer concrete remedial actions" in msg
    assert "cursor/gemini-4-argon" not in msg


def test_hop_message_distributed_binds_advisor_triggers_and_opus_check() -> None:
    msg = build_ide_hop_message(
        "18291",
        row="R1 test row",
        arm_labels=[],
        register="attended",
        judgment_posture="distributed",
    )
    assert "cursor/grok-4.7 (effort=xhigh)" in msg
    assert "cursor/gemini-4-argon" in msg
    assert "cdp/opus-5.5" in msg
    assert "muse-wonder" not in msg
    assert "an open fork" in msg
    assert "outsource regular judgment/design/advice" not in msg


def test_hop_message_divergent_mentions_advisor_or_grok_not_unconditional_argon() -> None:
    msg = build_ide_hop_message(
        "18291",
        row="R1 test row",
        arm_labels=[],
        register="attended",
    )
    assert "divergent-ideation-v1" in msg
    assert "consult_ref" in msg
    assert "divergent_ideation_degraded_18362" not in msg


def test_hop_message_ladder_drops_cdp_opus_5_design_route() -> None:
    msg = build_ide_hop_message(
        "18291",
        row="R1 test row",
        arm_labels=[],
        register="attended",
    )
    assert "cdp/opus-5 (design/judgment)" not in msg
    assert "cdp/opus-5.5" in msg


def test_build_ide_hop_message_is_deterministic() -> None:
    kwargs = {
        "row": "R1 test row",
        "arm_labels": ["watcher-18291"],
        "register": "attended",
        "tip_cp_ordinal": 42,
    }
    first = build_ide_hop_message("18291", **kwargs)
    second = build_ide_hop_message("18291", **kwargs)
    assert first == second


def test_policy_judgment_posture_defaults_to_distributed_without_tick_state(
    tmp_path: Path,
) -> None:
    with patch("bus_watch.ide_hop.WATCH_DIR", tmp_path):
        assert policy_judgment_posture("18291") == "distributed"


def test_policy_judgment_posture_reads_override_from_tick_file(tmp_path: Path) -> None:
    (tmp_path / "liaison-18460.tick.json").write_text(
        json.dumps({"policy": {"judgment_posture": "in_seat"}}),
        encoding="utf-8",
    )
    with patch("bus_watch.ide_hop.WATCH_DIR", tmp_path):
        assert policy_judgment_posture("18460", watch_dir=tmp_path) == "in_seat"


def test_policy_gui_host_defaults_to_eight_without_tick_state(tmp_path: Path) -> None:
    with patch("bus_watch.ide_hop.WATCH_DIR", tmp_path):
        assert policy_gui_host("18291") == ":8"


def test_build_ide_hop_message_includes_hop_xvfb_line() -> None:
    msg = build_ide_hop_message(
        "18291",
        row="R1 test row",
        arm_labels=[],
        register="attended",
    )
    assert "HOP:" in msg
    assert "Use the hop skill" in msg
    assert "Glass host :8" in msg
    assert "Do not run scripts/liaison-ide-hop.py" in msg
    assert 'budget.stop_class == \'CONTEXT_BUDGET\'' in msg
    assert "Root 18291" in msg
    assert "policy.hop_model_knobs" in msg
    assert "createAgent on :8 and orion-node" in msg


def test_policy_hop_model_knobs_defaults_high_without_tick(tmp_path: Path) -> None:
    with patch("bus_watch.ide_hop.WATCH_DIR", tmp_path):
        assert policy_hop_model_knobs("18528", watch_dir=tmp_path) == {
            "effort": "high",
            "fast": "false",
        }


def test_policy_hop_model_knobs_per_root_override(tmp_path: Path) -> None:
    (tmp_path / "liaison-18528.tick.json").write_text(
        json.dumps(
            {"policy": {"hop_model_knobs": {"effort": "high", "fast": "false"}}}
        ),
        encoding="utf-8",
    )
    (tmp_path / "liaison-99999.tick.json").write_text(
        json.dumps(
            {"policy": {"hop_model_knobs": {"effort": "low", "fast": "false"}}}
        ),
        encoding="utf-8",
    )
    with patch("bus_watch.ide_hop.WATCH_DIR", tmp_path):
        assert policy_hop_model_knobs("18528", watch_dir=tmp_path) == {
            "effort": "high",
            "fast": "false",
        }
        assert policy_hop_model_knobs("99999", watch_dir=tmp_path)["effort"] == "low"


def test_validate_hop_model_knobs_rejects_unknown_effort() -> None:
    assert validate_hop_model_knobs({"effort": "turbo", "fast": "false"}) is not None


def test_fire_ide_hop_rejects_invalid_hop_knobs_before_launch() -> None:
    seal = {"ok": True, "bus_turn": 1}
    with (
        patch("bus_watch.ide_hop.durable_write_text"),
        patch(
            "bus_watch.ide_hop.policy_hop_model_knobs",
            return_value={"effort": "invalid", "fast": "false"},
        ),
    ):
        out = fire_ide_hop(
            "resume 18291",
            root_id="18291",
            seal=seal,
            gui_host=":8",
            dry_run=False,
        )
    assert out.get("ok") is False
    assert out.get("phase") == "hop_model_knobs_invalid"


def test_build_ide_hop_message_uses_orion_gui_host() -> None:
    msg = build_ide_hop_message(
        "18528",
        row="R1 test row",
        arm_labels=[],
        register="attended",
        gui_host="orion-node",
    )
    assert "Use the hop skill" in msg
    assert "Glass host orion-node" in msg


def test_fire_ide_hop_defaults_gui_host_to_eight_dry_run() -> None:
    seal = {"ok": True, "bus_turn": 1}
    with patch("bus_watch.ide_hop.durable_write_text"):
        out = fire_ide_hop(
            "resume 18291",
            root_id="18291",
            seal=seal,
            gui_host=None,
            dry_run=True,
        )
    assert out.get("ok") is True
    assert out.get("gui_host") == ":8"


def _load_hop_module(name: str):
    hop_path = _REPO / "scripts" / "liaison-ide-hop.py"
    spec = importlib.util.spec_from_file_location(name, hop_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_liaison_ide_hop_auto_resolves_transcript_from_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bus_watch import fable_lock as fl
    from bus_watch import ide_hop_mutex as ihm

    real_watch = fl.WATCH_DIR
    host_hop_lock = real_watch / "liaison-18291.hop.lock"
    had_host_lock = host_hop_lock.is_file()
    host_lock_bytes = host_hop_lock.read_bytes() if had_host_lock else b""
    host_hop_lock.unlink(missing_ok=True)

    watch = tmp_path / "watchers"
    watch.mkdir()
    (watch / "liaison-fable-18291.lock").write_text(
        json.dumps({"holder": f"ide:{_TID}", "root": "18291"}),
        encoding="utf-8",
    )
    (watch / "liaison-18291.tick.json").write_text(
        json.dumps({"register": "attended", "policy": {"now_row": "R1"}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(fl, "WATCH_DIR", watch)
    monkeypatch.setattr(ihm, "WATCH_DIR", watch)

    hop_mod = _load_hop_module("liaison_ide_hop_auto_tid_lock")
    monkeypatch.setattr(hop_mod, "WATCH_DIR", watch)
    captured: dict[str, str] = {}

    def _fake_seal(root, *, transcript_id, preamble):  # noqa: ANN001
        captured["transcript_id"] = transcript_id
        return {"ok": True, "bus_turn": 1}

    monkeypatch.setattr(hop_mod, "harvest_judgment_turns", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(
        hop_mod,
        "build_digest",
        lambda *a, **k: {"policy": {"now_row": "R1"}},
    )
    monkeypatch.setattr(hop_mod, "resolve_now_row", lambda d: ("R1", "policy"))
    monkeypatch.setattr(
        hop_mod,
        "format_now_line",
        lambda raw, src, digest, **k: str(raw or ""),
    )
    monkeypatch.setattr(hop_mod, "hop_qualifies", lambda **k: {"ok": True})
    monkeypatch.setattr(hop_mod, "seal_hop_window", _fake_seal)
    monkeypatch.setattr(
        hop_mod,
        "fire_ide_hop",
        lambda *a, **k: {"ok": True, "phase": "dry"},
    )
    monkeypatch.setattr(hop_mod, "live_watcher_labels", lambda *a, **k: [])
    monkeypatch.setattr(hop_mod, "tick_register", lambda *a, **k: "attended")
    monkeypatch.setattr(hop_mod, "policy_gui_host", lambda *a, **k: ":8")

    monkeypatch.setattr(
        sys,
        "argv",
        ["liaison-ide-hop.py", "--root", "18291", "--dry-run"],
    )
    try:
        assert hop_mod.main() == 0
        assert captured["transcript_id"] == _TID
    finally:
        host_hop_lock.unlink(missing_ok=True)
        if had_host_lock:
            host_hop_lock.write_bytes(host_lock_bytes)


@patch("bus_watch.ide_context_hop_monitor._run_ide_hop")
@patch("bus_watch.ide_context_hop_monitor._budget_for_root")
def test_check_cursor_ide_context_hops_triggers_liaison_hop(
    mock_budget: MagicMock,
    mock_hop: MagicMock,
) -> None:
    mock_budget.return_value = {
        "stop_class": "CONTEXT_BUDGET",
        "transcript_id": _TID,
    }
    mock_hop.return_value = subprocess.CompletedProcess(
        args=[], returncode=0, stdout='{"ok": true}', stderr=""
    )
    store = MagicMock()
    store.subscriptions.return_value = [
        {
            "surface": "cursor",
            "thread_scope": "18291",
            "display": "8",
            "state": "subscribed",
        }
    ]
    mark: dict[str, float] = {}
    check_cursor_ide_context_hops(store, mark=mark, now=1000.0)
    mock_hop.assert_called_once_with("18291", _TID, gui_host=":8")
    assert mark.get("check:18291") == 1000.0


@patch("bus_watch.ide_context_hop_monitor._run_ide_hop")
@patch("bus_watch.ide_context_hop_monitor._budget_for_root")
def test_check_cursor_ide_context_hops_passes_orion_gui_host(
    mock_budget: MagicMock,
    mock_hop: MagicMock,
) -> None:
    mock_budget.return_value = {
        "stop_class": "CONTEXT_BUDGET",
        "transcript_id": _TID,
    }
    mock_hop.return_value = subprocess.CompletedProcess(
        args=[], returncode=0, stdout='{"ok": true}', stderr=""
    )
    store = MagicMock()
    store.subscriptions.return_value = [
        {
            "surface": "cursor",
            "thread_scope": "18291",
            "display": "orion-node",
            "state": "subscribed",
        }
    ]
    mark: dict[str, float] = {}
    check_cursor_ide_context_hops(store, mark=mark, now=1000.0)
    mock_hop.assert_called_once_with("18291", _TID, gui_host="orion-node")


@patch("bus_watch.ide_context_hop_monitor._run_ide_hop")
@patch("bus_watch.ide_context_hop_monitor._budget_for_root")
def test_check_cursor_ide_context_hops_skips_generating_without_hop(
    mock_budget: MagicMock,
    mock_hop: MagicMock,
) -> None:
    mock_budget.return_value = {
        "stop_class": "CONTEXT_BUDGET",
        "transcript_id": _TID,
        "glass_status": "generating",
    }
    store = MagicMock()
    store.subscriptions.return_value = [
        {
            "surface": "cursor",
            "thread_scope": "18291",
            "display": "8",
            "state": "subscribed",
        }
    ]
    mark: dict[str, float] = {}
    check_cursor_ide_context_hops(store, mark=mark, now=1000.0)
    mock_hop.assert_not_called()
    assert f"hop:18291:{_TID}" not in mark


def test_cleanup_xvfb_sidebar_passes_orion_debug_url() -> None:
    with (
        patch("bus_watch.ide_hop.is_cursor_xvfb_host", return_value=True),
        patch("bus_watch.ide_hop.policy_gui_host", return_value="orion-node"),
        patch("bus_watch.ide_hop.read_lock", return_value={"holder": f"ide:{_TID}"}),
        patch(
            "cursor_bridge.cursor_agents_hop.prune_cursor_agents_predecessors",
            return_value={"ok": True},
        ) as mock_prune,
    ):
        cleanup_xvfb_sidebar_on_holder_claim("18528", f"ide:{_TID}")
    assert mock_prune.call_args.kwargs["debug_url"] == "http://127.0.0.1:19338"
    assert mock_prune.call_args.kwargs["only_retired"] is True


def test_bus_watch_repo_root_prefers_valid_project_root_over_stray_nested(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stale nested universal-llm-gateway/ without libs must not win over PROJECT_ROOT."""
    (tmp_path / "libs" / "bus_watch").mkdir(parents=True)
    stray = tmp_path / "universal-llm-gateway"
    stray.mkdir()
    (stray / "tmp" / "watchers").mkdir(parents=True)
    monkeypatch.setenv("PROJECT_ROOT", str(tmp_path))
    from bus_watch.fable_lock import bus_watch_repo_root

    assert bus_watch_repo_root() == tmp_path


def test_fire_ide_hop_fired_and_landed_writes_one_ide_hop_row_no_spawn_hop() -> None:
    seal = {"ok": True, "bus_turn": 1}
    with (
        patch("bus_watch.ide_hop.durable_write_text"),
        patch("bus_watch.ide_hop.find_transcript_with_hop_header", return_value=("tid-1", {})),
        patch("bus_watch.house_journal.append_house_action") as append,
    ):
        out = fire_ide_hop(
            "resume 10479\n",
            root_id="10479",
            seal=seal,
            gui_host=":8",
            dry_run=False,
            hop_mutex_preheld=True,
        )
    assert out.get("ok") is True
    assert out.get("phase") == "landed"
    append.assert_called_once()
    assert append.call_args.args[1] == "ide_hop"
    kinds = [c.args[1] for c in append.call_args_list]
    assert "spawn_hop" not in kinds


def test_fire_ide_hop_dry_run_writes_no_row() -> None:
    with (
        patch("bus_watch.ide_hop.durable_write_text"),
        patch("bus_watch.house_journal.append_house_action") as append,
    ):
        out = fire_ide_hop(
            "resume 10479",
            root_id="10479",
            seal={"ok": True, "bus_turn": 1},
            gui_host=":8",
            dry_run=True,
        )
    assert out.get("ok") is True
    append.assert_not_called()


def test_fire_ide_hop_seal_missing_writes_no_row() -> None:
    with patch("bus_watch.house_journal.append_house_action") as append:
        out = fire_ide_hop(
            "resume 10479",
            root_id="10479",
            seal={"ok": False},
            gui_host=":8",
            dry_run=True,
        )
    assert out.get("ok") is False
    append.assert_not_called()
