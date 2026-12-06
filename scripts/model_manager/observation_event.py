"""Emit observation-role events to the Event Service ingest socket (NDJSON over UDS).

Used by manage TUI / topology deploy flows for build lifecycle visibility.
Silent on failure — never raises.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import UTC, datetime
from typing import Any

logger = logging.getLogger(__name__)

_EVENTS_SOCK = os.environ.get(
    "EVENTS_INGEST_SOCK", "/tmp/universal-protocol/events.sock"
)


def _live_events_publish_disabled() -> bool:
    """Skip live Event Service writes during pytest unless explicitly opted in."""
    if os.environ.get("ULG_EVENTS_ENABLE") == "1":
        return False
    if os.environ.get("ULG_EVENTS_DISABLED") == "1":
        return True
    return bool(os.environ.get("PYTEST_CURRENT_TEST"))


async def _emit(
    signal: str,
    payload: dict[str, Any],
    *,
    source: str = "manage",
    role: str = "observation",
    scope: str = "node",
) -> None:
    if _live_events_publish_disabled():
        return
    now = datetime.now(UTC)
    event: dict[str, Any] = {
        "signal": signal,
        "source": source,
        "role": role,
        "scope": scope,
        "timestamp": now.isoformat(),
        "ts_unix_ms": int(now.timestamp() * 1000),
        "payload": payload,
    }
    line = json.dumps(event, default=str) + "\n"
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_unix_connection(_EVENTS_SOCK),
            timeout=2.0,
        )
        writer.write(line.encode())
        await asyncio.wait_for(writer.drain(), timeout=2.0)
        writer.close()
        await writer.wait_closed()
    except Exception:
        logger.debug("observation_event emit failed for %s", signal, exc_info=True)


async def emit_build_image_started(*, host: str, scope: str) -> None:
    await _emit("build.image.started", {"host": host, "scope": scope})


async def emit_build_image_completed(
    *,
    host: str,
    scope: str,
    success: bool,
    duration_s: float,
) -> None:
    await _emit(
        "build.image.completed",
        {
            "host": host,
            "scope": scope,
            "success": success,
            "duration_s": round(duration_s, 3),
        },
    )


async def emit_build_image_mismatch(
    *,
    host: str,
    mismatched_fields: list[str],
    local_labels: dict[str, str],
    remote_labels: dict[str, str],
) -> None:
    await _emit(
        "build.image.mismatch",
        {
            "host": host,
            "mismatched_fields": mismatched_fields,
            "local_labels": local_labels,
            "remote_labels": remote_labels,
        },
    )


# ---------------------------------------------------------------------------
# Fleet lifecycle events
# ---------------------------------------------------------------------------


async def emit_fleet_operation_started(
    *,
    operation: str,
    build: bool,
    scope: str,
    remotes: list[str],
    caller: str | None = None,
    reason: str | None = None,
) -> None:
    """Emitted when Sync+Restart All or Rebuild+Deploy All begins."""
    await _emit(
        "fleet.operation.started",
        {
            "operation": operation,
            "build": build,
            "scope": scope,
            "remotes": remotes,
            "caller": caller,
            "reason": reason,
        },
    )


async def emit_fleet_operation_rejected(
    *,
    operation: str,
    running_operation: str,
    caller: str | None,
    reason: str | None,
) -> None:
    """Emitted when single-flight rejects a second concurrent fleet operation."""
    await _emit(
        "fleet.operation.rejected",
        {
            "operation": operation,
            "running_operation": running_operation,
            "caller": caller,
            "reason": reason,
        },
    )


async def emit_fleet_cdp_ask_restart_decision(
    *,
    phase: str,
    action: str,
    reason: str,
    hostname: str | None = None,
) -> None:
    await _emit(
        "fleet.cdp_ask.restart_decision",
        {
            "phase": phase,
            "action": action,
            "reason": reason,
            "hostname": hostname,
        },
    )


async def emit_manage_lifecycle_requested(
    *,
    action: str,
    service: str | None,
    reason: str | None,
    caller: str | None,
    caller_thread_id: str | None,
    force: bool | None,
    peer_pid: int | None,
    peer_uid: int | None,
) -> None:
    await _emit(
        "manage.lifecycle.requested",
        {
            "action": action,
            "service": service,
            "reason": reason,
            "caller": caller,
            "caller_thread_id": caller_thread_id,
            "force": force,
            "peer_pid": peer_pid,
            "peer_uid": peer_uid,
        },
    )


async def emit_fleet_operation_completed(
    *,
    operation: str,
    build: bool,
    success: bool,
    duration_s: float,
    failures: list[str],
    caller: str | None = None,
    reason: str | None = None,
) -> None:
    await _emit(
        "fleet.operation.completed",
        {
            "operation": operation,
            "build": build,
            "success": success,
            "duration_s": round(duration_s, 3),
            "failures": failures,
            "caller": caller,
            "reason": reason,
        },
    )


async def emit_fleet_service_phase(
    *, phase: str, services: list[str], results: dict[str, bool]
) -> None:
    """Emitted after each restart phase (stop, start-critical, start-optional)."""
    await _emit(
        "fleet.service.phase",
        {"phase": phase, "services": services, "results": results},
    )


async def emit_fleet_service_step(
    *, phase: str, service: str, success: bool, duration_s: float
) -> None:
    """Per-service timing for each stop/start step within a fleet operation.

    Emitted after every individual service operation so bottlenecks can be
    identified by querying ``fleet.service.step`` events grouped by service.
    """
    await _emit(
        "fleet.service.step",
        {
            "phase": phase,
            "service": service,
            "success": success,
            "duration_s": round(duration_s, 3),
        },
    )


async def emit_fleet_relay_status(
    *, hostname: str, connected: bool, duration_s: float
) -> None:
    await _emit(
        "fleet.relay.status",
        {
            "hostname": hostname,
            "connected": connected,
            "duration_s": round(duration_s, 3),
        },
    )


# ---------------------------------------------------------------------------
# Sync emitter (for non-async callers, e.g. service_config recovery path)
# ---------------------------------------------------------------------------


def _emit_sync(
    signal: str,
    payload: dict[str, Any],
    *,
    source: str = "manage",
    role: str = "observation",
    scope: str = "node",
) -> None:
    """Blocking UDS emit — mirrors _emit for sync callers. Silent on failure."""
    import socket

    if _live_events_publish_disabled():
        return
    now = datetime.now(UTC)
    event: dict[str, Any] = {
        "signal": signal,
        "source": source,
        "role": role,
        "scope": scope,
        "timestamp": now.isoformat(),
        "ts_unix_ms": int(now.timestamp() * 1000),
        "payload": payload,
    }
    line = (json.dumps(event, default=str) + "\n").encode()
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(2.0)
            sock.connect(_EVENTS_SOCK)
            sock.sendall(line)
    except Exception:
        logger.debug("observation_event sync emit failed for %s", signal, exc_info=True)


def emit_relay_socket_recovery(
    *, socket_dir: str, owner_uid: int, recovered: bool
) -> None:
    """Emitted each time _recover_root_owned_socket_dir activates.

    Lets operators confirm this path trends to zero after Fix 1 lands.
    Signal: relay.socket.recovery
    """
    _emit_sync(
        "relay.socket.recovery",
        {"socket_dir": socket_dir, "owner_uid": owner_uid, "recovered": recovered},
    )


# ---------------------------------------------------------------------------
# Deferred restart-intent lifecycle events (git-worker event-driven drain, P2)
# ---------------------------------------------------------------------------
# Follow this module's UDS observation-emit pattern (top-level ``signal`` field,
# which the event-service WS ``/v1/subscribe`` filter keys on), colocated with
# the fleet emitters above. Signal names satisfy the lib signal regex
# (^[a-z]+(\.[a-z]+){1,4}$); scope=node.


async def emit_manage_restart_deferred(
    *, intent_id: str, service: str, drain_epoch: int | None, deadline_at: str
) -> None:
    """A non-force restart was deferred; the worker is draining (202 path)."""
    await _emit(
        "manage.restart.deferred",
        {
            "intent_id": intent_id,
            "service": service,
            "drain_epoch": drain_epoch,
            "deadline_at": deadline_at,
        },
    )


async def emit_manage_restart_expired(
    *,
    intent_id: str,
    service: str,
    armed_at: str | None,
    expires_at: str | None,
    last_status_reason: str,
) -> None:
    """A pending arm passed ``expires_at`` without beginning drain."""
    await _emit(
        "manage.restart.expired",
        {
            "intent_id": intent_id,
            "service": service,
            "armed_at": armed_at,
            "expires_at": expires_at,
            "last_status_reason": last_status_reason,
        },
    )


async def emit_manage_restart_draining(
    *,
    intent_id: str,
    service: str,
    elapsed_s: float,
    active_count: int,
    active_ops: list[dict[str, Any]],
    probe_ok: bool = True,
) -> None:
    """Periodic drain-progress heartbeat — observability-first (§3.2 step 5).

    Carries the live active-ops snapshot so a wedged/slow drain is visible and
    actionable well before any deadline; the deadline is a last resort, never the
    mechanism. ``probe_ok=False`` means the drain-state probe failed — do not
    treat ``active_count=0`` as a healthy idle worker.
    """
    await _emit(
        "manage.restart.draining",
        {
            "intent_id": intent_id,
            "service": service,
            "elapsed_s": round(elapsed_s, 1),
            "active_count": active_count,
            "active_ops": active_ops,
            "probe_ok": probe_ok,
        },
    )


async def emit_manage_restart_probe_unreachable(
    *,
    intent_id: str,
    service: str,
    elapsed_s: float,
    consecutive_failures: int,
    stuck_ops: list[dict[str, Any]],
    action: str | None = None,
    drain_epoch: int | None = None,
    worker_id: str | None = None,
) -> None:
    """Alert-only: drain-state probe unreachable for a sustained window.

    The supervisor keeps awaiting — killing is not constraint-safe when the
    worker bridge cannot be read.
    """
    await _emit(
        "manage.restart.probe_unreachable",
        {
            "intent_id": intent_id,
            "service": service,
            "action": action,
            "drain_epoch": drain_epoch,
            "worker_id": worker_id,
            "elapsed_s": round(elapsed_s, 1),
            "consecutive_failures": consecutive_failures,
            "stuck_ops": stuck_ops,
        },
    )


async def emit_manage_restart_drain_completed(
    *, intent_id: str, drain_epoch: int, worker_id: str | None
) -> None:
    """The worker converged to idle for this intent's epoch (pre-SIGTERM)."""
    await _emit(
        "manage.restart.drain_completed",
        {
            "intent_id": intent_id,
            "drain_epoch": drain_epoch,
            "worker_id": worker_id,
        },
    )


async def emit_manage_restart_force_applied(
    *,
    service: str,
    action: str,
    force_reason: str,
    caller_dispatch_id: str | None = None,
) -> None:
    """Caller forced a lifecycle action through Gate 1 busy with an audited reason."""
    payload: dict[str, Any] = {
        "service": service,
        "action": action,
        "force_reason": force_reason,
    }
    if caller_dispatch_id:
        payload["caller_dispatch_id"] = caller_dispatch_id
    await _emit("manage.restart.force_applied", payload)


async def emit_manage_restart_completed(
    *,
    intent_id: str,
    duration_s: float,
    authority_identity: dict[str, Any] | None = None,
) -> None:
    """The deferred restart finished (SIGTERM delivered, intent completed)."""
    payload: dict[str, Any] = {
        "intent_id": intent_id,
        "duration_s": round(duration_s, 1),
    }
    if authority_identity is not None:
        payload["authority_identity"] = authority_identity
    await _emit("manage.restart.completed", payload)


async def emit_manage_restart_failed(*, intent_id: str, reason: str) -> None:
    """The deferred restart could not complete (kill error / abort)."""
    await _emit(
        "manage.restart.failed",
        {"intent_id": intent_id, "reason": reason},
    )


async def emit_manage_restart_cancelled(*, intent_id: str) -> None:
    """Supervisor aborted a deferred restart after store cancel (no SIGTERM)."""
    await _emit(
        "manage.restart.cancelled",
        {"intent_id": intent_id},
    )


async def emit_manage_recycle_requested(*, intent_id: str | None = None) -> None:
    """Seat asked manage to recycle git_integration_worker (pre-intent)."""
    from charter_runner_store.recycle_giw_events import ManageRecycleRequested

    event = ManageRecycleRequested(intent_id=intent_id)
    await _emit(event.signal, dict(event.payload))


async def emit_manage_recycle_drain_attempted(*, intent_id: str, idle_s: float) -> None:
    """Drain-gated recycle is armed; force has not run."""
    from charter_runner_store.recycle_giw_events import ManageRecycleDrainAttempted

    event = ManageRecycleDrainAttempted(intent_id=intent_id, idle_s=idle_s)
    await _emit(event.signal, dict(event.payload))


async def emit_manage_recycle_escalated(
    *,
    intent_id: str,
    idle_s: float,
    active_count: int,
    stuck_ops: list[dict[str, Any]] | None = None,
    park_attempted: bool | None = None,
    park_refusals: list[dict[str, Any]] | None = None,
) -> None:
    """Idle-on-no-progress gate tripped; force kill follows."""
    from charter_runner_store.recycle_giw_events import ManageRecycleEscalated

    event = ManageRecycleEscalated(
        intent_id=intent_id,
        idle_s=idle_s,
        active_count=active_count,
        stuck_ops=stuck_ops,
        park_attempted=park_attempted,
        park_refusals=park_refusals,
    )
    await _emit(event.signal, dict(event.payload))


async def emit_manage_restart_park_live_requested(
    *,
    intent_id: str,
    requested: list[str],
    refused: list[dict[str, Any]],
    live_after: int,
) -> None:
    """Supervisor step 1b asked GIW to park live dispatches for this intent."""
    await _emit(
        "manage.restart.park_live_requested",
        {
            "intent_id": intent_id,
            "requested": requested,
            "refused": refused,
            "live_after": live_after,
        },
    )


async def emit_manage_recycle_completed(
    *, intent_id: str, escalated: bool, duration_s: float
) -> None:
    """Recycle finished a process restart."""
    from charter_runner_store.recycle_giw_events import ManageRecycleCompleted

    event = ManageRecycleCompleted(
        intent_id=intent_id, escalated=escalated, duration_s=duration_s
    )
    await _emit(event.signal, dict(event.payload))


async def emit_manage_restart_timeout(
    *,
    intent_id: str,
    service: str,
    deadline_at: str | None,
    stuck_ops: list[dict[str, Any]],
    affordances: list[str],
) -> None:
    """Alert-only: the deadline passed before convergence (R-F).

    NEVER an auto-SIGKILL and NEVER a status terminal — the supervisor
    keep-awaits. Surfaces stuck-op identity plus cancel / force-preempt verbs.
    """
    await _emit(
        "manage.restart.timeout",
        {
            "intent_id": intent_id,
            "service": service,
            "deadline_at": deadline_at,
            "stuck_ops": stuck_ops,
            "affordances": affordances,
        },
    )


# ---------------------------------------------------------------------------
# Operator restart-window visibility (friction 24630)
# ---------------------------------------------------------------------------


async def emit_manage_restart_window_opened(
    *,
    window_id: str,
    scope: str,
    service_set: list[str],
    deadline_at: str,
    reason: str,
) -> None:
    """Operator-authored restart window opened — MUST precede the first stop."""
    await _emit(
        "manage.restart.window.opened",
        {
            "window_id": window_id,
            "scope": scope,
            "service_set": service_set,
            "deadline_at": deadline_at,
            "reason": reason,
        },
    )


async def emit_manage_restart_window_cleared(
    *,
    window_id: str,
    scope: str,
    service_set: list[str],
    reason: str,
) -> None:
    """Restart window cleared (healthy, fleet completed, or TTL sweep)."""
    await _emit(
        "manage.restart.window.cleared",
        {
            "window_id": window_id,
            "scope": scope,
            "service_set": service_set,
            "reason": reason,
        },
    )


async def emit_manage_propagation_settle_looked_empty(
    *,
    service: str,
    settle_not_before_monotonic: float,
    source: str,
) -> None:
    """Settle ran after restart completion but no open rows matched the service."""
    await _emit(
        "manage.propagation.settle.looked_empty",
        {
            "service": service,
            "settle_not_before_monotonic": settle_not_before_monotonic,
            "source": source,
        },
    )


# ---------------------------------------------------------------------------
# Manage-owned digest tick loop (todo:digest-manage-tick-loop)
# ---------------------------------------------------------------------------


async def emit_manage_started(payload: dict[str, Any]) -> bool:
    """Emit ``manage.started`` once manage.sock is bound.

    Returns True once the event line was written and the connection closed (not an acknowledgement that it was stored). Honors
    ``_live_events_publish_disabled()`` (returns False). Does not raise.
    """
    if _live_events_publish_disabled():
        return False
    now = datetime.now(UTC)
    event: dict[str, Any] = {
        "signal": "manage.started",
        "source": "manage",
        "role": "observation",
        "scope": "node",
        "timestamp": now.isoformat(),
        "ts_unix_ms": int(now.timestamp() * 1000),
        "payload": payload,
    }
    line = json.dumps(event, default=str) + "\n"
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_unix_connection(_EVENTS_SOCK),
            timeout=2.0,
        )
        writer.write(line.encode())
        await asyncio.wait_for(writer.drain(), timeout=2.0)
        writer.close()
        await writer.wait_closed()
        return True
    except Exception:
        logger.debug("observation_event emit failed for manage.started", exc_info=True)
        return False


async def emit_manage_digest_tick_started() -> None:
    """Periodic digest ticker started with manage lifecycle."""
    await _emit("manage.digest.tick.started", {})


async def emit_manage_digest_tick_stopped() -> None:
    """Periodic digest ticker stopped; in-flight to_thread tick drained."""
    await _emit("manage.digest.tick.stopped", {})


async def emit_manage_digest_tick_skipped(*, reason: str) -> None:
    """Tick skipped (cortex-api unhealthy, wrong extract backend, etc.)."""
    await _emit("manage.digest.tick.skipped", {"reason": reason})


async def emit_manage_digest_tick_error(*, reason: str) -> None:
    """Non-fatal tick failure; loop continues."""
    await _emit("manage.digest.tick.error", {"reason": reason})


async def emit_manage_digest_tick_completed(*, count: int, status: str) -> None:
    """Tick advanced at least one job."""
    await _emit("manage.digest.tick.completed", {"count": count, "status": status})


# Charter + conveyor emitters live in sibling modules; re-export for callers.
from scripts.model_manager import (  # noqa: E402
    observation_event_charter as _charter_events,
)
from scripts.model_manager import (  # noqa: E402
    observation_event_conveyor as _conveyor_events,
)

__all__ = [
    name
    for name in dir(_charter_events)
    if name.startswith("emit_") and not name.startswith("emit__")
] + [
    name
    for name in dir(_conveyor_events)
    if name.startswith("emit_") and not name.startswith("emit__")
]

for _name in __all__:
    if hasattr(_charter_events, _name):
        globals()[_name] = getattr(_charter_events, _name)
    elif hasattr(_conveyor_events, _name):
        globals()[_name] = getattr(_conveyor_events, _name)
