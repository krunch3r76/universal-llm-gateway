"""P-T standing hygiene / TTL custody fences (R6 packet selectors T0–T6, H)."""

from __future__ import annotations

import contextlib
import copy
import json
import os
import signal
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from claude_bundles import cdp_registry as reg
from claude_bundles import cdp_registry_store as store
from claude_bundles.cdp_registry.dormant_drain import drain_live_hosts_to_dormant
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

pytestmark = pytest.mark.offline

_NOW = 1_700_000_000.0
_PROFILE_MARKER = b"hygiene-profile-marker"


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


def _stop_child(child: subprocess.Popen[str]) -> None:
    if child.poll() is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        os.kill(child.pid, signal.SIGKILL)
    with contextlib.suppress(subprocess.TimeoutExpired):
        child.wait(timeout=2)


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

        legacy_after = _load_row("rid-legacy")
        assert legacy_after["execution_state"]["state"] == "expired"
        assert legacy_after["execution_state"]["reason"] == "ttl"
        legacy_lines = _log_lines_naming(isolated_registry, "rid-legacy")
        assert len([ln for ln in legacy_lines if "execution_state" in ln]) == 1
    finally:
        _stop_child(child)


def test_ttl_settle_decides_under_settle_lock(
    isolated_registry: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T2 — retain predicate sees aged row; verified exit allows settle."""
    monkeypatch.setattr(time, "time", lambda: _NOW)
    profile = reg.cdp_lane.profile_for("reg-lock01")
    child = _spawn_sleep_child()
    try:
        ticks = _child_ticks(child.pid)
        row = _protected_host_row(
            rid="rid-lock",
            profile=profile,
            child=child,
            custody=_custody(
                custody_state="exited",
                verified_exit={
                    "cleanup_op_id": "cleanup-1",
                    "chrome_pid": child.pid,
                    "root_starttime_ticks": ticks,
                },
            ),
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

    def _wrap(name: str, fn: Callable[..., Any]) -> Callable[..., Any]:
        def _inner(*args: Any, **kwargs: Any) -> Any:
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


def test_post_drain_reapers_preserve_exact_child(
    isolated_registry: Path,
    event_sink: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T6 — stale-active and orphaned branches retain protected rows."""
    monkeypatch.setattr(time, "time", lambda: _NOW)
    child = _spawn_sleep_child()
    try:
        profile = reg.cdp_lane.profile_for("reg-branch")
        row = _protected_host_row(
            rid="rid-branch",
            profile=profile,
            child=child,
            custody=_custody(),
            execution=_execution_entry(age_s=EXECUTION_IN_FLIGHT_TTL_S + 1),
        )
        row["started_at"] = _NOW - 99999
        row["holder_pid"] = 1
        row["chrome_pid"] = child.pid
        before = copy.deepcopy(row)
        _write_active({"rid-branch": row})

        hygiene_reclaim_extended(
            is_listening=lambda _p: False,
            empty_trash=False,
        )

        after = _load_row("rid-branch")
        _assert_row_bytes_unchanged(before, after)
        _assert_no_journal_for(isolated_registry, "rid-branch", event_sink)
    finally:
        _stop_child(child)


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
