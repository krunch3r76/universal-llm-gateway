"""Allocate, reattach, release Chrome-host rows, and terminate owned listeners while preserving durable registry transitions safely."""

from __future__ import annotations

import contextlib
import dataclasses
import os
import time
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Literal

from universal_protocol.errors import ProtocolError

from claude_bundles import cdp_lane
from claude_bundles import cdp_registry_events as _events
from claude_bundles import cdp_registry_store as _store
from claude_bundles.what_is_running_view import OPERATOR_PURPOSES

from . import custody_write as _custody_write
from .attachment_journal import has_standdown_token
from .custody import RegistrationPaused, custody_decision
from .custody_write import CustodyJob
from .driver_locks import (
    _claim_driver_lock,
    _release_driver_lock,
    is_driver_lock_held,
    process_holds_driver_lock,
)
from .hygiene import _pid_alive, reclaim_best_effort, reclaim_profile_for_detached_row
from .models import (
    MISSION_KINDS,
    STATUS_DORMANT,
    STATUS_TAB,
    AccountNotSignedInError,
    JoinedReentryExhausted,
    Registration,
    RegistryError,
    SeatContended,
    StorageUnavailable,
    UnheldAllocatingJoinExceeded,
    _LaunchFn,
    _ListenFn,
    _row_to_registration,
    account_is_signed_in,
    account_profile_suffix,
    assert_profile_suffix_available,
    normalize_account_id,
    resolve_reserve_account_id,
    seat_open,
)

# Re-export _used_ports logic via ports module internals
from .ports import _used_ports, _used_suffixes, select_free_registry_port
from .storage_guard import storage_refused

# Unheld allocating join wait: holder alive without driver lock cannot outlast launch.
_JOIN_UNHELD_ALIVE_GRACE_S = 2 * cdp_lane._LAUNCH_WAIT_S


def _reclaim_row_reg_profile(row: dict[str, Any]) -> None:
    """Move a minted ``reg-`` profile dir to trash when rollbacking or reclaiming a row.

    Runs outside ``ports_lock`` after the row is removed from ``active.json``.
    A concurrent mint could mkdir the same path only if ``_mint_ids`` drew the
    same eight hex chars by chance (~1 in 4.3e9 per attempt); ``_used_suffixes``
    drops the popped row so there is no deterministic suffix reuse—documented
    non-fix, not a practical collision class.
    """
    suffix = str(row.get("profile_suffix") or "")
    profile_path = Path(str(row.get("profile") or ""))
    if suffix.startswith("reg-") and profile_path.exists():
        from claude_bundles.cdp_registry import hygiene

        hygiene._reclaim_profile_to_trash(profile_path, suffix)


def _peer_lane_ports() -> set[int]:
    with contextlib.suppress(Exception):
        return set(cdp_lane.held_ports())
    return set()


def _normalize_mission_kind(mission_kind: str | None) -> str | None:
    if mission_kind is None:
        return None
    kind = str(mission_kind).strip().lower()
    if not kind:
        return None
    if kind not in MISSION_KINDS:
        raise RegistryError(
            f"mission_kind must be one of {sorted(MISSION_KINDS)}; got {mission_kind!r}"
        )
    return kind


def _normalize_parent_thread(parent_thread: str | None) -> str | None:
    if parent_thread is None:
        return None
    thread = str(parent_thread).strip()
    return thread or None


def _mint_ids(taken_suffixes: set[str]) -> tuple[str, str]:
    registration_id = uuid.uuid4().hex
    profile_suffix = f"reg-{registration_id[:8]}"
    if profile_suffix in taken_suffixes:
        registration_id = uuid.uuid4().hex
        profile_suffix = f"reg-{registration_id[:8]}"
        if profile_suffix in taken_suffixes:
            raise RegistryError("profile suffix collision; retry")
    return registration_id, profile_suffix


def _rollback_allocating(registration_id: str) -> None:
    """Drop a reserved row after a failed launch, settling custody first (D2).

    A failure after activation's ``write_active`` (for example its journal
    append) leaves a published custody row with a live child. Such a row is
    popped only once the verified-exit writer reports ``exited``. Otherwise
    it stays exactly as stored, with its child tracked: no pop, no write and
    no profile reclaim. The driver lock is released either way and the
    caller re-raises its original exception.
    """
    row_snapshot: dict | None = None
    with _store.ports_lock():
        active = _store.load_active()
        row = active.get(registration_id)
        retained = (
            isinstance(row, dict)
            and custody_decision(row).retain
            and _custody_write.settle_exact_exit(
                active, registration_id, stop=True, site="rollback"
            )
            != "exited"
        )
        if row is not None and not retained:
            active.pop(registration_id, None)
            row_snapshot = dict(row)
            _store.write_active(active)
            _store.append_log(
                "alloc_failed", {"registration_id": registration_id, **row}
            )
            port = row.get("port")
            _events.emit(
                _events.cdp_port_alloc_failed(
                    registration_id=registration_id,
                    port=port if isinstance(port, int) else None,
                    parent_thread=row.get("parent_thread"),
                    holder=row.get("holder"),
                )
            )
    _release_driver_lock(registration_id)
    if row_snapshot is not None:
        _reclaim_row_reg_profile(row_snapshot)


def _operator_join_candidate(row: dict[str, Any]) -> bool:
    rid = str(row.get("registration_id") or "").strip()
    if not rid:
        return False
    return process_holds_driver_lock(rid) or is_driver_lock_held(rid)


def _join_target(
    active: dict[str, Any],
    parent: str,
    *,
    account_id: str | None = None,
) -> dict[str, Any] | None:
    """Smallest-started allocating row for *parent* that a driver still holds."""
    from .driving_seat import driving_lane_census

    want_account = normalize_account_id(account_id)
    eligible = [
        row
        for row in driving_lane_census(active, parent)["allocating"]
        if _operator_join_candidate(row)
        and normalize_account_id(row.get("account_id")) == want_account
    ]
    if not eligible:
        return None
    return min(
        eligible,
        key=lambda row: (
            float(row.get("started_at") or 0.0),
            str(row.get("registration_id") or ""),
        ),
    )


def _chrome_child_live(row: dict[str, Any], listen: _ListenFn) -> bool:
    """True when the row's Chrome is listening or a verified child pid is alive."""
    port = row.get("port")
    if isinstance(port, int) and listen(port):
        return True
    pid = row.get("chrome_pid")
    stored = row.get("root_starttime_ticks")
    if not isinstance(pid, int) or stored is None:
        return False
    ident = cdp_lane.launch_identity(pid)
    if ident.get("root_starttime_ticks") != stored:
        return False
    return _pid_alive(pid)


def _holder_process_identity_dead(registration_id: str, row: dict[str, Any]) -> bool:
    """True when no driver lock is held and the recorded holder process is gone."""
    if process_holds_driver_lock(registration_id) or is_driver_lock_held(
        registration_id
    ):
        return False
    holder_pid = row.get("holder_pid")
    if not isinstance(holder_pid, int):
        return True
    if not _pid_alive(holder_pid):
        return True
    recorded = row.get("holder_starttime_ticks")
    if recorded is None:
        return False
    live_ticks = cdp_lane._read_starttime_ticks(holder_pid)
    return live_ticks is None or int(live_ticks) != int(recorded)


def _reclaim_stranded_allocating_rows(listen: _ListenFn) -> None:
    """Drop allocating rows whose holder died without a live verified child."""
    to_release: list[tuple[str, dict[str, Any]]] = []
    with _store.ports_lock():
        active = _store.load_active()
        changed = False
        for rid, row in list(active.items()):
            if not isinstance(row, dict) or row.get("status") != "allocating":
                continue
            if not _holder_process_identity_dead(str(rid), row):
                continue
            if _chrome_child_live(row, listen):
                continue
            active.pop(rid, None)
            changed = True
            _store.append_log(
                "stranded_allocating_reclaimed",
                {"registration_id": rid, **row},
            )
            to_release.append((str(rid), dict(row)))
        if changed:
            _store.write_active(active)
    for rid, row_snapshot in to_release:
        _release_driver_lock(rid)
        _reclaim_row_reg_profile(row_snapshot)


def _supersede_stale_account_row(
    active: dict[str, Any], profile_suffix: str, listen: _ListenFn
) -> None:
    """Drop a non-live row holding *profile_suffix* when Chrome is not live.

    A row the custody decision retains is never dropped here (D4): this check
    reads no start ticks, so it cannot verify that the row's child exited.
    """
    stale_statuses = {"released", "orphaned_retry", STATUS_DORMANT}
    to_drop: list[str] = []
    for rid, row in active.items():
        if not isinstance(row, dict):
            continue
        if str(row.get("profile_suffix") or "") != profile_suffix:
            continue
        if row.get("status") not in stale_statuses:
            continue
        if custody_decision(row).retain:
            continue
        profile = Path(str(row.get("profile") or cdp_lane.profile_for(profile_suffix)))
        if cdp_lane.chrome_port_for_profile(profile) is not None:
            continue
        port = row.get("port")
        if isinstance(port, int) and listen(port):
            continue
        to_drop.append(str(rid))
    for rid in to_drop:
        active.pop(rid, None)


def reserve_allocating_row(
    *,
    holder: str,
    purpose: str | None,
    mission_kind: str | None,
    parent_thread: str | None,
    listen: _ListenFn,
    registration_id: str | None = None,
    profile_suffix: str | None = None,
    carry: dict[str, Any] | None = None,
    expect_status: str | None = None,
    launch: bool = True,
    join: bool = True,
    account_id: str | None = None,
    job: CustodyJob | None,
) -> tuple[dict[str, Any], bool]:
    """Reserve a port under ``ports.lock``, or join an in-flight allocating row.

    Returns ``(row, True)`` when this caller minted. Returns ``(row, False)``
    when this caller joined a row whose driver lock is already held — no port
    select, no write, no log line. A stranded allocating row (neither lock
    held) is not a join target.

    Passing *registration_id* / *profile_suffix* reuses an existing identity —
    the dormant relaunch path keeps its profile and CSE binding through
    ``carry``. *expect_status* compare-and-set runs before any claim or write.

    *job* is required and has no default. A non-None job is stored on the
    reserved row as ``custody_job``; activation turns it into the row's owner
    record. ``None`` reserves an uncustodied row. A joining caller gets the
    row its minter reserved and stores nothing.

    Reusing an ID whose stored row the custody decision retains raises
    ``SeatContended`` (``depth="reserve_custody"``) before any claim or write:
    the rebuild below would otherwise drop that row's custody.
    """
    if storage_refused("reserve_allocating_row"):
        raise StorageUnavailable(
            "profile volume sentinel absent: reserve_allocating_row refused"
        )

    from claude_bundles.what_is_running_view import (
        HOUSELESS_PURPOSES,
        OPERATOR_PURPOSES,
    )

    parent = str(parent_thread or "").strip()
    purpose_norm = str(purpose or "").strip().lower()
    if purpose_norm in HOUSELESS_PURPOSES and parent:
        raise RegistryError("houseless purpose cannot bind parent_thread")
    kind_norm = str(mission_kind or "").strip().lower()
    join_eligible = (
        join
        and registration_id is None
        and parent
        and purpose_norm in OPERATOR_PURPOSES
        and kind_norm != "hop"
    )

    def _count_allocating(active_map: dict[str, Any]) -> int:
        return sum(
            1
            for row in active_map.values()
            if isinstance(row, dict) and row.get("status") == "allocating"
        )

    def _expect_status_ok(active_map: dict[str, Any]) -> None:
        if expect_status is None:
            return
        current = active_map.get(registration_id) if registration_id else None
        if isinstance(current, dict) and current.get("seat_closed_at") is not None:
            raise RegistryError(
                f"registration {registration_id!r} has seat_closed_at set; "
                "refusing relaunch of a superseded seat"
            )
        current_status = current.get("status") if isinstance(current, dict) else None
        if current_status != expect_status:
            raise SeatContended(
                f"registration {registration_id!r} is {current_status!r}, "
                f"not {expect_status!r}",
                retryable=True,
                data={
                    "depth": "reserve_compare_and_set",
                    "observed_status": current_status,
                    "registration_id": registration_id,
                },
            )

    with _store.ports_lock():
        active = _store.load_active()
        prior_row = (
            active.get(registration_id)
            if registration_id and registration_id in active
            else None
        )
        prior_for_resolve = prior_row if isinstance(prior_row, dict) else None
        if join_eligible:
            join_account = resolve_reserve_account_id(
                account_id=account_id,
                carry=carry,
                prior_row=None,
                profile_suffix=profile_suffix,
            )
            target = _join_target(active, parent, account_id=join_account)
            if target is not None:
                return target, False
        _expect_status_ok(active)
        if prior_for_resolve is not None and custody_decision(prior_for_resolve).retain:
            raise SeatContended(
                f"registration {registration_id!r} is held by custody; "
                "refusing reuse before its verified exit",
                retryable=True,
                data={
                    "depth": "reserve_custody",
                    "registration_id": registration_id,
                },
            )
        exclude = _used_ports(active) | _peer_lane_ports()
        port = select_free_registry_port(listen, exclude=exclude)
        norm_account = resolve_reserve_account_id(
            account_id=account_id,
            carry=carry,
            prior_row=prior_for_resolve,
            profile_suffix=profile_suffix,
        )
        resolved_display = cdp_lane.cdp_display_for_account(norm_account)
        if norm_account != "default" and not account_is_signed_in(norm_account):
            raise AccountNotSignedInError(
                f"account {norm_account!r} is not signed in; refusing registry mint"
            )
        if profile_suffix is None and norm_account != "default":
            profile_suffix = account_profile_suffix(norm_account)
            if registration_id is None:
                registration_id = uuid.uuid4().hex
            if profile_suffix:
                _supersede_stale_account_row(active, profile_suffix, listen)
        if registration_id is None or profile_suffix is None:
            registration_id, profile_suffix = _mint_ids(_used_suffixes(active))
        assert_profile_suffix_available(
            active,
            str(profile_suffix),
            registration_id=registration_id,
        )
        prior = active.get(registration_id) if registration_id else None
        row: dict[str, Any] = {
            **(carry or {}),
            "registration_id": registration_id,
            "port": port,
            "profile_suffix": profile_suffix,
            "profile": str(cdp_lane.profile_for(profile_suffix)),
            "holder": holder,
            "purpose": purpose,
            "display": resolved_display,
            "mission_kind": mission_kind,
            "parent_thread": parent_thread,
            "status": "allocating",
            "chrome_pid": None,
            "holder_pid": os.getpid(),
            "holder_starttime_ticks": cdp_lane._read_starttime_ticks(os.getpid()),
            "started_at": time.time(),
            "account_id": norm_account,
        }
        if job is not None:
            row["custody_job"] = job.to_row()
        # Carry must not mint a seat. Keys already on the stored row stay,
        # so a close that landed before this write is not dropped.
        for seat_key in (
            "seat_lane",
            "seat_bound_at",
            "seat_closed_at",
            "seat_close_reason",
            "superseded_by",
        ):
            row.pop(seat_key, None)
            if isinstance(prior, dict) and seat_key in prior:
                row[seat_key] = prior[seat_key]
        _claim_driver_lock(registration_id)
        active[registration_id] = row
        _store.write_active(active)
        _store.append_log("allocating", row)
        _events.emit(
            _events.cdp_port_allocating(
                registration_id=registration_id,
                port=port,
                parent_thread=parent_thread if isinstance(parent_thread, str) else None,
                holder=holder,
            )
        )
    return row, True


def activate_allocating_row(
    registration_id: str, chrome_pid: int | None, *, log_event: str = "register"
) -> dict[str, Any]:
    """Flip a reserved row to ``active`` once Chrome answers on its port.

    The same ``write_active`` that publishes ``active``, the pid and its start
    ticks also writes the owner record (W1) when the row carries a
    ``custody_job`` and names an exact child. ``custody_job`` is consumed
    here, so a published row never carries it. The record rides the existing
    ``register`` / ``relaunch`` journal line; no transition kind is added.
    """
    with _store.ports_lock():
        active = _store.load_active()
        current = active.get(registration_id)
        if current is None or current.get("status") != "allocating":
            raise RegistryError(f"registration {registration_id!r} lost during launch")
        current = dict(current)
        current["status"] = "active"
        current["chrome_pid"] = chrome_pid
        ident = __import__(
            "claude_bundles.cdp_lane", fromlist=["launch_identity"]
        ).launch_identity(chrome_pid)
        current["root_starttime_ticks"] = ident.get("root_starttime_ticks")
        current["scope_unit"] = ident.get("scope_unit")
        custody = _custody_write.owned_custody_for_activation(current)
        current.pop("custody_job", None)
        if custody is not None:
            current["custody"] = custody
        active[registration_id] = current
        _store.write_active(active)
        _store.append_log(log_event, current)
    return current


def _finish_reserved_launch(
    row: dict[str, Any],
    *,
    launch: bool,
    launch_fn: _LaunchFn,
    admission: Literal["warn_only", "enforceable"] = "warn_only",
    shed_is_listening: _ListenFn | None = None,
    is_busy: Callable[[str], bool] | None = None,
    listen: _ListenFn | None = None,
) -> Registration:
    """Launch outside the ports lock, then flip the reserved row to active."""
    registration_id = str(row["registration_id"])
    chrome_pid: int | None = None
    display = str(row.get("display") or "").strip() or None
    pf: dict[str, Any] = {"allowed": True}
    try:
        from browser_governance.census import check_ephemeral_admission_preflight

        pf = check_ephemeral_admission_preflight(caller="cdp_registry.ephemeral")
    except Exception as exc:  # noqa: BLE001 — a preflight that cannot run never blocks a mint
        with contextlib.suppress(Exception):
            _store.append_log(
                "admission_preflight_error",
                {"registration_id": registration_id, "error": type(exc).__name__},
            )
    if admission == "enforceable" and not pf.get("allowed", True):
        from .dormant_drain import pressure_shed_once
        from .models import AdmissionRejected

        pressure_shed_once(
            is_listening=shed_is_listening or listen or cdp_lane.is_listening,
            is_busy=is_busy,
        )
        raise AdmissionRejected("browser admission preflight rejected", data=dict(pf))

    try:
        if launch:
            acct = str(row.get("account_id") or "default")
            with cdp_lane.launch_display(display), cdp_lane.launch_account(acct):
                chrome_pid = launch_fn(int(row["port"]), Path(str(row["profile"])))
        row = activate_allocating_row(registration_id, chrome_pid)
    except Exception:
        _rollback_allocating(registration_id)
        raise
    reg = _row_to_registration(row)
    _events.emit(_events.cdp_port_registered(reg))
    # Only the minting caller's return value carries the binding (S-2).
    return dataclasses.replace(
        reg, owner_binding_id=_custody_write.owner_binding_of(row)
    )


def _mint_after_join(
    *,
    holder: str,
    purpose: str | None,
    mission_kind: str | None,
    parent_thread: str | None,
    listen: _ListenFn,
    launch_fn: _LaunchFn,
    join: bool,
    account_id: str | None = None,
    job: CustodyJob | None,
) -> Registration:
    """One reserve re-entry. ``join=False`` is the stranded-row mint only."""
    row, minted = reserve_allocating_row(
        holder=holder,
        purpose=purpose,
        mission_kind=mission_kind,
        parent_thread=parent_thread,
        listen=listen,
        launch=True,
        join=join,
        account_id=account_id,
        job=job,
    )
    if not minted:
        return _wait_for_joined_row(
            row,
            holder=holder,
            purpose=purpose,
            mission_kind=mission_kind,
            parent_thread=parent_thread,
            listen=listen,
            launch_fn=launch_fn,
            joined=None,
            account_id=account_id,
            job=job,
        )
    return _finish_reserved_launch(row, launch=True, launch_fn=launch_fn)


# Test seam only: called with the joined registration_id between the two wait reads.
_between_wait_observations: Callable[[str], None] | None = None


def _wait_for_joined_row(
    row: dict[str, Any],
    *,
    holder: str,
    purpose: str | None,
    mission_kind: str | None,
    parent_thread: str | None,
    listen: _ListenFn,
    launch_fn: _LaunchFn,
    joined: list | None,
    reentry: bool = False,
    account_id: str | None = None,
    job: CustodyJob | None,
) -> Registration:
    """Poll until the joined row leaves ``allocating``.

    Lock-held join wait has no deadline. An allocating row whose holder is
    alive but holds no driver lock is bounded by ``_JOIN_UNHELD_ALIVE_GRACE_S``.

    The same iteration reads the driver lock before the status. Both reads
    stay outside ``ports_lock``. A nested re-entry raises
    ``JoinedReentryExhausted`` instead of reserving or waiting again.
    The wait does not take a blocking flock and does not raise ``LaneError``.
    ``_LAUNCH_WAIT_S`` stays inside ``_launch_chrome`` only.
    """
    registration_id = str(row["registration_id"])
    unheld_alive_since: float | None = None
    while True:
        held = process_holds_driver_lock(registration_id) or is_driver_lock_held(
            registration_id
        )
        observer = _between_wait_observations
        if observer is not None:
            observer(registration_id)
        current = _store.load_active().get(registration_id)
        status = current.get("status") if isinstance(current, dict) else None
        if status != "allocating" or held:
            unheld_alive_since = None
        if status == "allocating" and held:
            time.sleep(cdp_lane._POLL_MS / 1000)
            continue
        if status == "active" and isinstance(current, dict):
            from .driving_seat import _assert_driving_seat_account

            _assert_driving_seat_account(current, account_id)
            if joined is not None:
                joined.append(registration_id)
            return _row_to_registration(current)
        if reentry:
            raise JoinedReentryExhausted(
                f"registration {registration_id!r} joined re-entry exhausted "
                f"(status={status!r})"
            )
        if status == "allocating":
            _reclaim_stranded_allocating_rows(listen)
            current = _store.load_active().get(registration_id)
            if not isinstance(current, dict):
                return _mint_after_join(
                    holder=holder,
                    purpose=purpose,
                    mission_kind=mission_kind,
                    parent_thread=parent_thread,
                    listen=listen,
                    launch_fn=launch_fn,
                    join=False,
                    account_id=account_id,
                    job=job,
                )
            if current.get("status") != "allocating":
                continue
            if _holder_process_identity_dead(registration_id, current):
                if not _chrome_child_live(current, listen):
                    _reclaim_stranded_allocating_rows(listen)
                return _mint_after_join(
                    holder=holder,
                    purpose=purpose,
                    mission_kind=mission_kind,
                    parent_thread=parent_thread,
                    listen=listen,
                    launch_fn=launch_fn,
                    join=False,
                    account_id=account_id,
                    job=job,
                )
            now = time.monotonic()
            if unheld_alive_since is None:
                unheld_alive_since = now
            elif now - unheld_alive_since >= _JOIN_UNHELD_ALIVE_GRACE_S:
                raise UnheldAllocatingJoinExceeded(
                    f"registration {registration_id!r} unheld allocating join "
                    f"exceeded {_JOIN_UNHELD_ALIVE_GRACE_S}s"
                )
            time.sleep(cdp_lane._POLL_MS / 1000)
            continue
        re_row, minted = reserve_allocating_row(
            holder=holder,
            purpose=purpose,
            mission_kind=mission_kind,
            parent_thread=parent_thread,
            listen=listen,
            launch=True,
            join=True,
            account_id=account_id,
            job=job,
        )
        if minted:
            return _finish_reserved_launch(re_row, launch=True, launch_fn=launch_fn)
        return _wait_for_joined_row(
            re_row,
            holder=holder,
            purpose=purpose,
            mission_kind=mission_kind,
            parent_thread=parent_thread,
            listen=listen,
            launch_fn=launch_fn,
            joined=joined,
            reentry=True,
            account_id=account_id,
            job=job,
        )


def register_lane(
    *,
    holder: str,
    purpose: str | None = None,
    mission_kind: str | None = None,
    parent_thread: str | None = None,
    launch: bool = True,
    launch_chrome: _LaunchFn | None = None,
    is_listening: _ListenFn | None = None,
    joined: list | None = None,
    account_id: str | None = None,
    shed_is_listening: _ListenFn | None = None,
    is_busy: Callable[[str], bool] | None = None,
    job: CustodyJob | None,
) -> Registration:
    """Reserve port under lock, launch Chrome outside lock, then flip active (F1).

    Same-parent operator mints join an allocating row whose driver lock is
    held and wait on the bind worker until that row is active. Lock-held join
    wait has no deadline. An allocating row whose holder is alive but holds no
    driver lock raises ``UnheldAllocatingJoinExceeded`` after
    ``_JOIN_UNHELD_ALIVE_GRACE_S``. The wait does not raise ``LaneError``.

    Session address is **not** known at Chrome mint — callers must
    ``bind_session_address`` when the CSE URL is first observed.

    ``mission_kind`` ∈ {root, hop, side, parallel} tags Chrome-host lineage;
    ``parent_thread`` is the bus private-request lane (not SDK ``nest_under``).

    *job* is required and has no default: a service caller passes its
    execution as ``CustodyJob("service_execution", execution_id)``, a CLI
    passes ``CustodyJob.registry_cli()``, and a launch with no job passes
    ``None`` and stays uncustodied. When this caller minted a row with a job
    and an exact child, the returned ``Registration.owner_binding_id`` is set;
    a joining caller and a jobless mint get ``None``.
    """
    if storage_refused("register_lane"):
        raise StorageUnavailable(
            "profile volume sentinel absent: register_lane refused"
        )

    if not holder or not str(holder).strip():
        raise RegistryError("holder is required")
    kind = _normalize_mission_kind(mission_kind)
    parent = _normalize_parent_thread(parent_thread)
    reclaim_best_effort()
    listen = is_listening or cdp_lane.is_listening
    _reclaim_stranded_allocating_rows(listen)
    launch_fn = launch_chrome or cdp_lane._launch_chrome
    row, minted = reserve_allocating_row(
        holder=holder,
        purpose=purpose,
        mission_kind=kind,
        parent_thread=parent,
        listen=listen,
        launch=launch,
        join=True,
        account_id=account_id,
        job=job,
    )
    if not minted:
        return _wait_for_joined_row(
            row,
            holder=holder,
            purpose=purpose,
            mission_kind=kind,
            parent_thread=parent,
            listen=listen,
            launch_fn=launch_fn,
            joined=joined,
            account_id=account_id,
            job=job,
        )
    from browser_governance.contract import admission_preflight_mode

    purpose_norm = str(purpose or "").strip()
    enforceable = (
        admission_preflight_mode() == "enforce"
        and purpose_norm not in OPERATOR_PURPOSES
    )
    admission = "enforceable" if enforceable else "warn_only"
    return _finish_reserved_launch(
        row,
        launch=launch,
        launch_fn=launch_fn,
        admission=admission,
        listen=listen,
        shed_is_listening=shed_is_listening,
        is_busy=is_busy,
    )


def exact_child_alive(row: Mapping[str, Any]) -> bool:
    """True when the row names an exact child that is running now.

    The child is ``chrome_pid`` (an int above 1) with the row's stored start
    ticks (a non-null int), and ``exact_child_state`` must report it ``alive``.
    Only ``/proc/<pid>/stat`` is read: no signal is sent and no port is probed.
    ``unknown`` is not alive.
    """
    state = _custody_write.exact_child_state(
        row.get("chrome_pid"), row.get("root_starttime_ticks")
    )
    return state == "alive"


def _owner_may_recover(row: Mapping[str, Any], owner_binding_id: str | None) -> bool:
    """True when an owned row may be handed back to the caller of ``reattach``.

    Three things must hold: the caller presents the binding recorded on the
    row, the row is ``active``, and its exact child is alive. Holder equality
    is not authority, and no other status is recovered.
    """
    custody = row.get("custody")
    recorded = custody.get("owner_binding_id") if isinstance(custody, Mapping) else None
    if not isinstance(recorded, str) or not recorded or owner_binding_id != recorded:
        return False
    return row.get("status") == "active" and exact_child_alive(row)


def reattach(
    registration_id: str,
    *,
    holder: str,
    job: CustodyJob | None,
    owner_binding_id: str | None = None,
) -> Registration:
    """Reattach a row by ID while claiming its driver lock under ports.lock.

    ``holder_pid`` moves to the reattaching process: after a cdp_ask recycle the
    row otherwise keeps the dead predecessor pid, and any reader keying on
    holder liveness would judge a driven row abandoned (a:36948 / 36963).

    The custody decision is taken inside the lock, right after the row is
    loaded and before any holder check, lock claim or write:

    - A row the decision retains pauses, with the decision's reason. The one
      exception is an owned row that is ``active``, has a live exact child,
      and whose recorded binding equals *owner_binding_id*: that row is
      handed back without a holder check, and its ``holder`` is not rewritten.
      An owned row in any other status, a dormant one included, pauses and is
      never relaunched.
    - A row whose exit was verified is refused with ``RegistryError``.
    - A row without custody keeps the holder contract: an ``active`` row needs
      the same *holder*, a dormant row needs the same *holder* and is
      relaunched, and any other status is refused. *owner_binding_id* is
      ignored for these rows.

    A pause writes nothing, journals nothing, claims no driver lock and emits
    no event.

    *job* is required and has no default. It is used only when a row without
    custody is dormant and this call relaunches it: the relaunched child is
    owned by *job*, or uncustodied when *job* is ``None``.

    Raises:
        RegistryError: unknown ID, verified exit, holder mismatch, or a row
            without custody that is neither ``active`` nor dormant.
        RegistrationPaused: the custody decision retains the row and the
            recovery conditions above are not all met.
        RegistryBusyError: another driver holds the row's lock.
    """
    if not holder or not str(holder).strip():
        raise RegistryError("holder is required")
    relaunch_from_dormant = False
    with _store.ports_lock():
        active = _store.load_active()
        row = active.get(registration_id)
        if row is None:
            raise RegistryError(f"unknown registration_id: {registration_id!r}")
        decision = custody_decision(row)
        owner_recovery = False
        if decision.retain:
            if decision.reason != "custody_owned" or not _owner_may_recover(
                row, owner_binding_id
            ):
                raise RegistrationPaused(
                    registration_id=registration_id, reason=decision.reason
                )
            owner_recovery = True
        elif decision.reason == "verified_exit":
            raise RegistryError(f"registration exited: {registration_id!r}")
        status = row.get("status")
        if status == STATUS_DORMANT:
            if row.get("holder") != holder:
                raise RegistryError(
                    f"holder mismatch for {registration_id!r}: "
                    f"expected {row.get('holder')!r}, got {holder!r}"
                )
            relaunch_from_dormant = True
        elif status != "active":
            raise RegistryError(
                f"registration {registration_id!r} is {row.get('status')!r}, not active"
            )
        else:
            if not owner_recovery and row.get("holder") != holder:
                raise RegistryError(
                    f"holder mismatch for {registration_id!r}: "
                    f"expected {row.get('holder')!r}, got {holder!r}"
                )
            _claim_driver_lock(registration_id)
            if row.get("holder_pid") != os.getpid():
                row = dict(row)
                row["holder_pid"] = os.getpid()
                row["reattached_at"] = time.time()
                active[registration_id] = row
                _store.write_active(active)
                _store.append_log("reattach", row)
            reg = _row_to_registration(row)
    if relaunch_from_dormant:
        from .dormant import relaunch_dormant

        return relaunch_dormant(registration_id, holder=holder, job=job)
    _events.emit(_events.cdp_port_reattached(reg))
    return reg


def deregister_lane(
    registration_id: str,
    *,
    kill: bool | None = None,
    reason: str = "released",
    keep_alive_reason: str | None = None,
    is_listening: _ListenFn | None = None,
) -> None:
    """Release, retain, or orphan-alive a lane; error paths never kill Chrome.

    ``kill=False`` (intentional retention) leaves status ``retained`` — listable,
    reserved, and distinct from hygiene ``orphaned_retry``. ``kill=True`` leaves
    ``released``. Error keep-alive paths leave ``orphaned_alive``.

    Explicit ``kill=True`` still kills residual Chrome on ``orphaned_alive`` /
    ``retained`` (and on already-``released`` rows) — mission cull must not no-op.

    A custody row is stopped only through the verified-exit writer, called
    under ``ports_lock`` after every refusal guard and with no listen gate.
    Unless that writer reports the exact child ``exited``, a ``kill=True``
    call writes nothing and returns: the row keeps its status and its owner
    record, and the child stays tracked. For a custody row the tab-sharer
    refusal applies whether or not the port listens. ``kill=False`` paths and
    rows without custody are unchanged.
    """
    listen = is_listening or cdp_lane.is_listening
    error_release = keep_alive_reason is not None or reason in {
        "cse_not_found",
        "probe_failed",
    }
    if kill is None:
        kill = reason == "released" and not error_release
    if kill:
        # Explicit kill wins over probe_failed / keep-alive retain.
        error_release = False
    pre_row = _store.load_active().get(registration_id)
    if isinstance(pre_row, dict) and pre_row.get("status") == STATUS_TAB:
        from .tab_rows import release_tab_row

        release_tab_row(registration_id)
        _release_driver_lock(registration_id)
        return
    with _store.ports_lock():
        active = _store.load_active()
        row = active.get(registration_id)
        if row is None:
            raise RegistryError(f"unknown registration_id: {registration_id!r}")
        status = row.get("status")
        if status == "released":
            if kill:
                if seat_open(row):
                    _store.append_log(
                        "deregister_kill_refused_seat_open",
                        {
                            "registration_id": registration_id,
                            "port": row.get("port"),
                            "seat_lane": row.get("seat_lane"),
                        },
                    )
                    _release_driver_lock(registration_id)
                    return
                outcome = _custody_write.settle_exact_exit(
                    active, registration_id, stop=True, site="deregister"
                )
                if outcome == "exited":
                    _store.write_active(active)
                elif outcome == "not_custody":
                    port = int(row["port"])
                    if listen(port):
                        __import__(
                            "claude_bundles.cdp_lane", fromlist=["verified_stop"]
                        ).verified_stop(row)
            _release_driver_lock(registration_id)
            return
        if status == STATUS_DORMANT:
            # The recorded port is historical: another host may own it now, so a
            # kill here could take down an unrelated Chrome.
            _release_driver_lock(registration_id)
            return
        if status in {"orphaned_alive", "retained"} and not kill:
            _release_driver_lock(registration_id)
            return

        port = int(row["port"])
        has_custody = row.get("custody") is not None
        # A custody row has no listen gate: its child is stopped by identity.
        if kill and (has_custody or listen(port)):
            from .tab_rows import live_tab_rows_for_host

            live_tabs = live_tab_rows_for_host(active, registration_id)
            if live_tabs:
                _store.append_log(
                    "deregister_kill_refused_tab_sharers",
                    {
                        "registration_id": registration_id,
                        "live_tabs": len(live_tabs),
                    },
                )
                with contextlib.suppress(Exception):
                    _events.emit(
                        _events.cdp_host_kill_refused_tab_sharers(
                            registration_id=registration_id,
                            site="deregister_lane",
                            live_tabs=len(live_tabs),
                        )
                    )
                row = dict(row)
                row["status"] = "retained"
                row["retained_at"] = time.time()
                row["retain_reason"] = "tab_sharers"
                active[registration_id] = row
                _store.write_active(active)
                _release_driver_lock(registration_id)
                return
            outcome = _custody_write.settle_exact_exit(
                active, registration_id, stop=True, site="deregister"
            )
            if outcome == "retained":
                _release_driver_lock(registration_id)
                return
            if outcome == "not_custody":
                __import__(
                    "claude_bundles.cdp_lane", fromlist=["verified_stop"]
                ).verified_stop(row)

        row = dict(row)
        if error_release:
            row["status"] = "orphaned_alive"
            row["orphaned_at"] = time.time()
            row["orphan_reason"] = keep_alive_reason or reason
        elif not kill:
            row["status"] = "retained"
            row["retained_at"] = time.time()
            row["retain_reason"] = (
                reason if reason not in {"released", "retained"} else "kill_false_exit"
            )
        else:
            row["status"] = "released"
            row["released_at"] = time.time()
        active[registration_id] = row
        _store.write_active(active)
        _store.append_log("deregister", row)
        _release_driver_lock(registration_id)

    _events.emit(_events.cdp_port_deregistered(_row_to_registration(row)))


def _kill_listener(port: int) -> None:
    import subprocess

    try:
        out = subprocess.check_output(
            ["ss", "-ltnpH", f"sport = :{port}"],
            text=True,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.CalledProcessError):
        return
    for tok in out.replace(",", " ").split():
        if tok.startswith("pid="):
            with contextlib.suppress(ValueError, ProcessLookupError, PermissionError):
                os.kill(int(tok.split("=", 1)[1].split(",")[0]), 15)
            return


def detach(registration_id: str, *, reason: str) -> dict[str, Any]:
    """Pop a superseded hop row after stand-down token and Chrome kill.

    A tab row owns no Chrome, so its port's listener and its host's profile
    are left alone.

    A custody row is reclaimed, logged and popped only after the verified-exit
    writer reports its exact child ``exited``. That writer runs under
    ``ports_lock`` after the unknown-row, open-seat and stand-down guards, with
    no listen gate. When another row shares the port it only probes; otherwise
    it stops the child. In the result, ``listener_killed`` is then true when a
    stop was permitted, as it is for a legacy row whose stop was attempted.

    Raises:
        ProtocolError: ``attachment.not_attached``, ``seat.open_on_detach`` or
            ``standdown.missing``; nothing was signalled.
        RegistrationPaused: the custody row's exit was not verified. Raised
            before any reclaim, log line or pop; the row is unchanged.
    """
    rid = (registration_id or "").strip()
    if not rid:
        raise ProtocolError(
            code="attachment.not_attached",
            message="registration_id required",
            source="rpc",
            retryable=False,
            data={},
        )
    _store.require_seat_authority(operation="detach")
    listen = cdp_lane.is_listening
    chat_url: str | None = None
    profile_outcome: str | None = None
    listener_killed = False
    with _store.ports_lock():
        active = _store.load_active()
        row = active.get(rid)
        if not isinstance(row, dict):
            raise ProtocolError(
                code="attachment.not_attached",
                message=f"unknown registration_id: {rid!r}",
                source="rpc",
                retryable=False,
                data={"registration_id": rid},
            )
        if seat_open(row):
            raise ProtocolError(
                code="seat.open_on_detach",
                message=f"seat still open on {rid!r}",
                source="rpc",
                retryable=False,
                data={"registration_id": rid, "seat_lane": row.get("seat_lane")},
            )
        if row.get("superseded_by") and not has_standdown_token(rid):
            raise ProtocolError(
                code="standdown.missing",
                message="stand-down token required before detach",
                source="rpc",
                retryable=False,
                data={"registration_id": rid},
            )
        chat_url = str(row.get("chat_url") or "").strip() or None
        row_copy = dict(row)
        port = row.get("port")
        listener_killed = False

        def _another_row_shares_port() -> bool:
            if not isinstance(port, int):
                return False
            for other_rid, other_row in active.items():
                if other_rid == rid or not isinstance(other_row, dict):
                    continue
                other_port = other_row.get("port")
                if not isinstance(other_port, int) or other_port != port:
                    continue
                if other_row.get("status") == STATUS_TAB:
                    return True
                if other_row.get("status") == "active" or seat_open(other_row):
                    return True
            return False

        is_tab = row_copy.get("status") == STATUS_TAB
        if row.get("custody") is not None:
            may_stop = not _another_row_shares_port()
            outcome = _custody_write.settle_exact_exit(
                active, rid, stop=may_stop, site="detach"
            )
            if outcome != "exited":
                raise RegistrationPaused(
                    registration_id=rid, reason=custody_decision(row).reason
                )
            listener_killed = may_stop
            row_copy = dict(row)
        elif (
            not is_tab
            and isinstance(port, int)
            and listen(port)
            and not _another_row_shares_port()
        ):
            __import__(
                "claude_bundles.cdp_lane", fromlist=["verified_stop"]
            ).verified_stop(row)
            listener_killed = True
        profile_outcome = (
            "skipped_tab_row"
            if is_tab
            else reclaim_profile_for_detached_row(rid, row_copy)
        )
        detached_at = time.time()
        log_row = {
            **row_copy,
            "detached_at": detached_at,
            "detach_reason": reason,
        }
        if profile_outcome not in ("success", "missing"):
            log_row["profile_reclaim_outcome"] = profile_outcome
            log_row["profile_suffix"] = row_copy.get("profile_suffix")
        _store.append_log("detached", log_row)
        from claude_bundles.cse_provenance import append_episode

        if chat_url:
            append_episode(
                chat_url=chat_url,
                registration_id=rid,
                cdp_url=f"http://127.0.0.1:{port}" if isinstance(port, int) else "",
                state="detached",
                reason=reason,
            )
        active.pop(rid, None)
        _store.write_active(active)
    from services.git_integration_worker.cse_session_holders import (
        release_holder_remote,
    )

    if chat_url:
        release_holder_remote(chat_url=chat_url, registration_id=rid, reason=reason)
    with contextlib.suppress(Exception):
        _events.emit(
            _events.cdp_attachment_detached(
                registration_id=rid,
                chat_url=chat_url,
                reason=reason,
            )
        )
    return {
        "registration_id": rid,
        "chat_url": chat_url,
        "reason": reason,
        "profile_reclaim": profile_outcome,
        "listener_killed": listener_killed,
    }


def prune_superseded_lane_hosts(parent_thread: str | None = None) -> list[str]:
    """Detach closed lane rows outside the open seat and one unacked predecessor.

    Phase 1a holds ``ports_lock`` only to read the fold, stamp evictions, and
    append ``standdown_pasted``. ``fold_attachment_journal`` runs after that
    lock is released because the fold takes the same non-reentrant flock.
    Phase 2 seals each evicted row to tape and detaches it outside the lock.
    A live port whose tape seal fails is left attached. A custody row whose
    exit is not verified pauses its own detach and stays attached; the loop
    continues to the next row. Returns detached ids.
    """
    import asyncio

    from .attachment_journal import fold_attachment_journal
    from .journal_projection import read_fold_rows

    lane_filter = (parent_thread or "").strip() or None
    evict_rids: list[str] = []
    appended = False
    listen = cdp_lane.is_listening
    with _store.ports_lock():
        active = _store.load_active()
        fold_rows = read_fold_rows()
        token_ids = {
            str(record.get("registration_id") or "").strip()
            for record in fold_rows
            if str(record.get("event") or "")
            in {"standdown_pasted", "standdown_unreachable"}
        }
        if lane_filter:
            lanes = {lane_filter}
        else:
            lanes = {
                str(row.get("parent_thread") or "").strip()
                for row in active.values()
                if isinstance(row, dict) and str(row.get("parent_thread") or "").strip()
            }
        now_ts = time.time()
        for lane in lanes:
            on_lane = [
                (rid, row)
                for rid, row in active.items()
                if isinstance(row, dict)
                and str(row.get("parent_thread") or "").strip() == lane
            ]
            open_ids = {rid for rid, row in on_lane if seat_open(row, lane)}
            closed = [(rid, row) for rid, row in on_lane if rid not in open_ids]
            unacked = [
                (rid, row)
                for rid, row in closed
                if str(row.get("seat_lane") or "") == lane and rid not in token_ids
            ]
            newest = ""
            if unacked:
                newest = max(
                    unacked,
                    key=lambda item: (
                        float(item[1].get("seat_bound_at") or 0.0),
                        float(item[1].get("started_at") or 0.0),
                        str(item[1].get("registration_id") or item[0]),
                    ),
                )[0]
            keep = set(open_ids)
            if newest:
                keep.add(newest)
            for rid, row in closed:
                if rid in keep:
                    continue
                if isinstance(row, dict) and _chrome_child_live(row, listen):
                    continue
                if (
                    isinstance(row, dict)
                    and row.get("status") == "allocating"
                    and not _holder_process_identity_dead(str(rid), row)
                ):
                    continue
                evict_rids.append(rid)
        for rid in evict_rids:
            row = active.get(rid)
            if not isinstance(row, dict):
                continue
            if row.get("seat_closed_at") is None:
                row["seat_closed_at"] = now_ts
                row["seat_close_reason"] = "superseded_keep_set_evicted"
            if rid not in token_ids:
                _store.append_log(
                    "standdown_pasted",
                    {
                        "registration_id": rid,
                        "chat_url": row.get("chat_url"),
                        "reason": "superseded_keep_set_evicted",
                        "pasted_at": now_ts,
                    },
                )
                appended = True
        _store.write_active(active)
    if appended:
        fold_attachment_journal()
    detached: list[str] = []
    for rid in evict_rids:
        from cdp_ask.cse_session_harvest import seal_predecessor_cse_to_tape

        try:
            asyncio.run(seal_predecessor_cse_to_tape(rid))
        except ProtocolError as exc:
            if exc.code == "standdown.tape_seal_failed":
                continue
            raise
        try:
            detach(rid, reason="superseded_keep_set_evicted")
        except ProtocolError as exc:
            if exc.code in {
                "attachment.not_attached",
                "seat.open_on_detach",
                "standdown.missing",
                "registration_paused",
            }:
                continue
            raise
        detached.append(rid)
    return detached
