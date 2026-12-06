"""Dormant CSE seats — URL-durable attendance without a live Chrome process.

A Cowork ``chat_url`` is the identity of a session; the Chrome process and its
CDP port are attach handles. Going dormant kills the process and frees the port
while keeping the URL binding and the seeded profile directory, so relaunch is a
Chrome start plus a cookie reseed rather than a full profile copy.

X clients are consumed per Chrome process, so dormancy — not a larger client
ceiling — is what bounds display occupancy.
"""

from __future__ import annotations

import contextlib
import dataclasses
import time
from pathlib import Path
from typing import Any

from claude_bundles import cdp_lane
from claude_bundles import cdp_registry_events as _events
from claude_bundles import cdp_registry_store as _store

from . import custody_write as _custody_write
from .custody import custody_decision
from .custody_write import CustodyJob
from .driver_locks import (
    _release_driver_lock,
    is_driver_lock_held,
    process_holds_driver_lock,
)
from .lifecycle import activate_allocating_row, reserve_allocating_row
from .models import (
    STATUS_DORMANT,
    STATUS_TAB,
    DormantSeat,
    Registration,
    RegistryError,
    SeatContended,
    _LaunchFn,
    _ListenFn,
    _row_to_dormant_seat,
    _row_to_registration,
    dormant_max_rows,
    dormant_ttl_s,
)
from .registry_module import registry_package

__all__ = [
    "dormant_candidate_reason",
    "dormant_for_chat_url",
    "host_protection_reason",
    "list_dormant",
    "make_dormant",
    "reclaim_dormant_rows",
    "relaunch_dormant",
]


def _place_display(registration_id: str, display: str) -> None:
    """Rewrite the row's display to the display relaunch actually admitted."""
    placed = display.strip()
    if not placed:
        return
    with _store.ports_lock():
        active = _store.load_active()
        current = active.get(registration_id)
        if not isinstance(current, dict):
            return
        if str(current.get("display") or "") == placed:
            return
        updated = dict(current)
        updated["display"] = placed
        active[registration_id] = updated
        _store.write_active(active)


def _dormant_row_revivable(row: dict[str, Any]) -> bool:
    """False when a dormant row must not be resumed by ``chat_url`` lookup."""
    if str(row.get("seat_close_reason") or "") == "dormant_holder_misbound":
        return False
    return bool(str(row.get("chat_url") or "").strip())


def list_dormant() -> list[DormantSeat]:
    """Return dormant seats newest first, so the freshest binding wins a tie."""
    rows = [
        _row_to_dormant_seat(row)
        for row in _store.load_active().values()
        if row.get("status") == STATUS_DORMANT and _dormant_row_revivable(row)
    ]
    return sorted(rows, key=lambda seat: seat.dormant_at or 0.0, reverse=True)


def dormant_for_chat_url(chat_url: str) -> DormantSeat | None:
    """Return the most recent dormant seat bound to *chat_url*, else None."""
    from claude_bundles.cse_url import claude_seat_identity_key

    target = claude_seat_identity_key(chat_url or "")
    if not target:
        return None
    for seat in list_dormant():
        if claude_seat_identity_key(seat.chat_url) == target:
            return seat
    return None


def host_protection_reason(row: dict[str, Any], *, registration_id: str) -> str | None:
    """Return why this host must keep its Chrome process, or None.

    Wake and stop-ack debt protect a host because the followup that discharges the
    obligation must land on the registered page, and the primary browser is the
    cookie source every relaunch depends on.
    """
    profile = _profile_for_row(row)
    if profile is not None and registry_package().is_primary_profile(profile):
        return "primary_profile"
    if is_driver_lock_held(registration_id) and not process_holds_driver_lock(
        registration_id
    ):
        return "driver_attached"
    from claude_bundles.cse_wake_retain import registration_has_wake_debt

    if registration_has_wake_debt(registration_id):
        return "wake_debt"
    active = _store.load_active()
    from .tab_rows import live_tab_rows_for_host

    if live_tab_rows_for_host(active, registration_id):
        return "tab_sharers"
    return None


def dormant_candidate_reason(
    row: dict[str, Any], *, registration_id: str
) -> str | None:
    """Return why a live row cannot go dormant, or None when it may.

    An allocating row is mid-relaunch: this process holds its driver lock until
    Chrome answers. Parking it would kill the listener and drop that lock, so
    the reason is ``allocating`` rather than ``driver_attached`` (which ignores
    the in-process holder).
    """
    if row.get("status") == STATUS_DORMANT:
        return "already_dormant"
    if row.get("status") == STATUS_TAB:
        return "status_tab"
    if row.get("status") == "allocating":
        return "allocating"
    protection = host_protection_reason(row, registration_id=registration_id)
    if protection is not None:
        return protection
    if not str(row.get("chat_url") or "").strip():
        return "no_chat_url"
    return None


def _profile_for_row(row: dict[str, Any]) -> Path | None:
    raw = row.get("profile")
    if raw:
        return Path(str(raw))
    suffix = row.get("profile_suffix")
    return cdp_lane.profile_for(str(suffix)) if suffix else None


def make_dormant(
    registration_id: str,
    *,
    reason: str = "idle_exit",
    is_listening: _ListenFn | None = None,
) -> DormantSeat | None:
    """Kill the owned Chrome and park the row as dormant; None when refused.

    Refusal is a normal outcome (an allocating relaunch, debt, an attached
    driver, or no bound URL) and leaves the row exactly as it was. The
    allocating check runs again under ``ports.lock``: the pre-lock snapshot can
    still be a lock-free active seat that a relaunch flips before this caller
    takes the lock. That re-check is a status compare only — the lock is not
    re-entrant — and it does not kill, write, or release the driver lock.

    A custody row is parked only after the verified-exit writer, called under
    the lock after those refusals, reports its exact child ``exited``. The
    parked row then keeps ``chrome_pid`` and its start ticks so the recorded
    exit keeps matching and the row stays releasable. An unverified exit is
    refused as ``custody_retained`` with nothing written. A row protected for
    another reason is refused as ``custody_protected``.
    """
    listen = is_listening or cdp_lane.is_listening
    # Debt and lock probes run before ports.lock: both read other registry files
    # under their own locking, and ports.lock is not re-entrant.
    prior = _store.load_active().get(registration_id)
    if prior is None:
        raise RegistryError(f"unknown registration_id: {registration_id!r}")
    refusal = dormant_candidate_reason(prior, registration_id=registration_id)
    if refusal is not None:
        _store.append_log(
            "dormant_refused",
            {"registration_id": registration_id, "reason": refusal},
        )
        return None

    with _store.ports_lock():
        active = _store.load_active()
        row = active.get(registration_id)
        if row is None or row.get("status") == STATUS_DORMANT:
            return None
        # Status compare only. dormant_candidate_reason takes other locks, and
        # ports.lock is not re-entrant. A relaunch can flip a lock-free active
        # snapshot to allocating between the pre-check and this re-read.
        if row.get("status") == "allocating":
            _store.append_log(
                "dormant_refused",
                {"registration_id": registration_id, "reason": "allocating"},
            )
            return None
        from .tab_rows import live_tab_rows_for_host

        if live_tab_rows_for_host(active, registration_id):
            _store.append_log(
                "dormant_refused",
                {"registration_id": registration_id, "reason": "tab_sharers"},
            )
            return None
        outcome = _custody_write.settle_exact_exit(
            active, registration_id, stop=True, site="park"
        )
        if outcome == "retained":
            _store.append_log(
                "dormant_refused",
                {"registration_id": registration_id, "reason": "custody_retained"},
            )
            return None
        if custody_decision(row).retain:
            _store.append_log(
                "dormant_refused",
                {"registration_id": registration_id, "reason": "custody_protected"},
            )
            return None
        port = row.get("port")
        if outcome == "not_custody" and isinstance(port, int) and listen(port):
            __import__("claude_bundles.cdp_lane", fromlist=["verified_stop"]).verified_stop(row)
        updated = dict(row)
        updated["status"] = STATUS_DORMANT
        updated["dormant_at"] = time.time()
        updated["dormant_reason"] = reason
        if updated.get("custody") is None:
            updated["chrome_pid"] = None
        active[registration_id] = updated
        _store.write_active(active)
        _store.append_log("dormant", updated)
        _release_driver_lock(registration_id)

    seat = _row_to_dormant_seat(updated)
    _record_dormant_episode(seat, reason=reason)
    with contextlib.suppress(Exception):
        _events.emit(
            _events.cdp_port_dormant(
                registration_id=seat.registration_id,
                port=seat.last_port,
                purpose=seat.purpose,
                chat_url=seat.chat_url,
                reason=reason,
            )
        )
    return seat


def _record_dormant_episode(seat: DormantSeat, *, reason: str) -> None:
    """Keep the URL binding evidence-bearing across the process gap."""
    from claude_bundles.cse_provenance import append_episode

    with contextlib.suppress(Exception):
        append_episode(
            chat_url=seat.chat_url,
            registration_id=seat.registration_id,
            cdp_url="",
            lane_thread=None,
            lineage={"parent_thread": seat.parent_thread}
            if seat.parent_thread
            else None,
            state=STATUS_DORMANT,
            reason=reason,
        )


def relaunch_dormant(
    registration_id: str,
    *,
    holder: str | None = None,
    launch_chrome: _LaunchFn | None = None,
    is_listening: _ListenFn | None = None,
    job: CustodyJob | None,
) -> Registration:
    """Restart a dormant seat's Chrome on a fresh port, reusing its profile.

    *job* is required and has no default. A non-None job makes the relaunched
    child owned by it, and the returned ``Registration.owner_binding_id`` is
    the new binding; ``None`` relaunches uncustodied and returns no binding.

    Raises:
        SeatContended: the row is not dormant, or the custody decision still
            retains it (``depth="reserve_custody"``): its previous child has
            no verified exit, so the ID cannot be reused.
        RegistryError: unknown ID, or the seat was closed before or during
            the relaunch. A custody row whose new child could not be stopped
            stays ``active`` and owned, with that child tracked.
    """
    row = _store.load_active().get(registration_id)
    if row is None:
        raise RegistryError(f"unknown registration_id: {registration_id!r}")
    if row.get("seat_closed_at") is not None:
        raise RegistryError(
            f"registration {registration_id!r} has seat_closed_at set; "
            "refusing relaunch of a superseded seat"
        )
    if row.get("status") != STATUS_DORMANT:
        observed = row.get("status")
        raise SeatContended(
            f"registration {registration_id!r} is {observed!r}, not dormant",
            retryable=True,
            data={
                "depth": "pre_lock_status_check",
                "observed_status": observed,
                "registration_id": registration_id,
            },
        )
    listen = is_listening or cdp_lane.is_listening
    launch_fn = launch_chrome or cdp_lane._launch_chrome
    chat_url = str(row.get("chat_url") or "")

    reserved, _minted = reserve_allocating_row(
        holder=holder or str(row["holder"]),
        purpose=row.get("purpose"),
        mission_kind=row.get("mission_kind"),
        parent_thread=row.get("parent_thread"),
        listen=listen,
        registration_id=registration_id,
        profile_suffix=str(row["profile_suffix"]),
        carry={
            "chat_url": chat_url,
            "relaunched_from_dormant_at": row.get("dormant_at"),
        },
        expect_status="dormant",
        launch=True,
        job=job,
    )
    launched_display = str(reserved.get("display") or "").strip()
    try:
        with cdp_lane.launch_display(launched_display or None):
            chrome_pid = launch_fn(
                int(reserved["port"]), Path(str(reserved["profile"]))
            )
        activated = activate_allocating_row(
            registration_id, chrome_pid, log_event="relaunch"
        )
    except Exception:
        # Restore under the lock. An unlocked read can miss a hop bind that
        # still holds ports.lock, and writing the pre-reserve snapshot then
        # clears seat_closed_at.
        _restore_dormant(registration_id, row)
        raise
    # Display is placement; chat URL stays the identity. Reserve writes the
    # admitted display; this rewrite covers a row that still names the old one.
    owner_binding_id = _custody_write.owner_binding_of(activated)
    _place_display(registration_id, launched_display)
    placed = _store.load_active().get(registration_id)
    if isinstance(placed, dict):
        activated = placed

    reg = _row_to_registration(activated)
    from claude_bundles.what_is_running_view import OPERATOR_PURPOSES

    purpose = str(row.get("purpose") or "").strip()
    parent = str(row.get("parent_thread") or "").strip()
    if parent and purpose in OPERATOR_PURPOSES:
        from claude_bundles.cdp_registry.session_address import bind_driving_seat

        # Supersede during Chrome launch lands after reserve. Binding would
        # clear seat_closed_at and close the hop that just won the seat.
        current = _store.load_active().get(registration_id) or {}
        if current.get("seat_closed_at") is not None:
            _abandon_superseded_relaunch(registration_id, row, current)
            raise RegistryError(
                f"registration {registration_id!r} has seat_closed_at set; "
                "refusing relaunch of a superseded seat"
            )
        bind_driving_seat(registration_id)
        bound = _store.load_active().get(registration_id) or {}
        if bound.get("seat_closed_at") is not None:
            _abandon_superseded_relaunch(registration_id, row, bound)
            raise RegistryError(
                f"registration {registration_id!r} has seat_closed_at set; "
                "refusing relaunch of a superseded seat"
            )
        reg = _row_to_registration(bound)
    with contextlib.suppress(Exception):
        _events.emit(
            _events.cdp_port_relaunched(
                registration_id=reg.registration_id,
                port=reg.port,
                purpose=reg.purpose,
                chat_url=chat_url,
            )
        )
    # Only the minting caller's return value carries the binding (S-2).
    return dataclasses.replace(reg, owner_binding_id=owner_binding_id)


def _abandon_superseded_relaunch(
    registration_id: str,
    prior: dict[str, Any],
    current: dict[str, Any],
) -> None:
    """Park a relaunch the hop already closed, and drop its Chrome.

    Leaving the row active with the driver lock held blocks both dormancy
    (``driver_attached``) and a later claim of the same lock.

    *prior* is the pre-relaunch snapshot, so a stop aimed at it can never
    reach the relaunched child. When *current* carries custody that stop is
    skipped; ``_restore_dormant`` settles the new child under its lock.
    """
    port = current.get("port")
    if isinstance(port, int) and current.get("custody") is None:
        with contextlib.suppress(Exception):
            __import__("claude_bundles.cdp_lane", fromlist=["verified_stop"]).verified_stop(prior)
    _restore_dormant(registration_id, prior)


def _restore_dormant(registration_id: str, prior: dict[str, Any]) -> None:
    """Put a failed relaunch back to dormant — the URL binding must survive.

    A close that landed after *prior* was read stays. Overwriting it would
    reopen the predecessor and drop ``superseded_by``.

    When the stored row is one the custody decision retains (a relaunched,
    owned child), the verified-exit writer settles that child first, under
    this lock. Without a verified exit the row is not written at all: it
    stays ``active`` and owned with its child tracked, and only the driver
    lock is released. After a verified exit the seat-closed branch parks the
    row keeping ``chrome_pid``, ticks and custody; the other branch restores
    *prior* as before, and the ``custody_exited`` journal line is then the
    record of the relaunched child's exit.
    """
    with contextlib.suppress(Exception):
        with _store.ports_lock():
            active = _store.load_active()
            current = active.get(registration_id)
            retained = (
                isinstance(current, dict)
                and custody_decision(current).retain
                and _custody_write.settle_exact_exit(
                    active, registration_id, stop=True, site="relaunch_unwind"
                )
                != "exited"
            )
            if retained:
                pass
            elif (
                isinstance(current, dict) and current.get("seat_closed_at") is not None
            ):
                closed = dict(current)
                closed["status"] = STATUS_DORMANT
                if closed.get("custody") is None:
                    closed["chrome_pid"] = None
                active[registration_id] = closed
                _store.write_active(active)
                _store.append_log("dormant_relaunch_failed", closed)
            else:
                active[registration_id] = dict(prior)
                _store.write_active(active)
                _store.append_log("dormant_relaunch_failed", dict(prior))
        _release_driver_lock(registration_id)


def reclaim_dormant_rows(
    *,
    now: float | None = None,
    ttl_s: float | None = None,
    max_rows: int | None = None,
) -> list[str]:
    """Drop dormant rows past the TTL or over the row cap; return reclaimed ids.

    Profiles are reclaimed here rather than at dormancy so a seat stays cheap to
    reopen for as long as it is plausibly wanted.
    """
    ts = time.time() if now is None else now
    ttl = dormant_ttl_s() if ttl_s is None else ttl_s
    cap = dormant_max_rows() if max_rows is None else max_rows
    reclaimed: list[str] = []
    with _store.ports_lock():
        active = _store.load_active()
        dormant = sorted(
            (
                (rid, row)
                for rid, row in active.items()
                if row.get("status") == STATUS_DORMANT
            ),
            key=lambda item: float(item[1].get("dormant_at") or 0.0),
            reverse=True,
        )
        for index, (rid, row) in enumerate(dormant):
            age = ts - float(row.get("dormant_at") or ts)
            over_cap = index >= cap
            if age < ttl and not over_cap:
                continue
            if custody_decision(row).retain:
                continue
            updated = dict(row)
            updated["status"] = "released"
            updated["released_at"] = ts
            updated["dormant_reclaim_reason"] = "over_cap" if over_cap else "ttl"
            active[rid] = updated
            reclaimed.append(rid)
            _store.append_log("dormant_reclaimed", updated)
        if reclaimed:
            _store.write_active(active)
    if reclaimed:
        with contextlib.suppress(Exception):
            _events.emit(
                _events.cdp_port_dormant_reclaimed(
                    registration_ids=reclaimed, trigger="hygiene"
                )
            )
    return reclaimed


def reap_dead_holder_tab_rows() -> list[str]:
    """Close or delete tab rows whose holder process is already dead.

    In-flight rows stay address-only with ``tab_kept_reason=holder_dead`` and
    the stale target closed. Rows with no execution in flight are deleted.
    Parked seat rows are skipped before any other check. A live ``holder_pid``
    is skipped, so this reap and ``hydrate_in_flight`` can run in either order
    and leave the same rows.
    """
    from claude_bundles.cdp_registry.execution_state import row_execution_in_flight
    from claude_bundles.cdp_registry.houseless_seat_row import is_parked_houseless_seat
    from claude_bundles.cdp_registry.hygiene import _pid_alive
    from claude_bundles.cdp_registry.tab_rows_reopen import (
        _keep_tab_row,
        release_tab_row,
    )

    touched: list[str] = []
    active = _store.load_active()
    for rid, row in list(active.items()):
        if not isinstance(row, dict) or row.get("status") != STATUS_TAB:
            continue
        if is_parked_houseless_seat(row):
            continue
        holder_pid = row.get("holder_pid")
        if not isinstance(holder_pid, int) or _pid_alive(holder_pid):
            continue
        if row_execution_in_flight(row) is not None:
            _keep_tab_row(str(rid), reason="holder_dead", close_target=True)
        else:
            release_tab_row(str(rid))
        touched.append(str(rid))
    return touched
