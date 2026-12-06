"""Manage profile trash, stale and orphan reclaim, and retained registry statuses without erasing durable history."""

from __future__ import annotations

import contextlib
import os
import shutil
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from claude_bundles import cdp_lane, cdp_lane_reaper
from claude_bundles import cdp_registry_store as _store

from . import custody_write as _custody_write
from .custody import custody_decision
from .models import (
    _RECLAIMABLE_STATUSES,
    DEFAULT_ACCOUNT_ID,
    STALE_ACTIVE_TTL_S,
    HygieneReclaimResult,
    _ListenFn,
    normalize_account_id,
    seat_open,
)
from .registry_module import registry_package
from .storage_guard import storage_refused

RECLAIM_TRASH_DIR = Path.home() / ".gateway" / ".reclaim-trash"


def _hygiene_should_retain(row: dict[str, Any]) -> bool:
    return custody_decision(row).retain


def _protected_registration_ids(
    active: dict[str, dict[str, Any]],
) -> frozenset[str]:
    return frozenset(
        rid
        for rid, row in active.items()
        if isinstance(row, dict) and _hygiene_should_retain(row)
    )


def _kill_legacy_orphan_row(row: dict[str, Any]) -> None:
    """Stop an orphaned row past its TTL, unless the row carries custody.

    The standing pass holds no stop authority over a custody row; such a row
    is released only by the verified-exit writer.
    """
    if row.get("custody") is not None:
        return
    cdp_lane.verified_stop(row)


def _profile_path_from_row(row: dict[str, Any]) -> Path | None:
    raw = row.get("profile")
    if raw:
        return Path(str(raw))
    suffix = row.get("profile_suffix")
    if suffix:
        return cdp_lane.profile_for(str(suffix))
    return None


def is_primary_profile(profile: Path) -> bool:
    """True when *profile* resolves to the attended primary Chrome profile path."""
    return profile.resolve() == cdp_lane.PRIMARY_PROFILE.resolve()


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _reclaim_profile_to_trash(
    profile: Path,
    trash_id: str,
    *,
    chrome_port_for_profile: Callable[[Path], int | None] | None = None,
) -> str:
    """Move a profile into reclaim trash; never touch PRIMARY."""
    probe = chrome_port_for_profile or cdp_lane.chrome_port_for_profile
    if not profile.exists():
        return "missing"
    if is_primary_profile(profile):
        return "skipped_primary"
    if probe(profile) is not None:
        return "skipped_live"
    reclaim_trash_dir = registry_package().RECLAIM_TRASH_DIR
    reclaim_trash_dir.mkdir(parents=True, exist_ok=True)
    dest = reclaim_trash_dir / trash_id
    if dest.exists():
        shutil.rmtree(dest)
    shutil.move(str(profile), str(dest))
    return "success"


def _empty_reclaim_trash() -> list[str]:
    removed: list[str] = []
    reclaim_trash_dir = registry_package().RECLAIM_TRASH_DIR
    if not reclaim_trash_dir.exists():
        return removed
    for entry in reclaim_trash_dir.iterdir():
        if entry.is_dir():
            shutil.rmtree(entry)
            removed.append(str(entry))
    return removed



def _tmp_chrome_dir_held(
    entry: Path,
    *,
    chrome_port_for_profile: Callable[[Path], int | None] | None = None,
) -> bool:
    """True when a live Chrome appears to hold *entry* as its user-data-dir."""
    probe = chrome_port_for_profile or cdp_lane.chrome_port_for_profile
    return probe(entry) is not None


def sweep_tmp_chrome_dirs(
    tmp_root: Path,
    *,
    now: float | None = None,
    dry_run: bool | None = None,
    chrome_port_for_profile: Callable[[Path], int | None] | None = None,
) -> list[Path]:
    """List/move stale ``chrome-*`` dirs under *tmp_root*.

    Default (``ULG_TMP_CHROME_REAP`` unset/``0``): dry-run — return age-eligible
    candidates without mutating. When enabled (``=1``): move *dead* dirs older
    than 24h into ``RECLAIM_TRASH_DIR``; live/held dirs (``chrome_port_for_profile``
    non-None) are spared. Never ``rmtree`` a live-held directory.
    """
    if now is None:
        now = time.time()
    if dry_run is None:
        dry_run = os.environ.get("ULG_TMP_CHROME_REAP", "0") != "1"
    candidates: list[Path] = []
    if not tmp_root.exists():
        return candidates
    reclaim_trash_dir = registry_package().RECLAIM_TRASH_DIR
    for entry in tmp_root.iterdir():
        if not entry.is_dir() or not entry.name.startswith("chrome-"):
            continue
        try:
            age_h = (now - entry.stat().st_mtime) / 3600.0
        except OSError:
            continue
        if age_h < 24.0:
            continue
        candidates.append(entry)
        if dry_run:
            continue
        if _tmp_chrome_dir_held(
            entry, chrome_port_for_profile=chrome_port_for_profile
        ):
            continue
        reclaim_trash_dir.mkdir(parents=True, exist_ok=True)
        dest = reclaim_trash_dir / entry.name
        if dest.exists():
            dest = reclaim_trash_dir / f"{entry.name}-{int(now)}"
        shutil.move(str(entry), str(dest))
    return candidates


def _orphan_profile_sweep(
    active: dict[str, dict[str, Any]],
    *,
    chrome_port_for_profile: Callable[[Path], int | None] | None = None,
) -> list[str]:
    probe = chrome_port_for_profile or cdp_lane.chrome_port_for_profile
    parent = cdp_lane.PRIMARY_PROFILE.parent
    profile_prefix = f"{cdp_lane.PRIMARY_PROFILE.name}-reg-"
    registered_suffixes = {
        str(row["profile_suffix"])
        for row in active.values()
        if row.get("profile_suffix")
    }
    removed: list[str] = []
    for path in parent.glob(f"{profile_prefix}*"):
        if is_primary_profile(path):
            continue
        suffix = path.name.removeprefix(f"{cdp_lane.PRIMARY_PROFILE.name}-")
        if suffix in registered_suffixes:
            continue
        if probe(path) is not None:
            continue
        if (
            _reclaim_profile_to_trash(
                path, f"orphan-{suffix}", chrome_port_for_profile=probe
            )
            == "success"
        ):
            removed.append(str(path))
    return removed


def _chrome_dead(row: dict[str, Any], listen: _ListenFn) -> bool:
    """True when the row names a Chrome pid that is gone and a port nobody serves."""
    chrome_pid = row.get("chrome_pid")
    port = row.get("port")
    if not isinstance(chrome_pid, int) or not isinstance(port, int):
        return False
    return not _pid_alive(chrome_pid) and not listen(port)


def _park_dead_chrome_row(
    rid: str, row: dict[str, Any], *, now: float
) -> dict[str, Any]:
    """Reclaim an active row whose Chrome is dead while its holder may still live.

    The holder pid being alive was the reason these rows were never reaped
    (a:36924: 7 of 24 active rows, holder 3614025 alive, Chrome gone). Holder
    liveness says the admitting process exists, not that the host does. A row
    with a bound ``chat_url`` keeps the session: it parks ``dormant`` in the
    same shape ``make_dormant`` writes, so a resume or followup relaunches it
    by URL. Without a URL there is nothing to resume and it is ``released``.
    Rows whose recorded execution is still in flight park too — the driver
    sees the dead tab as a host loss and resumes through the dormant seat.

    A custody row reaches here only after its exit was verified. It keeps
    ``chrome_pid`` and its start ticks, because that recorded exit releases
    the row only while it matches them.
    """
    updated = dict(row)
    if updated.get("custody") is None:
        updated["chrome_pid"] = None
    if str(row.get("chat_url") or "").strip():
        updated["status"] = "dormant"
        updated["dormant_at"] = now
        updated["dormant_reason"] = "chrome_dead_reap"
        _store.append_log("dormant", updated)
        with contextlib.suppress(Exception):
            from claude_bundles import cdp_registry_events as _events

            _events.emit(
                _events.cdp_port_dormant(
                    registration_id=rid,
                    port=row.get("port"),
                    purpose=row.get("purpose"),
                    chat_url=str(row.get("chat_url")),
                    reason="chrome_dead_reap",
                )
            )
    else:
        updated["status"] = "released"
        updated["released_at"] = now
        updated["reaped_dead_chrome"] = True
        _store.append_log("dead_chrome_reap", updated)
    return updated


def _reap_stale_active_rows(
    active: dict[str, dict[str, Any]],
    listen: _ListenFn,
    *,
    now: float | None = None,
    skip_rids: frozenset[str] | None = None,
) -> list[str]:
    """Reclaim active rows without a host: dead Chrome first, then the stale-TTL sweep.

    The dead-Chrome branch ignores ``holder_pid`` and ``STALE_ACTIVE_TTL_S``;
    the TTL branch keeps its live-holder skip for rows whose Chrome state is
    unknown (no ``chrome_pid`` recorded).
    """
    ts = time.time() if now is None else now
    skip = skip_rids or frozenset()
    reaped: list[str] = []
    for rid, row in active.items():
        if rid in skip:
            continue
        if row.get("status") != "active":
            continue
        if _chrome_dead(row, listen):
            active[rid] = _park_dead_chrome_row(rid, row, now=ts)
            reaped.append(rid)
            continue
        started = row.get("started_at")
        if not isinstance(started, (int, float)):
            continue
        if ts - float(started) < STALE_ACTIVE_TTL_S:
            continue
        holder_pid = row.get("holder_pid")
        if isinstance(holder_pid, int) and _pid_alive(holder_pid):
            continue
        port = row.get("port")
        if isinstance(port, int) and listen(port):
            continue
        updated = dict(row)
        updated["status"] = "released"
        updated["released_at"] = ts
        updated["reaped_stale_active"] = True
        active[rid] = updated
        reaped.append(rid)
        _store.append_log("stale_active_reap", updated)
    return reaped


def reclaim_profile_for_detached_row(
    registration_id: str,
    row: dict[str, Any],
    *,
    chrome_port_for_profile: Callable[[Path], int | None] | None = None,
) -> str:
    """Best-effort profile reclaim after ``detach`` (R7). Returns outcome token."""
    outcome, _profile = _reclaim_row_profile(
        registration_id,
        row,
        chrome_port_for_profile=chrome_port_for_profile,
    )
    return outcome


def _reclaim_row_profile(
    rid: str,
    row: dict[str, Any],
    *,
    chrome_port_for_profile: Callable[[Path], int | None] | None = None,
) -> tuple[str, Path | None]:
    profile = _profile_path_from_row(row)
    if profile is None:
        return "missing", None
    suffix = str(row.get("profile_suffix") or "")
    account = normalize_account_id(row.get("account_id"))
    if suffix.startswith("account-") or account != DEFAULT_ACCOUNT_ID:
        return "retained_account_profile", profile
    outcome = _reclaim_profile_to_trash(
        profile, rid, chrome_port_for_profile=chrome_port_for_profile
    )
    if outcome == "success":
        return "success", profile
    return outcome, profile


def _orphan_row_attached(
    rid: str, active: dict[str, dict[str, Any]], listen: _ListenFn
) -> bool:
    """Attachment predicate for the orphaned_alive reaper.

    Only a driver lock or a probed live CSE page counts. ``cdp_port_unreachable``
    is the reaper's own dead trigger; counting it as an attachment left every
    dead orphan reserved indefinitely (86 rows up to 40 days old — a:36906).
    """
    from .dormant_drain import _streaming_protection_reason

    if registry_package().is_driver_lock_held(rid):
        return True
    row = active.get(rid)
    if row is None:
        return False
    reason = _streaming_protection_reason(row, is_listening=listen)
    return reason is not None and reason != "cdp_port_unreachable"


def _close_seats_on_dropped_rows(
    active: dict[str, dict[str, Any]],
    keep: dict[str, dict[str, Any]],
    *,
    now: float | None = None,
) -> list[str]:
    """Persist ``seat_closed_at`` on rows hygiene drops so I6 cannot restore them.

    ``write_active`` restores any omitted row whose seat is still open. A reclaimed
    row has no Chrome and no port, so it cannot be a driving seat; without this
    close the same released row was reclaimed and resurrected on every pass while
    its port stayed reserved (a:36906: 31 passes in 2 h on one row).
    """
    ts = time.time() if now is None else now
    closing: dict[str, dict[str, Any]] = {}
    for rid, row in active.items():
        if rid in keep or not seat_open(row):
            continue
        closed = dict(row)
        closed["seat_closed_at"] = ts
        closed["seat_close_reason"] = "hygiene_reclaim"
        closing[rid] = closed
        _store.append_log(
            "hygiene_seat_closed",
            {
                "registration_id": rid,
                "seat_lane": row.get("seat_lane"),
                "port": row.get("port"),
                "prior_status": row.get("status"),
            },
        )
    if closing:
        _store.write_active({**keep, **closing})
    return sorted(closing)


def hygiene_reclaim_extended(
    *,
    include_stale_active: bool = True,
    include_orphan_sweep: bool = True,
    empty_trash: bool = True,
    is_listening: _ListenFn | None = None,
    chrome_port_for_profile: Callable[[Path], int | None] | None = None,
) -> HygieneReclaimResult:
    """Reclaim released/orphaned rows and optionally sweep stale active or orphan profiles.

    Order under the one owning ``ports_lock``: first the verified-exit writer
    probes every custody row without signalling, so an owned row whose exact
    child is already dead is recorded ``exited`` and released in this same
    pass; then the protected set is computed; then the reapers run on the
    unprotected rows. The orphaned-TTL reaper's ``kill_row`` never signals a
    custody row: this pass holds no stop authority over one.
    """
    if storage_refused("hygiene"):
        return HygieneReclaimResult(reclaimed_ports=[], removed_profiles=[])

    listen = is_listening or cdp_lane.is_listening
    reclaimed: list[int] = []
    removed: list[str] = []
    if include_stale_active:
        # Own ports.lock (not re-entrant): settle abandoned in-flight entries
        # before the reap reads them.
        from .execution_state import expire_stale_in_flight

        with contextlib.suppress(Exception):
            expire_stale_in_flight(should_retain=_hygiene_should_retain)
    with _store.ports_lock():
        active = _store.load_active()
        for rid, row in active.items():
            if isinstance(row, dict) and row.get("custody") is not None:
                _custody_write.settle_exact_exit(
                    active, rid, stop=False, site="hygiene"
                )
        protected = _protected_registration_ids(active)
        if include_stale_active:
            _reap_stale_active_rows(active, listen, skip_rids=protected)
        orphan_view: dict[str, dict[str, Any]] = (
            {rid: row for rid, row in active.items() if rid not in protected}
            if protected
            else active
        )
        cdp_lane_reaper.reap_orphaned_alive_rows(
            orphan_view,
            listen,
            kill_row=_kill_legacy_orphan_row,
            is_attached=lambda rid: _orphan_row_attached(rid, active, listen),
            include_ttl_reap=include_stale_active,
        )
        if protected:
            for rid, row in orphan_view.items():
                active[rid] = row
        keep: dict[str, dict[str, Any]] = {}
        for rid, row in active.items():
            if rid in protected:
                keep[rid] = row
                continue
            status = row.get("status")
            if status == "retained":
                # Intentional retention: never stamp orphaned_retry over it.
                # Reclaim only when glass/profile is dead (retention ended).
                outcome, profile = _reclaim_row_profile(
                    rid,
                    row,
                    chrome_port_for_profile=chrome_port_for_profile,
                )
                if outcome in ("skipped_live", "skipped_primary"):
                    keep[rid] = row
                    _store.append_log(
                        "hygiene_retained_kept",
                        {
                            "registration_id": rid,
                            **row,
                            "skip_reason": outcome,
                        },
                    )
                elif outcome in ("success", "missing"):
                    reclaimed.append(int(row["port"]))
                    if outcome == "success" and profile is not None:
                        removed.append(str(profile))
                    _store.append_log(
                        "hygiene_reclaim",
                        {
                            "registration_id": rid,
                            "port": row["port"],
                            "profile_suffix": row.get("profile_suffix"),
                            "profile": row.get("profile"),
                            "holder": row.get("holder"),
                            "status": "reclaimed",
                            "reclaim_outcome": outcome,
                            "profile_removed": outcome == "success",
                            "prior_status": "retained",
                        },
                    )
                else:
                    keep[rid] = row
            elif status in _RECLAIMABLE_STATUSES:
                outcome, profile = _reclaim_row_profile(
                    rid,
                    row,
                    chrome_port_for_profile=chrome_port_for_profile,
                )
                if outcome in ("skipped_live", "skipped_primary"):
                    updated = dict(row)
                    updated["status"] = "orphaned_retry"
                    keep[rid] = updated
                    _store.append_log(
                        "hygiene_orphaned_retry",
                        {"registration_id": rid, **updated, "skip_reason": outcome},
                    )
                elif outcome in ("success", "missing"):
                    reclaimed.append(int(row["port"]))
                    if outcome == "success" and profile is not None:
                        removed.append(str(profile))
                    _store.append_log(
                        "hygiene_reclaim",
                        {
                            "registration_id": rid,
                            "port": row["port"],
                            "profile_suffix": row.get("profile_suffix"),
                            "profile": row.get("profile"),
                            "holder": row.get("holder"),
                            "status": "reclaimed",
                            "reclaim_outcome": outcome,
                            "profile_removed": outcome == "success",
                        },
                    )
                else:
                    keep[rid] = row
            else:
                keep[rid] = row
        if include_orphan_sweep:
            removed.extend(
                _orphan_profile_sweep(
                    keep, chrome_port_for_profile=chrome_port_for_profile
                )
            )
        _close_seats_on_dropped_rows(active, keep)
        _store.write_active(keep)
    if empty_trash:
        _empty_reclaim_trash()
    return HygieneReclaimResult(
        reclaimed_ports=sorted(reclaimed),
        removed_profiles=sorted(set(removed)),
    )


def reclaim_best_effort() -> None:
    """Run hygiene reclaim without stale-active reaping while suppressing cleanup errors."""
    with contextlib.suppress(Exception):
        hygiene_reclaim_extended(include_stale_active=False)


def hygiene_reclaim_released() -> HygieneReclaimResult:
    """Reclaim all released and orphaned_retry registry rows with default hygiene options."""
    return hygiene_reclaim_extended()

