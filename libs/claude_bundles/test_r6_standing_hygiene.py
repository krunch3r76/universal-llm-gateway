"""P-T standing hygiene / TTL custody fences (R6 packet selectors T0–T6, H)."""

from __future__ import annotations

import copy
import json
import multiprocessing
import os
import signal
import subprocess
import threading
import time
import types
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import claude_bundles.cdp_registry.hygiene as hygiene_mod
from claude_bundles import cdp_lane_reaper as lane_reaper
from claude_bundles import cdp_registry as reg
from claude_bundles import cdp_registry_store as store
from claude_bundles.cdp_registry.dormant import make_dormant
from claude_bundles.cdp_registry.dormant_drain import (
    _release_unbound_host,
    drain_live_hosts_to_dormant,
)
from claude_bundles.cdp_registry.execution_state import (
    EXECUTION_IN_FLIGHT_TTL_S,
    FOLLOWUP_IN_FLIGHT_TTL_S,
    execution_state_for_execution_id,
    expire_stale_in_flight,
    row_execution_in_flight,
)
from claude_bundles.cdp_registry.hygiene import (
    _hygiene_should_retain,
    hygiene_reclaim_extended,
    reclaim_best_effort,
)
from claude_bundles.cdp_registry.models import STALE_ACTIVE_TTL_S

pytestmark = pytest.mark.offline

_NOW = 1_700_000_000.0
_PROFILE_MARKER = b"hygiene-profile-marker"

# Real signal and reap syscalls, bound at import. Collection imports this module
# before any fixture runs, so these are the kernel entry points and not the
# recorders that the autouse ``cdp_lane_signal_recorder`` fixture (conftest.py)
# installs over ``os.kill`` / ``os.killpg`` for the length of each test.
# ``Popen.kill`` and ``Process.kill`` look ``os.kill`` up at call time, so inside
# a test they send nothing; only these saved references reach a child.
_REAL_KILL = os.kill
_REAL_WAITPID = os.waitpid
if not isinstance(_REAL_KILL, types.BuiltinFunctionType) or not isinstance(
    _REAL_WAITPID, types.BuiltinFunctionType
):
    raise RuntimeError(
        "test_r6_standing_hygiene was imported while os.kill or os.waitpid was "
        "patched; supervised children could not be stopped or reaped"
    )
# Reaping a SIGKILLed child takes milliseconds. Reaching this bound is a failure.
_REAP_TIMEOUT_S = 10.0


def _custody(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "schema": 1,
        "registration_id": "rid-prot",
        "job_authority": "job_authority",
        "job_id": "job-1",
        "owner_binding_id": "bind-1",
        "owner_ref": "owner-ref",
        "owner_epoch": 1,
        "proof_digest": None,
        "admission_op_id": None,
        "request_fingerprint": None,
        "custody_state": "owned",
    }
    base.update(overrides)
    return base


def _execution_entry(
    *,
    execution_id: str = "exec-1",
    state: str = "seated",
    kind: str = "execution",
    age_s: float,
    now: float = _NOW,
) -> dict[str, Any]:
    started = now - age_s
    return {
        "execution_id": execution_id,
        "state": state,
        "kind": kind,
        "started_at": started,
        "updated_at": started,
        "holder_pid": 4242,
    }


def _child_ticks(pid: int) -> int:
    with open(f"/proc/{pid}/stat", encoding="utf-8") as handle:
        return int(handle.read().split()[21])


@pytest.fixture
def isolated_registry(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    root = tmp_path / "cdp-registry"
    root.mkdir()
    regs = root / "registrations"
    regs.mkdir()
    (root / "registry.jsonl").write_text("")
    monkeypatch.setattr(store, "REGISTRY_DIR", root)
    monkeypatch.setattr(store, "REGISTRY_LOG", root / "registry.jsonl")
    monkeypatch.setattr(store, "ACTIVE_JSON", root / "active.json")
    monkeypatch.setattr(store, "PORTS_LOCK", root / "ports.lock")
    monkeypatch.setattr(store, "REGISTRATIONS_DIR", regs)
    monkeypatch.setattr(reg, "REGISTRY_DIR", root)
    monkeypatch.setattr(reg, "REGISTRY_LOG", root / "registry.jsonl")
    monkeypatch.setattr(reg, "ACTIVE_JSON", root / "active.json")
    monkeypatch.setattr(reg, "PORTS_LOCK", root / "ports.lock")
    monkeypatch.setattr(reg, "REGISTRATIONS_DIR", regs)
    monkeypatch.setattr(reg, "_HELD_LOCKS", {})
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    monkeypatch.setattr(
        reg.cdp_lane,
        "profile_for",
        lambda suffix: profiles / f"claude-ai-chrome-profile-{suffix}",
    )
    trash = tmp_path / "reclaim-trash"
    trash.mkdir()
    monkeypatch.setattr(reg, "RECLAIM_TRASH_DIR", trash)
    monkeypatch.setattr(reg.cdp_lane, "chrome_port_for_profile", lambda _p: None)
    return root


@pytest.fixture
def real_pid_liveness(monkeypatch: pytest.MonkeyPatch) -> None:
    """Bypass autouse os.kill recorder for hygiene/reaper liveness probes."""

    def _proc_alive(pid: int) -> bool:
        if not isinstance(pid, int) or isinstance(pid, bool):
            return False
        return Path(f"/proc/{pid}").exists()

    monkeypatch.setattr(hygiene_mod, "_pid_alive", _proc_alive)
    monkeypatch.setattr(lane_reaper, "_default_pid_alive", _proc_alive)


@pytest.fixture
def event_sink(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    recorded: list[dict[str, Any]] = []

    def _emit(event: Any) -> None:
        payload = getattr(event, "__dict__", event)
        if not isinstance(payload, dict):
            payload = {"value": payload}
        recorded.append(payload)

    monkeypatch.setattr(
        "claude_bundles.cdp_registry_events.emit",
        _emit,
    )
    return recorded


def _write_active(rows: dict[str, dict[str, Any]]) -> None:
    with store.ports_lock():
        store.write_active(rows)


def _load_row(rid: str) -> dict[str, Any]:
    active = store.load_active()
    row = active[rid]
    assert isinstance(row, dict)
    return row


def _log_text(isolated_registry: Path) -> str:
    path = isolated_registry / "registry.jsonl"
    return path.read_text() if path.exists() else ""


def _log_lines_naming(isolated_registry: Path, registration_id: str) -> list[str]:
    return [
        line
        for line in _log_text(isolated_registry).splitlines()
        if registration_id in line
    ]


def _spawn_sleep_child() -> subprocess.Popen[str]:
    return subprocess.Popen(
        ["sleep", "3600"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        text=True,
        start_new_session=True,
    )


def _stop_child(*children: subprocess.Popen[str]) -> None:
    """SIGKILL each supervised child and witness its exit through ``wait``.

    The signal goes through the real ``os.kill`` saved at import, because the
    autouse recorder swallows ``os.kill`` inside a test. A child that ``poll``
    reports running has not been reaped, so its pid is still ours and cannot
    have been reused. Every running child is signalled before any is waited on,
    so a failure on one never leaves another running. A child that does not
    exit, or exits for any reason other than this SIGKILL, fails the test.
    """
    running = [child for child in children if child.poll() is None]
    for child in running:
        _REAL_KILL(child.pid, signal.SIGKILL)
    assert os.waitpid is _REAL_WAITPID, "os.waitpid is patched; exit cannot be witnessed"
    for child in running:
        child.wait(timeout=_REAP_TIMEOUT_S)
        assert child.returncode == -signal.SIGKILL, (
            f"child {child.pid} was not reaped by SIGKILL: returncode={child.returncode}"
        )
    for child in children:
        assert child.returncode is not None, f"child {child.pid} was not reaped"


def _protected_host_row(
    *,
    rid: str = "rid-prot",
    port: int = 9223,
    profile_suffix: str = "reg-prot01",
    profile: Path,
    child: subprocess.Popen[str],
    custody: dict[str, Any],
    execution: dict[str, Any],
    readiness: str | None = "ready",
    status: str = "active",
) -> dict[str, Any]:
    ticks = _child_ticks(child.pid)
    row: dict[str, Any] = {
        "registration_id": rid,
        "port": port,
        "profile_suffix": profile_suffix,
        "profile": str(profile),
        "holder": "seat-a",
        "status": status,
        "chrome_pid": child.pid,
        "root_starttime_ticks": ticks,
        "holder_pid": child.pid,
        "chat_url": "https://claude.ai/cowork/cse_prot",
        "custody": {**custody, "registration_id": rid},
        "execution_state": execution,
    }
    if readiness is not None:
        row["registration_readiness"] = readiness
    profile.mkdir(parents=True, exist_ok=True)
    profile.joinpath("marker").write_bytes(_PROFILE_MARKER)
    return row


def _legacy_host_row(
    *,
    rid: str = "rid-legacy",
    port: int = 9224,
    profile_suffix: str = "reg-leg01",
    profile: Path,
    execution: dict[str, Any],
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "registration_id": rid,
        "port": port,
        "profile_suffix": profile_suffix,
        "profile": str(profile),
        "holder": "seat-b",
        "status": "active",
        "chrome_pid": 99999,
        "holder_pid": 88888,
        "execution_state": execution,
    }
    profile.mkdir(parents=True, exist_ok=True)
    return row


def _assert_row_bytes_unchanged(before: dict[str, Any], after: dict[str, Any]) -> None:
    assert before == after


def _assert_no_journal_for(
    isolated_registry: Path, rid: str, event_sink: list[dict[str, Any]]
) -> None:
    assert _log_lines_naming(isolated_registry, rid) == []
    for event in event_sink:
        blob = json.dumps(event, default=str)
        assert rid not in blob


def _assert_recoverable_child(
    row: dict[str, Any],
    child: subprocess.Popen[str],
    profile: Path,
) -> None:
    assert row["chrome_pid"] == child.pid
    assert _child_ticks(child.pid) == row["root_starttime_ticks"]
    assert profile.joinpath("marker").read_bytes() == _PROFILE_MARKER
    assert row.get("seat_closed_at") is None
    assert child.poll() is None


def _stub_run_hygiene_once_externals(
    monkeypatch: pytest.MonkeyPatch, order: list[str] | None = None
) -> None:
    def _wrap(name: str, fn: Callable[..., Any]) -> Callable[..., Any]:
        def _inner(*args: Any, **kwargs: Any) -> Any:
            if order is not None:
                order.append(name)
            return fn(*args, **kwargs)

        return _inner

    monkeypatch.setattr(
        "claude_bundles.cdp_registry.dormant_drain.drain_live_hosts_to_dormant",
        _wrap("drain", drain_live_hosts_to_dormant),
    )
    monkeypatch.setattr(
        "claude_bundles.cdp_registry.tab_rows.sweep_kept_tab_rows",
        _wrap("sweep_kept", lambda: []),
    )
    monkeypatch.setattr(
        "claude_bundles.cdp_registry.reclaim_dormant_rows",
        _wrap("reclaim_dormant", reg.reclaim_dormant_rows),
    )
    monkeypatch.setattr(
        "claude_bundles.cdp_registry.hygiene_reclaim_extended",
        _wrap("reclaim_extended", reg.hygiene_reclaim_extended),
    )
    monkeypatch.setattr(
        "claude_bundles.cse_session_obligations.sweep_wake_owed_ttl",
        _wrap("wake_ttl", lambda **_k: []),
    )
    monkeypatch.setattr(
        "browser_governance.census.run_census_throttled",
        _wrap("census", lambda **_k: None),
    )


def _mp_flip_row_to_protected_under_lock(
    rid: str,
    hold: Any,
    proceed: Any,
) -> None:
    """Child process: hold ports_lock until proceed, then write protected custody."""
    with store.ports_lock():
        hold.set()
        if not proceed.wait(timeout=20):
            return
        active = store.load_active()
        row = dict(active[rid])
        row["registration_readiness"] = "ready"
        custody = {
            "schema": 1,
            "registration_id": rid,
            "job_authority": "job_authority",
            "job_id": "job-1",
            "owner_binding_id": "bind-1",
            "owner_ref": "owner-ref",
            "owner_epoch": 1,
            "proof_digest": None,
            "admission_op_id": None,
            "request_fingerprint": None,
            "custody_state": "transfer_pending",
        }
        row["custody"] = custody
        active[rid] = row
        store.write_active(active)


@pytest.mark.parametrize(
    ("readiness", "custody_state", "kind", "age_s", "state"),
    [
        ("pending", "owned", "execution", EXECUTION_IN_FLIGHT_TTL_S + 1, "seated"),
        ("paused", "owned", "execution", EXECUTION_IN_FLIGHT_TTL_S + 1, "streaming"),
        ("ready", "transfer_pending", "execution", EXECUTION_IN_FLIGHT_TTL_S + 1, "seated"),
        ("ready", "cleanup_pending", "execution", EXECUTION_IN_FLIGHT_TTL_S + 1, "streaming"),
        ("ready", "owned", "execution", EXECUTION_IN_FLIGHT_TTL_S + 1, "seated"),
        ("ready", "owned", "followup", FOLLOWUP_IN_FLIGHT_TTL_S + 1, "streaming"),
        ("ready", "owned", "execution", EXECUTION_IN_FLIGHT_TTL_S + 1, "streaming"),
        ("stale", "owned", "execution", EXECUTION_IN_FLIGHT_TTL_S + 1, "seated"),
    ],
)
def test_ttl_settle_retains_protected_execution_entry(
    isolated_registry: Path,
    event_sink: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    readiness: str,
    custody_state: str,
    kind: str,
    age_s: float,
    state: str,
) -> None:
    """T1 — TTL settle retains protected in-flight rows; legacy control still expires."""
    monkeypatch.setattr(time, "time", lambda: _NOW)
    child = _spawn_sleep_child()
    try:
        profile = reg.cdp_lane.profile_for("reg-prot01")
        execution = _execution_entry(kind=kind, state=state, age_s=age_s)
        custody = _custody(custody_state=custody_state)
        prot = _protected_host_row(
            profile=profile, child=child, custody=custody, execution=execution, readiness=readiness
        )
        before = copy.deepcopy(prot)
        legacy_profile = reg.cdp_lane.profile_for("reg-leg01")
        legacy = _legacy_host_row(
            profile=legacy_profile,
            execution=_execution_entry(
                execution_id="exec-leg",
                kind="execution",
                state="seated",
                age_s=EXECUTION_IN_FLIGHT_TTL_S + 1,
            ),
        )
        _write_active({"rid-prot": prot, "rid-legacy": legacy})

        lookup = execution_state_for_execution_id(
            execution["execution_id"], now=_NOW, active=store.load_active()
        )
        assert lookup is not None
        assert lookup[2] == "expired_by_ttl"
        assert row_execution_in_flight(prot, now=_NOW) is None

        hygiene_reclaim_extended(
            is_listening=lambda _p: False,
            empty_trash=False,
        )

        after = _load_row("rid-prot")
        _assert_row_bytes_unchanged(before, after)
        _assert_no_journal_for(isolated_registry, "rid-prot", event_sink)
        _assert_recoverable_child(after, child, profile)

        legacy_after = _load_row("rid-legacy")
        assert legacy_after["execution_state"]["state"] == "expired"
        assert legacy_after["execution_state"]["reason"] == "ttl"
        legacy_lines = _log_lines_naming(isolated_registry, "rid-legacy")
        assert len([ln for ln in legacy_lines if "execution_state" in ln]) == 1
    finally:
        _stop_child(child)


def test_ttl_settle_cross_process_protect_before_settle(
    isolated_registry: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T2(i) — flip to protected under ports.lock while settle waits; no TTL write."""
    monkeypatch.setattr(time, "time", lambda: _NOW)
    rid = "rid-t2-race"
    row = {
        "registration_id": rid,
        "port": 9231,
        "status": "active",
        "holder": "seat-a",
        "execution_state": _execution_entry(age_s=EXECUTION_IN_FLIGHT_TTL_S + 1),
    }
    _write_active({rid: row})
    before = copy.deepcopy(row)

    ctx = multiprocessing.get_context("fork")
    hold = ctx.Event()
    proceed = ctx.Event()
    proc = ctx.Process(
        target=_mp_flip_row_to_protected_under_lock,
        args=(rid, hold, proceed),
        daemon=True,
    )
    proc.start()
    assert hold.wait(timeout=10)
    errors: list[BaseException] = []

    def _settle() -> None:
        try:
            expire_stale_in_flight(now=_NOW, should_retain=_hygiene_should_retain)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    settle_thread = threading.Thread(target=_settle, daemon=True)
    settle_thread.start()
    time.sleep(0.05)
    proceed.set()
    proc.join(timeout=15)
    settle_thread.join(timeout=15)
    assert not errors
    assert proc.exitcode == 0

    after = _load_row(rid)
    assert after["execution_state"]["state"] in {"seated", "streaming"}
    assert after["custody"]["custody_state"] == "transfer_pending"
    assert _log_lines_naming(isolated_registry, rid) == []
    assert before["execution_state"] == after["execution_state"]


def test_ttl_settle_verified_exit_allows_settle(
    isolated_registry: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T2(ii) — verified exact-child exit allows TTL settle."""
    monkeypatch.setattr(time, "time", lambda: _NOW)
    profile = reg.cdp_lane.profile_for("reg-lock01")
    child = _spawn_sleep_child()
    try:
        ticks = _child_ticks(child.pid)
        row = _protected_host_row(
            rid="rid-lock",
            profile=profile,
            child=child,
            custody=_custody(custody_state="exited"),
            execution=_execution_entry(age_s=EXECUTION_IN_FLIGHT_TTL_S + 1),
        )
        row["custody"]["verified_exit"] = {
            "cleanup_op_id": "cleanup-1",
            "chrome_pid": child.pid,
            "root_starttime_ticks": ticks,
        }
        _write_active({"rid-lock": row})

        expired = expire_stale_in_flight(now=_NOW, should_retain=_hygiene_should_retain)
        assert len(expired) == 1
        settled = _load_row("rid-lock")
        assert settled["execution_state"]["state"] == "expired"
    finally:
        _stop_child(child)


def test_read_side_expiry_grants_no_custody_release(
    isolated_registry: Path,
    event_sink: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T3 — read-side TTL lift does not authorize release of protected rows."""
    monkeypatch.setattr(time, "time", lambda: _NOW)
    child = _spawn_sleep_child()
    try:
        profile = reg.cdp_lane.profile_for("reg-read01")
        row = _protected_host_row(
            profile=profile,
            child=child,
            custody=_custody(),
            execution=_execution_entry(age_s=EXECUTION_IN_FLIGHT_TTL_S + 1, state="streaming"),
        )
        row["holder_pid"] = 1
        before = copy.deepcopy(row)
        _write_active({"rid-read": row})
        assert row_execution_in_flight(row, now=_NOW) is None

        drain = drain_live_hosts_to_dormant(
            is_listening=lambda _p: False,
            is_busy=lambda _rid: False,
            now=_NOW,
        )
        assert "rid-read" in drain.protected
        hygiene_reclaim_extended(
            is_listening=lambda _p: False,
            empty_trash=False,
        )
        after = _load_row("rid-read")
        _assert_row_bytes_unchanged(before, after)
        _assert_no_journal_for(isolated_registry, "rid-read", event_sink)
    finally:
        _stop_child(child)


def test_standing_pass_order_preserves_protected_rows(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T4 — dormant reclaim fenced; controls still reclaim unprotected dormant."""
    monkeypatch.setattr(time, "time", lambda: _NOW)
    order: list[str] = []
    _stub_run_hygiene_once_externals(monkeypatch, order)

    child = _spawn_sleep_child()
    try:
        profile = reg.cdp_lane.profile_for("reg-dorm-prot")
        dormant_prot = _protected_host_row(
            rid="rid-dorm-prot",
            profile=profile,
            child=child,
            custody=_custody(),
            execution=_execution_entry(age_s=10),
            status="dormant",
        )
        dormant_prot["dormant_at"] = _NOW - reg.dormant_ttl_s() - 5
        dormant_prot["chrome_pid"] = None

        unprot_profile = reg.cdp_lane.profile_for("reg-dorm-free")
        dormant_free = {
            "registration_id": "rid-dorm-free",
            "port": 9225,
            "profile_suffix": "reg-dorm-free",
            "profile": str(unprot_profile),
            "status": "dormant",
            "dormant_at": _NOW - reg.dormant_ttl_s() - 5,
            "chrome_pid": None,
        }
        unprot_profile.mkdir(parents=True, exist_ok=True)

        _write_active({"rid-dorm-prot": dormant_prot, "rid-dorm-free": dormant_free})
        from cdp_ask.registry_hygiene_loop import run_hygiene_once

        run_hygiene_once()
        assert order[:4] == ["drain", "sweep_kept", "reclaim_dormant", "reclaim_extended"]
        assert _load_row("rid-dorm-prot")["status"] == "dormant"
        prot_reclaim = [
            line
            for line in _log_text(isolated_registry).splitlines()
            if "dormant_reclaimed" in line and "rid-dorm-prot" in line
        ]
        assert prot_reclaim == []
        free_reclaim = [
            line
            for line in _log_text(isolated_registry).splitlines()
            if "dormant_reclaimed" in line and "rid-dorm-free" in line
        ]
        assert len(free_reclaim) == 1
    finally:
        _stop_child(child)


def test_best_effort_reclaim_preserves_protected_rows(
    isolated_registry: Path,
    event_sink: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T5 — C2 applies when include_stale_active is false."""
    monkeypatch.setattr(time, "time", lambda: _NOW)
    child = _spawn_sleep_child()
    try:
        profile = reg.cdp_lane.profile_for("reg-orph-prot")
        orphan = _protected_host_row(
            rid="rid-orph",
            profile=profile,
            child=child,
            custody=_custody(),
            execution=_execution_entry(age_s=10),
            status="orphaned_alive",
        )
        orphan["orphaned_at"] = _NOW - 99999
        before = copy.deepcopy(orphan)
        _write_active({"rid-orph": orphan})

        reclaim_best_effort()

        after = _load_row("rid-orph")
        _assert_row_bytes_unchanged(before, after)
        _assert_no_journal_for(isolated_registry, "rid-orph", event_sink)
        assert profile.exists()
    finally:
        _stop_child(child)


@pytest.mark.parametrize(
    "branch",
    ["dead_chrome", "stale_active"],
)
def test_post_drain_reapers_preserve_exact_child(
    isolated_registry: Path,
    event_sink: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    real_pid_liveness: None,
    branch: str,
) -> None:
    """T6 — dead-Chrome and stale-active branches retain protected rows (real /proc liveness)."""
    monkeypatch.setattr(time, "time", lambda: _NOW)
    child_prot = _spawn_sleep_child()
    child_ctrl = _spawn_sleep_child()
    try:
        prot_profile = reg.cdp_lane.profile_for("reg-t6-prot")
        ctrl_profile = reg.cdp_lane.profile_for("reg-t6-ctrl")
        execution = _execution_entry(age_s=EXECUTION_IN_FLIGHT_TTL_S + 1, state="streaming")
        prot = _protected_host_row(
            rid="rid-t6-prot",
            port=9232,
            profile=prot_profile,
            child=child_prot,
            custody=_custody(),
            execution=execution,
        )
        ctrl = {
            "registration_id": "rid-t6-ctrl",
            "port": 9233,
            "profile_suffix": "reg-t6-ctrl",
            "profile": str(ctrl_profile),
            "holder": "seat-b",
            "status": "active",
            "chat_url": "https://claude.ai/cowork/cse_ctrl",
            "purpose": "one-shot-ask",
            "chrome_pid": child_ctrl.pid,
            "root_starttime_ticks": _child_ticks(child_ctrl.pid),
            "holder_pid": child_ctrl.pid,
            "execution_state": copy.deepcopy(execution),
        }
        ctrl_profile.mkdir(parents=True, exist_ok=True)
        if branch == "dead_chrome":
            prot["chrome_pid"] = 9_999_991
            ctrl["chrome_pid"] = 9_999_992
        else:
            prot["started_at"] = _NOW - STALE_ACTIVE_TTL_S - 10
            prot["holder_pid"] = 9_999_993
            ctrl["started_at"] = _NOW - STALE_ACTIVE_TTL_S - 10
            ctrl["holder_pid"] = 9_999_994

        before_prot = copy.deepcopy(prot)
        _write_active({"rid-t6-prot": prot, "rid-t6-ctrl": ctrl})

        hygiene_reclaim_extended(
            is_listening=lambda _p: False,
            empty_trash=False,
        )

        after_prot = _load_row("rid-t6-prot")
        _assert_row_bytes_unchanged(before_prot, after_prot)
        _assert_no_journal_for(isolated_registry, "rid-t6-prot", event_sink)
        if branch == "stale_active":
            _assert_recoverable_child(after_prot, child_prot, prot_profile)
        else:
            assert child_prot.poll() is None
            assert prot_profile.joinpath("marker").read_bytes() == _PROFILE_MARKER

        active_after = store.load_active()
        if branch == "dead_chrome":
            ctrl_after = active_after["rid-t6-ctrl"]
            assert ctrl_after.get("status") == "dormant"
            assert ctrl_after.get("chrome_pid") is None
        else:
            assert "rid-t6-ctrl" not in active_after
            stale_lines = [
                ln
                for ln in _log_text(isolated_registry).splitlines()
                if "rid-t6-ctrl" in ln and "stale_active_reap" in ln
            ]
            assert stale_lines
    finally:
        _stop_child(child_prot, child_ctrl)


def test_standing_drain_preserves_protected_rows(
    isolated_registry: Path,
    event_sink: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T0 — upstream drain retains custody-protected hosts."""
    monkeypatch.setattr(time, "time", lambda: _NOW)
    child = _spawn_sleep_child()
    try:
        profile = reg.cdp_lane.profile_for("reg-drain")
        row = _protected_host_row(
            rid="rid-drain",
            profile=profile,
            child=child,
            custody=_custody(),
            execution=_execution_entry(age_s=EXECUTION_IN_FLIGHT_TTL_S + 1),
            status="retained",
        )
        before = copy.deepcopy(row)
        _write_active({"rid-drain": row})

        result = drain_live_hosts_to_dormant(
            is_listening=lambda _p: False,
            is_busy=lambda _rid: False,
            now=_NOW,
        )
        assert result.protected["rid-drain"] == "custody_protected"
        after = _load_row("rid-drain")
        _assert_row_bytes_unchanged(before, after)
        _assert_no_journal_for(isolated_registry, "rid-drain", event_sink)
    finally:
        _stop_child(child)


def test_ttl_settle_run_hygiene_once_retains_protected(
    isolated_registry: Path,
    event_sink: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T1 — standing entry via run_hygiene_once retains protected TTL-aged row."""
    monkeypatch.setattr(time, "time", lambda: _NOW)
    _stub_run_hygiene_once_externals(monkeypatch)
    child = _spawn_sleep_child()
    try:
        profile = reg.cdp_lane.profile_for("reg-rho01")
        execution = _execution_entry(age_s=EXECUTION_IN_FLIGHT_TTL_S + 1)
        prot = _protected_host_row(
            profile=profile,
            child=child,
            custody=_custody(),
            execution=execution,
        )
        before = copy.deepcopy(prot)
        _write_active({"rid-rho": prot})
        from cdp_ask.registry_hygiene_loop import run_hygiene_once

        run_hygiene_once()
        after = _load_row("rid-rho")
        _assert_row_bytes_unchanged(before, after)
        _assert_no_journal_for(isolated_registry, "rid-rho", event_sink)
        _assert_recoverable_child(after, child, profile)
    finally:
        _stop_child(child)


def test_ttl_settle_malformed_custody_retained_via_hygiene_once(
    isolated_registry: Path,
    event_sink: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T1 — malformed custody fail-closed retain through run_hygiene_once."""
    monkeypatch.setattr(time, "time", lambda: _NOW)
    _stub_run_hygiene_once_externals(monkeypatch)
    child = _spawn_sleep_child()
    try:
        profile = reg.cdp_lane.profile_for("reg-mal01")
        prot = _protected_host_row(
            rid="rid-mal",
            profile=profile,
            child=child,
            custody=_custody(custody_state="bogus"),
            execution=_execution_entry(age_s=EXECUTION_IN_FLIGHT_TTL_S + 1),
        )
        before = copy.deepcopy(prot)
        _write_active({"rid-mal": prot})
        from cdp_ask.registry_hygiene_loop import run_hygiene_once

        run_hygiene_once()
        after = _load_row("rid-mal")
        _assert_row_bytes_unchanged(before, after)
        _assert_no_journal_for(isolated_registry, "rid-mal", event_sink)
    finally:
        _stop_child(child)


def test_ttl_settle_event_delivery_unavailable_still_retains(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T1 — event sink unavailable; protected row still retained."""
    monkeypatch.setattr(time, "time", lambda: _NOW)

    def _emit_fail(_event: Any) -> None:
        raise OSError("delivery unavailable")

    monkeypatch.setattr("claude_bundles.cdp_registry_events.emit", _emit_fail)
    child = _spawn_sleep_child()
    try:
        profile = reg.cdp_lane.profile_for("reg-nodel")
        prot = _protected_host_row(
            rid="rid-nodel",
            profile=profile,
            child=child,
            custody=_custody(),
            execution=_execution_entry(age_s=EXECUTION_IN_FLIGHT_TTL_S + 1),
        )
        before = copy.deepcopy(prot)
        _write_active({"rid-nodel": prot})
        hygiene_reclaim_extended(is_listening=lambda _p: False, empty_trash=False)
        after = _load_row("rid-nodel")
        _assert_row_bytes_unchanged(before, after)
    finally:
        _stop_child(child)


def test_status_reclaim_keeps_protected_retained_row(
    isolated_registry: Path,
    event_sink: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R4 — protected retained row is not status-reclaimed (profile/port kept)."""
    monkeypatch.setattr(time, "time", lambda: _NOW)
    child = _spawn_sleep_child()
    try:
        profile = reg.cdp_lane.profile_for("reg-r4")
        row = _protected_host_row(
            rid="rid-r4",
            port=9309,
            profile=profile,
            child=child,
            custody=_custody(),
            execution=_execution_entry(age_s=10),
            status="retained",
        )
        before = copy.deepcopy(row)
        _write_active({"rid-r4": row})

        result = hygiene_reclaim_extended(
            is_listening=lambda _p: False,
            empty_trash=False,
        )
        assert 9309 not in result.reclaimed_ports
        after = _load_row("rid-r4")
        _assert_row_bytes_unchanged(before, after)
        _assert_no_journal_for(isolated_registry, "rid-r4", event_sink)
        assert profile.exists()
    finally:
        _stop_child(child)


def test_make_dormant_refuses_custody_protected_row(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R7 — make_dormant refuses protected rows (dormant_refused, row unchanged)."""
    monkeypatch.setattr(time, "time", lambda: _NOW)
    child = _spawn_sleep_child()
    try:
        profile = reg.cdp_lane.profile_for("reg-r7")
        row = _protected_host_row(
            rid="rid-r7",
            profile=profile,
            child=child,
            custody=_custody(),
            execution=_execution_entry(age_s=10),
            status="active",
        )
        row["purpose"] = "one-shot-ask"
        before = copy.deepcopy(row)
        _write_active({"rid-r7": row})

        assert make_dormant("rid-r7", is_listening=lambda _p: False) is None
        after = _load_row("rid-r7")
        _assert_row_bytes_unchanged(before, after)
        log = _log_text(isolated_registry)
        assert "dormant_refused" in log
        assert "custody_protected" in log
    finally:
        _stop_child(child)


def test_release_unbound_host_skips_custody_protected(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R8 — _release_unbound_host does not deregister protected rows."""
    monkeypatch.setattr(time, "time", lambda: _NOW)
    deregistered: list[str] = []

    class _Pkg:
        def deregister_lane(self, registration_id: str, **kwargs: object) -> None:
            deregistered.append(registration_id)

    monkeypatch.setattr(
        "claude_bundles.cdp_registry.dormant_drain.registry_package",
        lambda: _Pkg(),
    )
    child = _spawn_sleep_child()
    try:
        profile = reg.cdp_lane.profile_for("reg-r8-prot")
        prot = _protected_host_row(
            rid="rid-r8-prot",
            profile=profile,
            child=child,
            custody=_custody(),
            execution=_execution_entry(age_s=10),
            status="active",
        )
        prot.pop("chat_url", None)
        prot["purpose"] = "one-shot-ask"
        _write_active({"rid-r8-prot": prot})
        _release_unbound_host("rid-r8-prot", prot, listen=lambda _p: False)
        assert deregistered == []
        assert "rid-r8-prot" in store.load_active()

        ctrl = {
            "registration_id": "rid-r8-ctrl",
            "port": 9240,
            "status": "active",
            "purpose": "one-shot-ask",
            "holder": "seat-x",
        }
        _write_active({"rid-r8-ctrl": ctrl})
        _release_unbound_host("rid-r8-ctrl", ctrl, listen=lambda _p: False)
        assert deregistered == ["rid-r8-ctrl"]
    finally:
        _stop_child(child)


def test_unprotected_rows_keep_existing_hygiene(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """H — legacy rows still TTL-settle; pass with zero protected rows is unchanged."""
    monkeypatch.setattr(time, "time", lambda: _NOW)
    profile = reg.cdp_lane.profile_for("reg-h01")
    legacy = _legacy_host_row(
        profile=profile,
        execution=_execution_entry(
            execution_id="exec-h",
            age_s=EXECUTION_IN_FLIGHT_TTL_S + 1,
        ),
    )
    _write_active({"rid-h": legacy})

    hygiene_reclaim_extended(is_listening=lambda _p: False, empty_trash=False)

    row = _load_row("rid-h")
    assert row["execution_state"]["state"] == "expired"
    assert row["execution_state"]["reason"] == "ttl"
    assert len(_log_lines_naming(isolated_registry, "rid-h")) >= 1


def test_legacy_neutrality_empty_custody_fields(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Legacy-neutrality proof: rows without custody fields match expected reclaim sets."""
    monkeypatch.setattr(time, "time", lambda: _NOW)
    profile = reg.cdp_lane.profile_for("reg-neutral")
    row = {
        "registration_id": "rid-neutral",
        "port": 9227,
        "profile_suffix": "reg-neutral",
        "profile": str(profile),
        "status": "orphaned_alive",
        "orphaned_at": _NOW - 99999,
        "chrome_pid": 424242,
        "holder": "seat-z",
    }
    profile.mkdir(parents=True, exist_ok=True)
    _write_active({"rid-neutral": row})

    before_status = _load_row("rid-neutral")["status"]
    hygiene_reclaim_extended(is_listening=lambda _p: False, empty_trash=False)
    active = store.load_active()
    assert before_status == "orphaned_alive"
    assert "rid-neutral" not in active
