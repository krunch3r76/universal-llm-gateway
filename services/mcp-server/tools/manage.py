"""Manage service tool — agent-driven service lifecycle via manage.sock.

Connects to /tmp/universal-protocol/manage.sock (JSON-RPC 2.0 over UDS).
Exposes status, health, start, stop, restart, sync_restart, rebuild,
wait_healthy, busy_status, list_restart_intents, cancel_restart_intent, whoami,
and recycle_giw for
gateway-managed services. Life seats should prefer the dedicated
``recycle_giw`` tool; this action exists for already-admitted code seats.
Single entry point reduces agent context overhead.
"""

from __future__ import annotations

import json
import os
import socket
import threading
import time
from typing import TYPE_CHECKING, Any

from mcp_events import monotonic_now, record
from transport_utils import MANAGE_SOCKET
from universal_logging import get_logger

if TYPE_CHECKING:
    from fastmcp import FastMCP

logger = get_logger(__name__)

_DEFAULT_TIMEOUT = 30.0
_WAIT_HEALTHY_BUFFER = 30.0
_PROGRESS_PROBE_TIMEOUT = 5.0

_VALID_ACTIONS = frozenset(
    {
        "status",
        "health",
        "start",
        "stop",
        "restart",
        "sync_restart",
        "rebuild",
        "wait_healthy",
        "busy_status",
        "restart_intent_status",
        "list_restart_intents",
        "cancel_restart_intent",
        "whoami",
        "recycle_giw",
    }
)

_GIW_FORCE_REFUSED_REASON = "giw_force_refused"
_GIW_LIFECYCLE_FORCE_ACTIONS = frozenset({"stop", "restart", "sync_restart"})
_ATTRIBUTED_LIFECYCLE_ACTIONS = frozenset(
    {
        "start",
        "stop",
        "restart",
        "sync_restart",
        "rebuild",
        "recycle_giw",
        "fleet_sync_restart",
        "fleet_rebuild_deploy",
    }
)


def _conductor_descended_manage_refused(
    dispatch_id: str, action: str, *, force: bool = False
) -> bool:
    """True when a state-changing action must not reach manage.sock.

    Lineage is the ledger walk in ``conductor_descent``. An empty dispatch id
    never reaches this helper. Lookup errors fail open so a seat the ledger
    cannot see is not refused here; the stdio bridge refuses before forward
    using the GIW-stamped dispatch id.
    """
    from implement_admission.conductor_descent import (
        conductor_descended_manage_action_refused,
        descends_from_conductor,
        ledger_lineage_lookup,
    )

    try:
        if not descends_from_conductor(dispatch_id, ledger_lineage_lookup):
            return False
    except Exception:
        logger.warning(
            "conductor descent lookup failed for %s; manage gate fail-open",
            dispatch_id,
            exc_info=True,
        )
        return False
    return conductor_descended_manage_action_refused(action, force=force)


def _refuse_giw_force() -> dict[str, str]:
    return {
        "error": (
            "force is not permitted for git_integration_worker stop, restart, "
            "or sync_restart."
        ),
        "reason": _GIW_FORCE_REFUSED_REASON,
        "fix_hint": (
            "Omit force on manage calls for git_integration_worker so "
            "api_dispatch takes the supervised drain path "
            "(_git_worker_drain_supervised)."
        ),
    }


def _call_manage(
    body: dict[str, Any], *, timeout: float = _DEFAULT_TIMEOUT
) -> dict[str, Any]:
    """Send one JSON-RPC request to manage.sock and return the parsed response."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        try:
            sock.connect(MANAGE_SOCKET)
            sock.sendall(json.dumps(body).encode() + b"\n")
            data = b""
            while True:
                chunk = sock.recv(65_536)
                if not chunk:
                    break
                data += chunk
                if b"\n" in data:
                    break
            return json.loads(data.strip())
        except FileNotFoundError:
            # Common when ./manage TUI is not running; error message guides user.
            # Do not log as ERROR (per quality gates — use event instead).
            logger.warning("Manage socket not found: %s", MANAGE_SOCKET)
            return {
                "error": (
                    "manage.sock not found. Ensure ./manage is running (TUI or headless)."
                )
            }
        except TimeoutError:
            return {
                "error": f"Manage API call timed out after {timeout:.0f}s",
                "_timeout": True,
            }
        except ConnectionRefusedError as exc:
            return {"error": f"Manage API not reachable: {exc}"}
        except json.JSONDecodeError as exc:
            return {"error": f"Malformed response from manage API: {exc}"}
        except Exception as exc:
            logger.warning("Manage API call failed unexpectedly: %s", exc)
            return {"error": f"Manage API call failed: {exc}"}


def _extract_result(raw: dict[str, Any]) -> dict[str, Any]:
    """Unwrap JSON-RPC envelope; surface error as {'error': ...}.

    Args:
        raw: JSON-RPC 2.0 response dict (result or error key).

    Returns:
        result dict on success, or {'error': message} when the response contains error.
    """
    if "error" in raw:
        err = raw["error"]
        msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
        result = {"error": msg}
        if raw.get("_timeout"):
            result["timed_out"] = True
        return result
    return raw.get("result", raw)


def _probe_manage(method: str, *, service: str = "") -> dict[str, Any]:
    """Best-effort follow-up probe used after long-running rebuild timeouts."""
    params: dict[str, Any] = {}
    if service:
        params["service"] = service
    raw = _call_manage(
        {"jsonrpc": "2.0", "method": method, "params": params, "id": 1},
        timeout=_PROGRESS_PROBE_TIMEOUT,
    )
    return _extract_result(raw)


def _build_info_from_status(status_result: dict[str, Any]) -> dict[str, Any]:
    """Extract gateway build info from a status result when present."""
    build_info = status_result.get("build", {})
    return build_info if isinstance(build_info, dict) else {}


def _service_status_from_probes(
    status_result: dict[str, Any], health_result: dict[str, Any], service: str
) -> str:
    """Resolve a service status string from health/status probe results."""
    if "error" not in health_result:
        value = str(health_result.get("status", "")).strip()
        if value:
            return value
    if "error" not in status_result:
        services = status_result.get("services", {})
        if isinstance(services, dict):
            return str(services.get(service, "")).strip()
    return ""


def _lifecycle_timeout_result(
    action: str, service: str, timeout: float
) -> dict[str, Any]:
    """Return a progress-oriented result after a long lifecycle call outlives its socket budget."""
    status_result = _probe_manage("status")
    health_result = _probe_manage("health", service=service)

    build_info = _build_info_from_status(status_result)
    service_status = _service_status_from_probes(status_result, health_result, service)
    action_label = action.replace("_", " ")
    action_title = action_label.capitalize()

    build_running = bool(build_info.get("running"))
    image_status = str(build_info.get("image_status", "")).strip()
    if action == "rebuild" and (build_running or image_status == "building"):
        return {
            "status": "in_progress",
            "service": service,
            "timed_out": True,
            "message": (
                f"{action_title} is still running after {timeout:.0f}s. "
                "The client timed out, but manage.sock reports the build is active."
            ),
            "build": build_info,
            "health": health_result,
            "next_step": (
                f"Call manage(action='wait_healthy', service='{service}', timeout=120) "
                "or poll health/status."
            ),
        }
    if service_status == "running":
        return {
            "status": "ok",
            "service": service,
            "timed_out": True,
            "message": (
                f"{action_title} exceeded the {timeout:.0f}s client budget, "
                f"but {service} is running now."
            ),
            "build": build_info,
            "health": health_result,
        }
    if service_status == "unhealthy":
        return {
            "status": "in_progress",
            "service": service,
            "timed_out": True,
            "message": (
                f"{action_title} exceeded the {timeout:.0f}s client budget. "
                f"manage.sock reports {service} as unhealthy/starting, so the operation may still be settling."
            ),
            "build": build_info,
            "health": health_result,
            "next_step": (
                f"Call manage(action='wait_healthy', service='{service}', timeout=120) "
                "or poll health/status."
            ),
        }
    return {
        "error": f"Manage API call timed out after {timeout:.0f}s",
        "timed_out": True,
        "service": service,
        "build": build_info,
        "health": health_result,
    }


_LIVENESS_POLL_S = 5.0


def _restart_intent_view(result: dict[str, Any]) -> dict[str, Any] | None:
    """Return the embedded restart-intent object, or None when absent or null."""
    intent = result.get("restart_intent")
    if isinstance(intent, dict):
        return intent
    return None


def _result_names_armed_intent(
    result: dict[str, Any],
    *,
    service: str | None,
    intent_id: str,
    armed_id: str | None,
) -> bool:
    """True when this manage result is about the armed mcp intent.

    An mcp-scoped read with a null intent names it too: the live mcp intent
    is gone. A different service, or a different id, does not.
    """
    if service not in {None, "", "mcp"} and result.get("service") not in {
        None,
        "",
        "mcp",
    }:
        return False
    named = str(
        result.get("intent_id")
        or (_restart_intent_view(result) or {}).get("restart_intent_id")
        or intent_id
        or ""
    )
    if armed_id and named and named != armed_id:
        return False
    if service == "mcp":
        return True
    if result.get("service") == "mcp":
        return True
    if armed_id and named == armed_id:
        return True
    return False


def note_mcp_pending_intent(
    action: str,
    service: str | None,
    result: dict[str, Any],
    *,
    intent_id: str = "",
) -> None:
    """Arm or clear the in-process admit fence from a manage result.

    A drain holds later tools/call only after this process sets the flag.
    A deferred mcp result that carries ``restart_intent_id`` arms it and
    stores that id. The flag clears when an mcp result shows that intent is
    no longer pending: a cancel that landed, a refused cancel, ``intent_not_found``,
    or a ``restart_intent`` / busy read whose status is terminal or null.
    A still-live status confirms the hold so the max-age backstop does not
    open the fence during a real drain. Soft-defers, other services, and
    socket errors leave the flag as it is. A failure to import the drain
    module leaves the manage result unchanged. Arming starts an off-request
    poll of ``restart_intent_status`` so the flag can drop without a later
    tools/call from a seat.
    """
    if not isinstance(result, dict) or "error" in result:
        return
    try:
        from middleware.drain import (
            confirm_pending_mcp_intent,
            intent_status_still_pending,
            liveness_watch_enabled,
            pending_mcp_intent_id,
            set_pending_mcp_intent,
        )
    except Exception:
        logger.warning("mcp admit fence unavailable", exc_info=True)
        return
    if (
        service == "mcp"
        and result.get("status") == "deferred"
        and result.get("restart_intent_id")
    ):
        armed = str(result["restart_intent_id"])
        set_pending_mcp_intent(True, intent_id=armed)
        if liveness_watch_enabled():
            _start_mcp_intent_watch(armed)
        return
    armed_id = pending_mcp_intent_id()
    if not _result_names_armed_intent(
        result, service=service, intent_id=intent_id, armed_id=armed_id
    ):
        return
    if action == "cancel_restart_intent" and (
        result.get("status") == "cancelled"
        or result.get("already_terminal")
        or result.get("status") == "expired"
    ):
        set_pending_mcp_intent(False)
        return
    if result.get("status") == "refused" or result.get("reason") == "intent_not_found":
        set_pending_mcp_intent(False)
        return
    if "restart_intent" not in result:
        return
    view = _restart_intent_view(result)
    if view is None:
        set_pending_mcp_intent(False)
        return
    status = view.get("status")
    status_text = status if isinstance(status, str) else None
    view_id = str(view.get("restart_intent_id") or intent_id or armed_id or "")
    if intent_status_still_pending(status_text):
        if view_id:
            confirm_pending_mcp_intent(view_id)
        return
    set_pending_mcp_intent(False)


def recheck_armed_mcp_intent() -> None:
    """Read the armed intent from manage.sock and clear the fence when it is dead.

    Called off the tools/call path by the liveness watch. A socket error
    leaves the flag set; the hold-age backstop in the drain middleware
    fail-opens when confirms stop arriving. No armed id is a no-op.
    """
    from middleware.drain import pending_mcp_intent_id

    armed_id = pending_mcp_intent_id()
    if not armed_id:
        return
    raw = _call_manage(
        {
            "jsonrpc": "2.0",
            "method": "restart_intent_status",
            "params": {"intent_id": armed_id},
            "id": 1,
        },
        timeout=_PROGRESS_PROBE_TIMEOUT,
    )
    note_mcp_pending_intent(
        "restart_intent_status",
        "mcp",
        _extract_result(raw),
        intent_id=armed_id,
    )


def _start_mcp_intent_watch(intent_id: str) -> None:
    """Poll intent liveness until the fence drops or the id changes.

    The thread is a daemon so process exit does not wait on it. One watch
    per arm; a newer id causes the older loop to return.
    """
    thread = threading.Thread(
        target=_watch_mcp_intent,
        args=(intent_id,),
        name=f"mcp-intent-liveness-{intent_id}",
        daemon=True,
    )
    thread.start()


def _watch_mcp_intent(intent_id: str) -> None:
    from middleware.drain import liveness_watch_enabled, pending_mcp_intent_id

    while True:
        time.sleep(_LIVENESS_POLL_S)
        if not liveness_watch_enabled():
            return
        if pending_mcp_intent_id() != intent_id:
            return
        try:
            recheck_armed_mcp_intent()
        except Exception:
            logger.warning("mcp intent liveness recheck failed", exc_info=True)
        if pending_mcp_intent_id() != intent_id:
            return


def register_manage_tools(mcp: FastMCP) -> None:
    """Register the manage tool on the MCP server instance."""

    @mcp.tool(title="Manage Services")
    def manage(
        action: str,
        service: str = "",
        timeout: float = 120.0,
        force: bool = False,
        force_reason: str = "",
        reason: str = "",
        root_id: str = "",
        clear_wip: bool = False,
        reenroll: bool = False,
        intent_id: str = "",
        park_live: bool = True,
        wait_for_boundary: bool = False,
        intent_ttl_s: float = 0.0,
        caller_dispatch_id: str = "",
        caller_thread_id: str = "",
    ) -> dict[str, Any]:
        """Service lifecycle — start, stop, restart, sync_restart, rebuild, health, wait_healthy.

        action: lifecycle action (see table below)
        service: service name (required for most actions)
        timeout: seconds to wait for wait_healthy (default 120)
        force: bypass the drain check for stop/restart/sync_restart (default False)
        force_reason: required when force=true while Gate 1 reports busy or
                   restart_would_defer (coordinator judgment; never a silent default)
        park_live: for git_integration_worker stop/restart/sync_restart — after a
                   20s grace, park resume-eligible live cursor-sdk dispatches
                   (sdk_agent_id and SDK store dir on disk) instead of waiting
                   out a heartbeating job. Non-eligible occupants drain-wait.
                   Default True. Pass false to drain-wait every occupant.
        wait_for_boundary: for git_integration_worker — defer begin_drain until
                   GIW active_count==0. While the intent is pending, new top-level
                   write admits queue (nested children still start). Arm expires
                   after 900s by default (intent_ttl_s > 0 overrides); expiry
                   releases the hold. Default False.
        intent_ttl_s: optional arm TTL seconds. 0/omit = default (600s; 900s when
                   wait_for_boundary). Positive = caller-set expiry window.
                   This is arm expiry, separate from the idle ceiling. A stargate
                   idle-drain ceiling extends a busy deadline and does not
                   self-preempt. Still busy at the ceiling waits until active-work
                   is idle. GIW keeps
                   an alert-only ceiling. drain_begun is the GIW drain epoch
                   (false for stargate, which has no epoch).
        caller_dispatch_id: cursor-sdk dispatch id for self-holder busy-skip drain
                   (defaults to CURSOR_SDK_DISPATCH_ID env when set). When the sole
                   busy holder matches, sync_restart mints restart_intent_id and defers
                   until the caller exits. agent_bus also mints restart_intent_id when
                   other holders are still busy (durable idle-wait); it does not
                   return state=busy with no intent.
        caller_thread_id: agent-bus thread for force-gate notices (defaults to
                   ULG_DISPATCH_THREAD_ID env when set).
        intent_id: full id, unique ≥8-char prefix, or omit when service= targets
                   the live row (cancel_restart_intent / restart_intent_status)

        Actions:
          status        (no service needed) — running/stopped for all services
          health        (service)           — health detail for one service
          start         (service)           — start a stopped service
          stop          (service)           — stop a running service
          restart       (service)           — stop then start. Host processes only;
                                             for mcp this is aliased to sync_restart
                                             (plain restart would reuse baked /app
                                             without loading services/mcp-server edits).
          sync_restart  (service)           — deploy local code edits. gateway
                                             uses bind-mounts (restart only); mcp
                                             runs scripts/sync-and-restart-mcp.sh
                                             (docker cp sync + restart, no rebuild);
                                             host procs just restart. After mcp sync,
                                             GET /health includes source_synced_at
                                             and deploy_mode (image_only vs source_synced).
          rebuild       (service)           — full --no-cache rebuild. Forbidden
                                             for gateway/mcp via this tool — use
                                             sync_restart. Ops-only via TUI for
                                             pip/Dockerfile changes (--no-cache).
          wait_healthy  (service, timeout?) — block until RUNNING or timeout
          busy_status   (service?)          — per-service busy read model.
                                             service= : one probe, compact
                                             {busy, as_of, source, scope, epoch,
                                             determination, restart_would_defer,
                                             holder, lane, restart_intent,
                                             restart_window} — no active_work.
                                             Use for the dispatch-kernel gate.
                                             Omit service= for the full fleet
                                             payload: per service {busy,
                                             restart_would_defer, active_work,
                                             active_work_summary, restart_intent,
                                             restart_window} plus restart_windows
                                             {open: [...]} and process
                                             {manage_inflight, activities}.
                                             active_work_summary is a
                                             one-line holder description (prefer it
                                             when diagnosing busy=true — e.g. cursor-sdk
                                             dispatch id + model + subject).
                                             For cdp_ask, busy=true means any in-flight
                                             project-ask (restart drain) — NOT lane-full.
                                             Admission uses active_work.{free_slots,
                                             at_soft_limit, at_hard_limit}. Those
                                             ceilings are advisory stream telemetry
                                             (cdp_ask.lane_admission); Cowork does
                                             not cap sessions at that count.
                                             Friction a:25814 is the live CSE
                                             count axis, not this ceiling.
                                             restart_intent is null when
                                             no live non-terminal intent exists
                                             (non-null means a restart is pending);
                                             otherwise {restart_intent_id, status,
                                             drain_epoch, deadline_ceiling_at,
                                             deadline_semantics, deadline_at,
                                             elapsed_s, service, action, reason,
                                             status_reason, status_changed_at,
                                             transitions, live}. reason is the
                                             arm reason. status_reason is the
                                             latest transition or waiting note.
                                             transitions is [{status, reason, at}].
                                             restart_intent_last is the newest
                                             terminal intent for that service
                                             within 30 minutes, or null. Its
                                             status is projected, not the store
                                             word: completed and force_requested
                                             → fired; failed,
                                             activation_unverified, and
                                             cancelled project as
                                             fired_unverified when kill
                                             evidence is present
                                             (kill_boundary_at and
                                             drained_restarting or
                                             verifying_activation in
                                             transitions[:-1]); otherwise
                                             failed stays failed,
                                             activation_unverified stays
                                             failed, and cancelled stays
                                             cancelled. timeout → expired.
                                             A cancelled row whose reason code
                                             is ttl_expired projects as expired
                                             (constant
                                             TERMINAL_STATUS_PROJECTION).
                                             executed is true for fired and
                                             fired_unverified, and false
                                             otherwise.
                                             Fields: intent_id, status, reason
                                             (code, optional ':' detail). A
                                             fired row is
                                             lifecycle_completed:<drained reason>
                                             and, when the lifecycle returned
                                             text, '; <message>' after that.
                                             armed_at,
                                             terminal_at, drain_begun.
                                             Live restart_intent never carries
                                             a terminal row. deadline_semantics:
                                             GIW is
                                             an alert-only ceiling — NOT scheduled
                                             fire. Stargate idle-drain ceiling — a
                                             busy deadline extends and does not
                                             self-preempt. Still busy at this instant
                                             waits until active-work is idle.
                                             drain_begun is the GIW drain epoch.
          restart_intent_status (intent_id | service) — one-call read of a
                                             restart intent. service= prefers the
                                             live intent and otherwise the newest
                                             intent for that service (live false
                                             when that row is terminal). Same
                                             projection as busy_status.restart_intent;
                                             no mutation.
                                             restart_window is null when no operator
                                             restart window covers the service;
                                             otherwise {window_id, scope, service_set,
                                             state, opened_at, deadline_at,
                                             retry_after_s, elapsed_s}. Reads the
                                             drain probes WITHOUT acquiring any
                                             restart slot — safe to poll live.
          list_restart_intents (service?) — read-only list of pending intents
                                             with id, service, status, armed_at,
                                             expires_at, ttl_remaining_s, expired,
                                             wait_for_boundary, drain_epoch,
                                             caller_agent, plus newest terminal per
                                             service. No mutation.
          cancel_restart_intent (intent_id | unique ≥8-char prefix | service) —
                                             idempotent retract: release-then-cancel
                                             with drain-state recovery when the worker
                                             already released. Refused after
                                             drained_restarting. Force remains a
                                             separate affordance.
          whoami        (no service needed) — read-only identity for the manage API
                                             process that answered: {pid,
                                             code_version, process_start_time}.
                                             code_version is what this process booted
                                             with (deploy_identity.code_version eager
                                             seal). process_start_time is ISO UTC.
                                             Lets a caller attribute which controller
                                             answered without ss/procfs on the same host.
          recycle_giw   (no service/action) — drain-gated GIW recycle; escalates to
                                             force only after occupant progress idles.
                                             Hard-scoped to git_integration_worker.
                                             Prefer the life-surface ``recycle_giw``
                                             tool; this action exists for code seats.

        Services: gateway, stargate, rag, cloud_proxy, mcp, event_service,
                  cortex_api, agent_bus, email_bridge, git_integration_worker

        Drain gate: stop/restart/sync_restart are deferred when the target has
        in-flight work (e.g. a running async pipeline on stargate, an integrate
        on git_integration_worker). A deferral returns
        {"status":"deferred","state","service","reason","retry_after_s",
        "active_work","active_work_summary"} where state ∈ {busy, in_progress,
        probe_error, draining}. Prefer active_work_summary for a one-line holder
        identity; dig into active_work only when you need structure. Deferred
        active_work omits the cse_holders row list and carries cse_holder_count
        instead (the rows are occupancy, not the drain decision). Honor
        retry_after_s and retry, or pass force=true with force_reason to preempt
        in-flight work while Gate 1 is busy.
        Self-holder busy-skip: when caller_dispatch_id matches the sole write-lease
        holder, or the sole restart-gate CDP execution on mcp, sync_restart returns
        state=draining with restart_intent_id (fires after that holder exits)
        instead of state=busy without an intent. Force still refuses cdp_ask_live.
        agent_bus sync_restart does the same whenever the census is still busy
        after dropping caller_job_id, so a land can exit with restart_intent_id
        while other lane-B work drains.

        Self-restart (mcp): sync_restart/rebuild returns status=ok immediately
        (manage.sock defers container stop to a background task). The triggering
        call should not hang or die with transport error. During the ~30s restart
        window other calls may get -32099 with data.reason="server_restarting"
        and Retry-After: 30 — retry or use wait_healthy(service="mcp").
        «verb-orientation:manage»
        Depth: `agent_skill:landed-not-live`.
        cursor_only (fs, not on the Customize loader):
        - `service-lifecycle` — fs(sandbox="workspaces", op="read", path="universal-llm-gateway/.cursor/skills/service-lifecycle/SKILL.md")
        - `ulg-architecture` — fs(sandbox="workspaces", op="read", path="universal-llm-gateway/.cursor/skills/ulg-architecture/SKILL.md")
        - `pre-deploy-gate-discipline` — fs(sandbox="workspaces", op="read", path="universal-llm-gateway/.cursor/skills/pre-deploy-gate-discipline/SKILL.md")
        - `mcp-surface-change` — fs(sandbox="workspaces", op="read", path="universal-llm-gateway/.cursor/skills/mcp-surface-change/SKILL.md")
        «/verb-orientation:manage»
        """
        effective_caller = (
            caller_dispatch_id or os.environ.get("CURSOR_SDK_DISPATCH_ID", "")
        ).strip()
        effective_thread = (
            caller_thread_id or os.environ.get("ULG_DISPATCH_THREAD_ID", "")
        ).strip()
        if effective_caller and _conductor_descended_manage_refused(
            effective_caller, action, force=bool(force)
        ):
            from implement_admission.conductor_descent import refusal_body

            return refusal_body()

        if action == "rebuild" and service in {"gateway", "mcp"}:
            heavy = (
                " (recompiles vLLM CUDA kernels from source, 60-90 minutes)"
                if service == "gateway"
                else ""
            )
            return {
                "error": (
                    f"rebuild is forbidden for '{service}'. "
                    f"Use manage(action='sync_restart', service='{service}') "
                    "to deploy code changes — that path docker-cp-syncs source "
                    "into the container and restarts (~seconds for mcp, instant "
                    "for gateway via bind mount). "
                    f"A 'rebuild' here would do a full --no-cache build{heavy}, "
                    "which is ops-only via TUI: ./manage → Services → Rebuild "
                    "MCP Image, and only valid when the inference engine, pip "
                    "dependencies, or the Dockerfile itself change."
                )
            }

        if action not in _VALID_ACTIONS:
            return {
                "error": (
                    f"Unknown action: '{action}'. "
                    f"Valid: {', '.join(sorted(_VALID_ACTIONS))}"
                )
            }

        t0 = monotonic_now()
        event_params: dict[str, str | float] = {"action": action}
        if service:
            event_params["service"] = service
        record("mcp.manage.service.called", **event_params)

        params: dict[str, Any] = {}
        if service:
            params["service"] = service
        if action == "wait_healthy":
            params["timeout"] = timeout
        if (
            service == "git_integration_worker"
            and force
            and action in _GIW_LIFECYCLE_FORCE_ACTIONS
        ):
            return _refuse_giw_force()
        if force and action in _GIW_LIFECYCLE_FORCE_ACTIONS:
            params["force"] = True
        force_reason_text = (force_reason or "").strip()
        if force_reason_text:
            params["force_reason"] = force_reason_text
        reason_text = (reason or "").strip()
        if reason_text:
            params["reason"] = reason_text
        if service == "mcp" and action in {
            "stop",
            "restart",
            "sync_restart",
            "rebuild",
        }:
            params["self_call_counted"] = True
        if (
            service == "git_integration_worker"
            and action in _GIW_LIFECYCLE_FORCE_ACTIONS
        ):
            params["park_live"] = bool(park_live)
            params["wait_for_boundary"] = bool(wait_for_boundary)
            if float(intent_ttl_s or 0.0) > 0.0:
                params["intent_ttl_s"] = float(intent_ttl_s)
        if effective_caller and action in _ATTRIBUTED_LIFECYCLE_ACTIONS:
            params["caller_dispatch_id"] = effective_caller
        if effective_thread and action in _ATTRIBUTED_LIFECYCLE_ACTIONS:
            params["caller_thread_id"] = effective_thread
        if action == "cancel_restart_intent":
            if intent_id:
                params["intent_id"] = intent_id
            if service:
                params["service"] = service
        if action == "list_restart_intents" and service:
            params["service"] = service
        if action == "restart_intent_status":
            if intent_id:
                params["intent_id"] = intent_id
            if service:
                params["service"] = service
        # Long-running actions hold the connection open until done; extend socket timeout.
        sock_timeout = (
            timeout + _WAIT_HEALTHY_BUFFER
            if action
            in {
                "wait_healthy",
                "start",
                "restart",
                "sync_restart",
                "rebuild",
            }
            else _DEFAULT_TIMEOUT
        )
        if action == "cancel_restart_intent":
            sock_timeout = 10.0

        raw = _call_manage(
            {"jsonrpc": "2.0", "method": action, "params": params, "id": 1},
            timeout=sock_timeout,
        )
        timed_out = bool(raw.get("_timeout"))
        result = _extract_result(raw)
        if (
            timed_out
            and action in {"start", "restart", "sync_restart", "rebuild"}
            and service
        ):
            result = _lifecycle_timeout_result(action, service, timeout)

        duration = monotonic_now() - t0
        if "error" in result:
            record(
                "mcp.manage.service.failed",
                action=action,
                service=service,
                error=result["error"],
                duration_s=round(duration, 3),
            )
        else:
            record(
                "mcp.manage.service.completed",
                action=action,
                service=service,
                duration_s=round(duration, 3),
            )

        note_mcp_pending_intent(action, service, result, intent_id=intent_id)
        return result
