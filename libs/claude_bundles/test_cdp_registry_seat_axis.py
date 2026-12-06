"""Seat-axis write-side: I5 bind, I6 keep, D3 kill refuse, events, ensure, census gate."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from claude_bundles import cdp_registry as reg
from claude_bundles.cdp_registry.models import seat_open
from claude_bundles.hop_cadence_seat_snap import (
    seat_row_from_registry_record,
    seated_rows_from_registry_records,
)
from claude_bundles.request_admission_census import census_match_ids

pytestmark = pytest.mark.offline

_LANE = "9498"
_CSE = "https://claude.ai/cowork/cse_seat_axis_test"


@pytest.fixture
def isolated_registry(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    root = tmp_path / "cdp-registry"
    root.mkdir()
    regs = root / "registrations"
    regs.mkdir()
    monkeypatch.setenv("CDP_REGISTRY_SEAT_AUTHORITY", "1")
    monkeypatch.setattr(reg._store, "REGISTRY_DIR", root)
    monkeypatch.setattr(reg._store, "REGISTRY_LOG", root / "registry.jsonl")
    monkeypatch.setattr(reg._store, "ACTIVE_JSON", root / "active.json")
    monkeypatch.setattr(reg._store, "PORTS_LOCK", root / "ports.lock")
    monkeypatch.setattr(reg._store, "REGISTRATIONS_DIR", regs)
    monkeypatch.setattr(reg, "REGISTRY_DIR", root)
    monkeypatch.setattr(reg, "REGISTRY_LOG", root / "registry.jsonl")
    monkeypatch.setattr(reg, "ACTIVE_JSON", root / "active.json")
    monkeypatch.setattr(reg, "PORTS_LOCK", root / "ports.lock")
    monkeypatch.setattr(reg, "REGISTRATIONS_DIR", regs)
    monkeypatch.setattr(reg, "_HELD_LOCKS", {})
    monkeypatch.setattr(reg, "PORT_RANGE", range(9223, 9228))
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    monkeypatch.setattr(
        reg.cdp_lane,
        "profile_for",
        lambda suffix: profiles / f"claude-ai-chrome-profile-{suffix}",
    )
    return root


def _noop_launch(port: int, profile: Path) -> int:
    profile.mkdir(parents=True, exist_ok=True)
    return 1


def _mint_driving(*, holder: str = "seat-test") -> Any:
    return reg.register_lane(
        holder=holder,
        purpose="operator-proxy",
        mission_kind="root",
        parent_thread=_LANE,
        launch_chrome=_noop_launch,
        is_listening=lambda _p: False,
        job=None,
    )


def test_i5_second_bind_closes_predecessor_seat(isolated_registry: Path) -> None:
    first = _mint_driving(holder="a")
    assert reg.bind_session_address(first.registration_id, chat_url=_CSE)
    second = _mint_driving(holder="b")
    assert reg.bind_session_address(second.registration_id, chat_url=_CSE + "2")
    active = reg._load_active()
    assert seat_open(active[second.registration_id], _LANE)
    assert not seat_open(active[first.registration_id], _LANE)
    assert active[first.registration_id]["seat_closed_at"] is not None


def test_i6_write_active_keeps_omitted_open_seat(isolated_registry: Path) -> None:
    minted = _mint_driving()
    assert reg.bind_session_address(minted.registration_id, chat_url=_CSE)
    active = reg._load_active()
    dropped = {rid: row for rid, row in active.items() if rid != minted.registration_id}
    reg._store.write_active(dropped)
    kept = reg._load_active()
    assert minted.registration_id in kept
    assert seat_open(kept[minted.registration_id], _LANE)


def test_d3_released_kill_refuses_open_seat(
    isolated_registry: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    killed: list[int] = []
    monkeypatch.setattr(reg, "_kill_listener", lambda port: killed.append(port))
    minted = _mint_driving()
    assert reg.bind_session_address(minted.registration_id, chat_url=_CSE)
    reg.deregister_lane(
        minted.registration_id,
        kill=True,
        is_listening=lambda _p: True,
    )
    assert killed == [minted.port]
    killed.clear()
    row = reg._load_active()[minted.registration_id]
    assert row["status"] == "released"
    assert seat_open(row, _LANE)
    reg.deregister_lane(
        minted.registration_id,
        kill=True,
        is_listening=lambda _p: True,
    )
    assert killed == []
    assert seat_open(reg._load_active()[minted.registration_id], _LANE)


def test_bind_emits_lane_bound_event(
    isolated_registry: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: list[str] = []

    def _capture(event: Any) -> None:
        captured.append(getattr(event, "signal", "") or "")

    monkeypatch.setattr(reg._events, "emit", _capture)
    minted = _mint_driving()
    assert reg.bind_session_address(minted.registration_id, chat_url=_CSE)
    assert "cdp.seat.lane_bound" in captured


def test_retire_predecessor_emits_lane_bound_and_released(
    isolated_registry: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hop-birth retire reuses _emit_seat_axis_events like bind_driving_seat."""
    from claude_bundles.cdp_registry.session_address import (
        retire_predecessor_identity,
    )

    captured: list[Any] = []

    def _capture(event: Any) -> None:
        captured.append(event)

    monkeypatch.setattr(reg._events, "emit", _capture)
    pred = _mint_driving(holder="pred")
    assert reg.bind_session_address(pred.registration_id, chat_url=_CSE)
    succ = reg.register_lane(
        holder="succ",
        purpose="operator-proxy",
        mission_kind="hop",
        parent_thread=_LANE,
        launch_chrome=_noop_launch,
        is_listening=lambda _p: False,
        job=None,
    )
    captured.clear()
    released = retire_predecessor_identity(succ.registration_id)
    assert pred.registration_id in released
    signals = [getattr(e, "signal", "") or "" for e in captured]
    assert "cdp.seat.lane_bound" in signals
    assert "cdp.seat.lane_released" in signals
    bound_events = [
        e for e in captured if getattr(e, "signal", "") == "cdp.seat.lane_bound"
    ]
    assert len(bound_events) == 1
    bound_payload = bound_events[0].payload or {}
    assert bound_payload.get("registration_id") == succ.registration_id
    assert bound_payload.get("seat_lane") == _LANE


def test_retire_predecessor_empty_lane_emits_nothing(
    isolated_registry: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from claude_bundles.cdp_registry.session_address import (
        retire_predecessor_identity,
    )

    captured: list[str] = []

    def _capture(event: Any) -> None:
        captured.append(getattr(event, "signal", "") or "")

    monkeypatch.setattr(reg._events, "emit", _capture)
    _mint_driving()
    captured.clear()
    assert retire_predecessor_identity("missing-registration-id") == []
    assert captured == []


def test_ensure_relaunches_dormant_open_seat_not_second_host(
    isolated_registry: Path,
) -> None:
    minted = _mint_driving()
    assert reg.bind_session_address(minted.registration_id, chat_url=_CSE)
    parked = reg.make_dormant(minted.registration_id, is_listening=lambda _p: False)
    assert parked is not None
    assert seat_open(reg._load_active()[minted.registration_id], _LANE)
    before = set(reg._load_active())
    out = reg.ensure_driving_operator_seat(
        holder="relaunch",
        parent_thread=_LANE,
        launch_chrome=_noop_launch,
        is_listening=lambda _p: False,
    )
    after = set(reg._load_active())
    assert after == before
    assert out.registration_id == minted.registration_id
    assert reg._load_active()[out.registration_id]["status"] == "active"


def test_write_read_gate_open_seat_census_still_zero(isolated_registry: Path) -> None:
    minted = _mint_driving()
    assert reg.bind_session_address(minted.registration_id, chat_url=_CSE)
    with reg._store.ports_lock():
        active = reg._load_active()
        row = dict(active[minted.registration_id])
        row["status"] = "dormant"
        active[minted.registration_id] = row
        reg._store.write_active(active)
    disk = reg._load_active()[minted.registration_id]
    assert seat_open(disk, _LANE)
    seated = seated_rows_from_registry_records(reg._load_active())
    assert seated == []
    snap = {"rows": [], "seated_rows": seated}
    assert census_match_ids(_LANE, snap) == []


def test_convergence_emits_lane_released_per_predecessor(
    isolated_registry: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC5: multi-close convergence emits one lane_released per closed row."""
    captured: list[str] = []

    def _capture(event: Any) -> None:
        captured.append(getattr(event, "signal", "") or "")

    monkeypatch.setattr(reg._events, "emit", _capture)
    first = _mint_driving(holder="a")
    second = _mint_driving(holder="b")
    third = _mint_driving(holder="c")
    active = reg._load_active()
    for rid in (first.registration_id, second.registration_id, third.registration_id):
        row = dict(active[rid])
        row["seat_lane"] = _LANE
        row["seat_bound_at"] = float(active[rid].get("seat_bound_at") or 0) + 1.0
        row["seat_closed_at"] = None
        active[rid] = row
    active[third.registration_id]["seat_bound_at"] = 900.0
    reg._store.write_active(active)
    captured.clear()
    reg.bind_driving_seat(third.registration_id)
    released = [s for s in captured if s == "cdp.seat.lane_released"]
    assert len(released) == 2
    assert "cdp.seat.lane_bound" in captured
    assert "cdp.seat.lane_reconciled" in captured


def test_relaunch_dormant_refreshes_seat_bound_at_above_predecessors(
    isolated_registry: Path,
) -> None:
    """AC2: dormant wake + bind yields seat_bound_at above closed predecessors."""
    from claude_bundles.cdp_registry.session_address import apply_driving_seat_bind

    first = _mint_driving(holder="a")
    second = _mint_driving(holder="b")
    active = reg._load_active()
    for rid, bound_at in (
        (first.registration_id, 100.0),
        (second.registration_id, 500.0),
    ):
        row = dict(active[rid])
        row.update(
            {
                "seat_lane": _LANE,
                "seat_bound_at": bound_at,
                "seat_closed_at": None,
            }
        )
        active[rid] = row
    active[first.registration_id]["status"] = "dormant"
    reg._store.write_active(active)
    bound, released = apply_driving_seat_bind(
        reg._load_active(), first.registration_id, now=600.0
    )
    assert bound is not None
    assert len(released) == 1
    assert bound["seat_bound_at"] > 500.0
    assert bound["seat_bound_at"] > released[0]["seat_bound_at"]


def test_ra_seat_row_projector_omits_port_and_cdp_url(isolated_registry: Path) -> None:
    minted = _mint_driving()
    assert reg.bind_session_address(minted.registration_id, chat_url=_CSE)
    active_row = reg._load_active()[minted.registration_id]
    assert "port" in active_row
    projected = seat_row_from_registry_record(active_row)
    assert projected is not None
    assert "port" not in projected
    assert "cdp_url" not in projected


def test_registry_dir_pins_operator_home_under_dispatch_overlay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC1: overlay HOME resolves registry to operator passwd home."""
    import pwd

    from claude_bundles import cdp_registry_store as store

    operator = tmp_path / "operator-home"
    operator.mkdir()
    dispatch = tmp_path / "cursor-dispatch-homes" / "auto-dispatch-home"
    dispatch.mkdir(parents=True)
    monkeypatch.setattr(
        pwd,
        "getpwuid",
        lambda _uid: type("Pw", (), {"pw_dir": str(operator)})(),
    )
    monkeypatch.setenv("HOME", str(dispatch))
    monkeypatch.delenv("CDP_REGISTRY_HOME", raising=False)
    monkeypatch.delenv("CHARTER_RUNNER_OPERATOR_HOME", raising=False)
    resolved = store._resolve_registry_dir()
    assert resolved == operator / ".gateway" / "cdp-registry"


def test_bind_session_address_journals_seat_superseded(
    isolated_registry: Path,
) -> None:
    """AC2: bind_session_address appends seat_lane_bound with superseded[]."""
    first = _mint_driving(holder="a")
    assert reg.bind_session_address(first.registration_id, chat_url=_CSE)
    second = _mint_driving(holder="b")
    assert reg.bind_session_address(second.registration_id, chat_url=_CSE + "2")
    lines = reg._store.read_registry_log()
    seat_lines = [ln for ln in lines if ln.get("event") == "seat_lane_bound"]
    assert len(seat_lines) >= 2
    last = seat_lines[-1]
    assert last.get("registration_id") == second.registration_id
    assert first.registration_id in (last.get("superseded") or [])


def test_non_authority_seat_write_refused(
    isolated_registry: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC3: non-authority seat bind raises ProtocolError."""
    from universal_protocol.errors import ProtocolError

    minted = _mint_driving()
    monkeypatch.setenv("CDP_REGISTRY_SEAT_AUTHORITY", "0")
    with pytest.raises(ProtocolError, match="authority_refused"):
        reg.bind_session_address(minted.registration_id, chat_url=_CSE)


def test_seat_fold_invariant_at_most_one_open_per_lane(
    isolated_registry: Path,
) -> None:
    """AC5: journal replay never yields >1 open seat per lane."""
    first = _mint_driving(holder="a")
    assert reg.bind_session_address(first.registration_id, chat_url=_CSE)
    second = _mint_driving(holder="b")
    assert reg.bind_session_address(second.registration_id, chat_url=_CSE + "2")
    reg._store.verify_seat_fold_invariant()


def test_stamp_only_hop_does_not_retire_predecessor(
    isolated_registry: Path,
) -> None:
    """Bus SEAT_REGISTRATION without successor seat_lane_bound leaves predecessor open."""
    from cdp_ask.lane_admission import seat_holder_refusal
    from hop_handoff.body import build_seat_registration_stamp

    from claude_bundles import cdp_registry_store as store_mod
    from claude_bundles.hop_cadence_seat_snap import seat_rows_from_registry_records

    pred = _mint_driving(holder="pred")
    assert reg.bind_session_address(pred.registration_id, chat_url=_CSE)
    succ = reg.register_lane(
        holder="succ",
        purpose="operator-proxy",
        mission_kind="hop",
        parent_thread=_LANE,
        launch_chrome=_noop_launch,
        is_listening=lambda _p: False,
        job=None,
    )
    stamp = build_seat_registration_stamp(
        successor_birth_id="birth-succ",
        registration_id=succ.registration_id,
        execution_id="exec-succ",
        parent_thread=_LANE,
    )
    assert "SEAT_REGISTRATION" in stamp
    active = reg._load_active()
    open_by_lane = store_mod.open_seats_per_lane(active)
    assert open_by_lane[_LANE] == [pred.registration_id]
    seat_rows = seat_rows_from_registry_records(list(active.values()))
    snap = {"seat_rows": seat_rows, "observed_at": "2026-10-02T00:00:00+00:00"}
    assert (
        seat_holder_refusal(
            snap,
            lane=_LANE,
            purpose="operator-proxy",
            mission_kind="hop",
            hop_succession=True,
        )
        is None
    )


def test_cross_home_registry_dir_byte_identical(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC6: dispatch overlay and operator HOME resolve the same registry path."""
    import pwd

    from claude_bundles import cdp_registry_store as store

    operator = tmp_path / "operator-home"
    dispatch = tmp_path / "cursor-dispatch-homes" / "auto-x-home"
    dispatch.mkdir(parents=True)
    monkeypatch.setattr(
        pwd,
        "getpwuid",
        lambda _uid: type("Pw", (), {"pw_dir": str(operator)})(),
    )
    monkeypatch.delenv("CDP_REGISTRY_HOME", raising=False)
    monkeypatch.setenv("HOME", str(dispatch))
    from_dispatch = store._resolve_registry_dir()
    monkeypatch.setenv("HOME", str(operator))
    from_operator = store._resolve_registry_dir()
    assert from_dispatch == from_operator


def test_prune_superseded_lane_hosts_keep_set_and_lock_reentrancy(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep the open seat and one unacked predecessor; fold outside the lock."""
    import fcntl
    import os

    from claude_bundles.cdp_registry.attachment_journal import (
        fold_attachment_journal as real_fold,
    )
    from claude_bundles.cdp_registry.lifecycle import prune_superseded_lane_hosts

    fold_inside_lock = {"hit": False}
    fold_calls = {"n": 0}

    def _fold(*args: Any, **kwargs: Any) -> Any:
        fold_calls["n"] += 1
        fd = reg._store.open_lock(reg._store.PORTS_LOCK)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fold_inside_lock["hit"] = True
            raise AssertionError("fold_attachment_journal ran inside ports_lock")
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
        return real_fold(*args, **kwargs)

    monkeypatch.setattr(
        "claude_bundles.cdp_registry.attachment_journal.fold_attachment_journal",
        _fold,
    )
    monkeypatch.setattr(reg.cdp_lane, "is_listening", lambda _port: False)
    monkeypatch.setattr(
        "services.git_integration_worker.cse_session_holders.release_holder_remote",
        lambda **_k: None,
    )
    monkeypatch.setattr(
        "claude_bundles.cse_provenance.append_episode",
        lambda **_k: None,
    )

    def _row(
        rid: str,
        *,
        bound: float,
        started: float,
        closed: float | None,
        seat_lane: str | None,
        port: int,
    ) -> dict[str, Any]:
        return {
            "registration_id": rid,
            "port": port,
            "profile_suffix": rid,
            "holder": "h",
            "status": "active",
            "purpose": "operator-proxy",
            "parent_thread": "12286",
            "seat_lane": seat_lane,
            "seat_bound_at": bound,
            "seat_closed_at": closed,
            "started_at": started,
            "chat_url": f"https://claude.ai/cowork/cse_{rid}",
            "superseded_by": None if closed is None else "open-seat-0001",
        }

    reg._store.write_active(
        {
            "open-seat-0001": _row(
                "open-seat-0001",
                bound=10.0,
                started=10.0,
                closed=None,
                seat_lane="12286",
                port=9400,
            ),
            "pred-newer-02": _row(
                "pred-newer-02",
                bound=5.0,
                started=6.0,
                closed=8.0,
                seat_lane="12286",
                port=9401,
            ),
            "pred-older-01": _row(
                "pred-older-01",
                bound=5.0,
                started=4.0,
                closed=7.0,
                seat_lane="12286",
                port=9402,
            ),
            "legacy-unstamped-1": _row(
                "legacy-unstamped-1",
                bound=1.0,
                started=1.0,
                closed=None,
                seat_lane=None,
                port=9403,
            ),
            "legacy-unstamped-2": _row(
                "legacy-unstamped-2",
                bound=2.0,
                started=2.0,
                closed=None,
                seat_lane=None,
                port=9404,
            ),
        }
    )
    prune_superseded_lane_hosts("12286")
    assert fold_inside_lock["hit"] is False
    assert fold_calls["n"] >= 1
    assert set(reg._load_active()) == {"open-seat-0001", "pred-newer-02"}
