"""Cursor SDK dispatch route — admits dispatches via cursor-sdk-bridge.

In-memory idempotency registry state is lost on worker restart (Phase 1 scope).
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from pathlib import Path
from threading import Event as _ThreadEvent
from threading import Thread
from typing import Any

import httpx
from claude_bundles.conductor_stop import is_exit_persist_stop
from fastapi import APIRouter, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from implement_admission.closeout_helpers import cortex_files_root
from implement_admission.normalize import _files_from_packet
from universal_logging import get_logger
from universal_protocol import error_envelope
from universal_protocol.errors import ProtocolError

from services.git_integration_worker.admission import (
    Draining503,
    WorkAdmissionController,
)
from services.git_integration_worker.config import WorkerConfig, load_config
from services.git_integration_worker.cursor_bus import CursorBusClient
from services.git_integration_worker.cursor_dispatch_ledger import (
    CursorDispatchLedger,
    DispatchConflict,
    PromotedDispatch,
    RemintCapExceeded,
    ResumeBehindCaller,
    SourceRefConflict,
    WorkerThreadOccupied,
    WriteLeaseHeld,
    resolve_conductor_summoning_thread_id,
)
from services.git_integration_worker.cursor_home import (
    CursorHomeConfigError,
    CursorVenvConfigError,
    dispatch_home_path,
    operator_real_home,
    prune_stale_dispatch_homes,  # noqa: F401 — route_mod monkeypatch surface
    resolve_repo_venv,
    sanitize_read_only_dispatch_home,
    setup_cursor_dispatch_home,
    validate_repo_venv,
)
from services.git_integration_worker.cursor_models import (
    build_model_selection,
    resolve_cursor,
)
from services.git_integration_worker.cursor_sdk_association import (
    build_dispatch_association_fields,
)
from services.git_integration_worker.cursor_sdk_await_reply_gate import (
    ResumeAlreadyAdmitted,
)
from services.git_integration_worker.cursor_sdk_bridge_launch import (
    launch_sdk_bridge,
)
from services.git_integration_worker.cursor_sdk_bridge_read_idle import (
    BRIDGE_READ_IDLE_MARGIN_S,
    touch_bridge_read_deadline,
)
from services.git_integration_worker.cursor_sdk_bridge_stderr import (
    bridge_exit_snapshot,
    start_bridge_stderr_drain,
    stop_bridge_stderr_drain,
)
from services.git_integration_worker.cursor_sdk_capture_binding import (
    CaptureBinding,
    binding_for_dispatch,
)
from services.git_integration_worker.cursor_sdk_closeout import (
    SdkRunOutcome,
    capture_wt_baseline_with_hashes,
    count_tool_calls,
    degraded_implement_reason,
    degraded_reasons_from_exception,
    empty_assistant_turn_reason,
    empty_output_degraded_reason,
    format_delivery_fallback_body,
    merge_degraded_reasons,
    prepare_closeout_delivery_async,
    provider_error_class,
    provider_error_reason,
    read_post_wait_snapshot,
    resolve_completion_outcome,
    resolve_run_outcome_label,
    stream_only_effect_deviations,
)
from services.git_integration_worker.cursor_sdk_closeout.bridge_caller_error import (
    bridge_failure_delivery_from_forensics,
)
from services.git_integration_worker.cursor_sdk_closeout.conductor_hop import (
    merge_conductor_closeout_hop_authority,
)
from services.git_integration_worker.cursor_sdk_closeout.park_finalize import (
    finalize_discarded,
    finalize_parked,
)
from services.git_integration_worker.cursor_sdk_closeout_subject import (
    build_sdk_closeout_subject,
)
from services.git_integration_worker.cursor_sdk_closeout_trigger import (
    build_closeout_idempotency_key,
    emit_implement_closeout_trigger,
    extract_turn_number,
    normalize_closeout_source_ref,
)
from services.git_integration_worker.cursor_sdk_concurrency_posture import (
    b_worktree_materialized,
    derive_concurrency_posture,
    lane_b_worktree_missing,
    lease_is_isolated_worktree,
    write_lease_slot_limit,
)
from services.git_integration_worker.cursor_sdk_conductor_park_gate import (
    ConductorMissionParked,
)
from services.git_integration_worker.cursor_sdk_conductor_skill_trim import (
    trim_conductor_skill_catalog,
)
from services.git_integration_worker.cursor_sdk_context import (
    CursorSdkParityError,
    build_agent_options,
    resolve_cursor_api_key,
    validate_dispatch_context,
)
from services.git_integration_worker.cursor_sdk_deliverable_truth import (
    residual_deliverable_applies,
    residual_deliverable_reason,
)
from services.git_integration_worker.cursor_sdk_deliverables import (
    sidecar_workspaces_ref,
    write_repo_sidecar,
)
from services.git_integration_worker.cursor_sdk_deliverables_expected import (
    compute_deliverables_expected,
)
from services.git_integration_worker.cursor_sdk_dispatch_context import (
    SdkDispatchContext,
)
from services.git_integration_worker.cursor_sdk_events import (
    emit_sdk_closeout_reconciled,
    emit_sdk_lane_b_admit_bound,
    emit_sdk_lane_b_mint_rolled_back,
    emit_sdk_lane_b_minted,
    emit_sdk_lane_b_worktree_missing_observed,
    emit_sdk_lane_selected,
    emit_sdk_restart_bridge_reap_failed,  # noqa: F401 — route_mod monkeypatch surface
    emit_sdk_skills_mounted,
    emit_sdk_skills_tier_prune_overrides,
    emit_sdk_worker_completed,
    emit_sdk_worker_delivery_failed,
    emit_sdk_worker_failed,
    emit_sdk_worker_orphaned,
    emit_sdk_worker_progress,
    emit_sdk_worker_queued,
    emit_sdk_worker_resumed,
    emit_sdk_worker_timeout,
    emit_sdk_worker_unclassified_terminal,
    emit_write_lease_acquired,
    emit_write_lease_promoted,
    emit_write_lease_queue_stalled,
    emit_write_lease_released,
    terminal_emitted,
)
from services.git_integration_worker.cursor_sdk_feature_probe import (
    LOCAL_BRIDGE_PATH_LABEL,
    git_probe_degraded_reasons,
    probe_run_git_info,
)
from services.git_integration_worker.cursor_sdk_gate import (
    SdkSlotAcquireStallError,
    acquire_sdk_dispatch_slot,
    sdk_dispatch_gate_stats,
    sdk_dispatch_lane,
)
from services.git_integration_worker.cursor_sdk_implement_gate import (
    implement_gate_bypass_deviations,
)
from services.git_integration_worker.cursor_sdk_key_entitlement import (
    is_not_entitled,
    note_plan_required,
)
from services.git_integration_worker.cursor_sdk_lane_branch import associate_lane_branch
from services.git_integration_worker.cursor_sdk_lane_refresh import StaleLaneError
from services.git_integration_worker.cursor_sdk_lane_regime import lane_b_regime_active
from services.git_integration_worker.cursor_sdk_lane_select import (
    LaneScopeRefused,
    lane_selection_predicate,
    select_lane,
    wire_lane_explicit,
)
from services.git_integration_worker.cursor_sdk_ledger_hop import (
    hop_fields_from_record_json,
)
from services.git_integration_worker.cursor_sdk_manifest import (
    build_effects_manifest,
    classify_mcp_capture_branch,
    merge_artifact_paths,
    merge_stream_tool_calls,
)
from services.git_integration_worker.cursor_sdk_nest_depth import (
    NestDepthExceeded,
    NestParentNotLive,
)
from services.git_integration_worker.cursor_sdk_orphan import (
    abort_orphaned_bridge,
    clear_dispatch_orphan_state,
    is_dispatch_orphaned,
    mark_dispatch_orphaned,
    reap_orphan_bridge_os,  # noqa: F401 — route_mod monkeypatch surface
    register_active_client,
)
from services.git_integration_worker.cursor_sdk_packet import (
    extract_packet_kind_from_packet,
    extract_source_ref_from_packet,
    extract_summon_mode_from_packet,
    extract_summoning_thread_id_from_packet,
    extract_work_key_from_packet,
    infer_contract_from_text,
    resolve_prompt_preamble,
    sdk_contract_or_missing,
)
from services.git_integration_worker.cursor_sdk_park import (
    queue_stall_lease_keys,
    reclaim_orphan_holder,
    release_or_restore_for_child,
    release_or_restore_for_child_sync,
    transfer_capacity_after_park,
)
from services.git_integration_worker.cursor_sdk_park_for_restart import park_mark
from services.git_integration_worker.cursor_sdk_park_http import (
    park_for_restart as _park_for_restart,
)
from services.git_integration_worker.cursor_sdk_park_http import (
    park_one_dispatch,
)
from services.git_integration_worker.cursor_sdk_residual_deliverable_capture import (
    extract_instructed_paths,
    first_landed_fs_uri,
    fs_write_landed,
    residual_deliverable_present,
)
from services.git_integration_worker.cursor_sdk_restart_orphan import (
    emit_restart_survivor_terminal,
    load_ledger_row,
    salvage_restart_survivor_worktree,
)
from services.git_integration_worker.cursor_sdk_resume import (
    ResumeMcpHandshakeError,
    build_run_model_readback_fields,
    closeout_qualifies_for_resume_retain,
    emit_run_model_readback_mismatch_event,
    format_park_resume_failure_message,
    load_resume_run_context,
    merge_model_readback_into_closeout_body,
    model_readback_from_record,
    persist_resume_retain,
    persist_run_progress,
    persist_timeout_retain,
    reject_resume_if_ineligible,
    resume_no_toolcall_budget_s,
    run_progress_fields,
    sdk_agent_id_from_agent,
    start_or_resume_agent,
)
from services.git_integration_worker.cursor_sdk_satellite_workspace import (
    CursorWorkspaceError,
    recorded_workspace,
    refuse_parent_workspace_mismatch,
    resolve_dispatch_source_repo,
)
from services.git_integration_worker.cursor_sdk_skills_mount import (
    stage_dispatch_skills,
)
from services.git_integration_worker.cursor_sdk_steer_inject_http import (
    inject_one_dispatch,
)
from services.git_integration_worker.cursor_sdk_store_locus import (
    load_parent_row,
    record_resolved_store_roots,
    resolve_sdk_store_dir,
    resolve_store_bearing_dispatch_id,
)
from services.git_integration_worker.cursor_sdk_stream_capture import (
    StreamCapture,
    finalize_request_id_capture,
    observe_run_stream,
    request_id_from_sdk_error,
    stream_capture_forensics_fields,
)
from services.git_integration_worker.cursor_sdk_subagent_capture import (
    merge_stream_subagent_calls,
)
from services.git_integration_worker.cursor_sdk_substrate_tools import (
    SubstrateDispatchContext,
)
from services.git_integration_worker.cursor_sdk_supersede import (
    register_live_run,
    unregister_live_run,
)
from services.git_integration_worker.cursor_sdk_transcript import resolve_run_body
from services.git_integration_worker.cursor_sdk_usage_extract import (
    capture_local_get_usage,
    finalize_dispatch_usage,
    persist_dispatch_usage,
)
from services.git_integration_worker.cursor_sdk_workspace import (
    resolve_promoted_workspace,
)
from services.git_integration_worker.cursor_sdk_worktree import (
    NestParentNotFoundError,
    WorktreeMintError,
    collapse_doubled_worktree_root,
    lookup_parent_lease_key,
    maybe_prune_worktree_on_terminal,
    reap_orphan_worktrees,
    resolve_admit_binding,
)
from services.git_integration_worker.cursor_sdk_worktree_prune import (
    rollback_dispatch_worktree,
)
from services.git_integration_worker.cursor_sdk_worktree_registry import (
    lookup_dispatch_worktree,
    lookup_lane_worktree,
)
from services.git_integration_worker.git_worker_lifecycle_events import (
    FailureLayer,
    build_dispatch_error_envelope,
    emit_git_worker_dispatch_rejected,
    log_dispatch_rejection,
    resolve_envelope_request_id,
)
from services.git_integration_worker.models.cursor_api import (
    BranchDischargeRequest,
    CursorDispatchRequest,
    CursorDispatchResponse,
    CursorDispatchResult,
    InjectDispatchRequest,
    LaneWorktreeReleaseRequest,
    ParkDispatchRequest,
    ParkForRestartRequest,
)
from services.git_integration_worker.relay.terminal_post_outcome import (
    terminal_post_retryable,
)
from services.git_integration_worker.routes.cursor_sdk_startup_reconcile import (
    startup_ledger_reconcile,  # noqa: F401 — re-exported public surface
)

logger = get_logger(__name__)

# Item 7 (list_runs cwd): killed — zero ULG call sites under grep (sdk019).

router = APIRouter(prefix="/api/v1/cursor", tags=["cursor-sdk"])

_CONFIG: WorkerConfig = load_config()
_SDK_TIMEOUT_S = float(os.environ.get("CURSOR_SDK_TIMEOUT", "1800"))
_SDK_TIMEOUT_BUFFER_S = 120.0
_JUDGMENT_IDLE_BUDGET_S = float(
    os.environ.get("CURSOR_SDK_JUDGMENT_IDLE_BUDGET_S", "1800")
)
_JUDGMENT_IDLE_CONTRACTS = frozenset({"none", "consult", "conductor"})


def _outer_idle_budget_s(*, contract: str) -> float:
    """Idle-since-progress budget; judgment contracts floor at env budget."""
    base = _SDK_TIMEOUT_S + _SDK_TIMEOUT_BUFFER_S
    if contract.lower() in _JUDGMENT_IDLE_CONTRACTS:
        return max(base, _JUDGMENT_IDLE_BUDGET_S)
    return base


# Bounded slice for the idle-since-progress outer wait loop. Overshoot on
# timeout fire is at most one slice; ~60 wakeups per 30-min idle window.
_SDK_IDLE_WAIT_SLICE_S = 30.0


def _sdk_client_read_timeout() -> float | None:
    """Bridge HTTP read deadline (friction 23057).

    The SDK's default stream read timeout is 600s (`cursor_sdk._connect.
    DEFAULT_STREAM_TIMEOUT_SECONDS`); only bytes on the bridge response
    stream reset it, so a healthy-but-quiet tool leg (e.g. a long remote
    Playwright/upload step) trips ReadTimeout at last_byte+600s while the
    30s heartbeat keeps reporting progress — heartbeat and read deadline
    are on different clocks.

    Default: outer idle budget + 60s margin (NOT None). The outer
    idle-since-successful-toolcall watchdog governs every healthy run
    first, so this deadline never fires on a live dispatch; its sole job
    is to unblock an orphaned sync worker thread after the async side has
    already timed out. That unblock matters: the worker thread's
    ``finally`` is what releases the capacity slot (gate limit=1) and
    closes the bridge — a truly unbounded read against a wedged-but-
    connected bridge would hold the slot forever and brick the dispatch
    lane. Outer idle budget < read idle is preserved by the +60 margin.
    Set CURSOR_SDK_CLIENT_READ_TIMEOUT to override (<=0 for unbounded — not
    recommended). ``touch_bridge_read_deadline`` re-arms from each completed
    tool call so the read clock tracks progress, not wall-from-start.
    """
    raw = os.environ.get("CURSOR_SDK_CLIENT_READ_TIMEOUT", "").strip()
    if not raw:
        return _SDK_TIMEOUT_S + _SDK_TIMEOUT_BUFFER_S + BRIDGE_READ_IDLE_MARGIN_S
    value = float(raw)
    return value if value > 0 else None


# Finite everywhere: connect/write/pool keep genuinely-dead bridges failing
# fast; read sits just above the outer idle watchdog so it only fires to
# unblock an orphaned worker thread (see friction 23057 / _sdk_client_read_timeout).
_SDK_CLIENT_TIMEOUT = httpx.Timeout(
    connect=30.0,
    read=_sdk_client_read_timeout(),
    write=120.0,
    pool=60.0,
)
_SDK_HEARTBEAT_S = float(os.environ.get("CURSOR_SDK_HEARTBEAT", "30"))
# Default magnitude outer idle budget + 60s — a threshold, not a wall-from-
# start clock. Stale reap ages on ledger heartbeat liveness
# (``cursor_sdk_park._heartbeat_stale``: ``last_heartbeat_at`` or else
# ``started_at``), independent of tool-call idle state. Heartbeats fire
# every ``_SDK_HEARTBEAT_S`` regardless of successful tool calls, so a
# healthy long run keeps the lease; outer idle timeout and stale lease
# remain complementary (bridge-idle vs heartbeat-dead).
_STALE_LEASE_S = float(
    os.environ.get(
        "CURSOR_STALE_LEASE_S",
        str(_SDK_TIMEOUT_S + _SDK_TIMEOUT_BUFFER_S + 60.0),
    )
)
_STALE_SWEEP_S = float(os.environ.get("CURSOR_STALE_SWEEP_S", "30"))
_BRIDGE_SWEEP_S = float(os.environ.get("CURSOR_BRIDGE_SWEEP_S", "900"))
# Reap horizon for a holder that took the write lease and never armed (no
# heartbeat row at all). Must stay above
# cursor_sdk_bridge_launch._SDK_LAUNCH_TIMEOUT_S or the sweeper races a bridge
# that is still legitimately launching.
_SDK_ARM_TIMEOUT_S = float(os.environ.get("CURSOR_SDK_ARM_TIMEOUT", "300"))
_DEAD_RUN_GRACE_S = float(
    os.environ.get("CURSOR_DEAD_RUN_GRACE_S", str(2.0 * _SDK_HEARTBEAT_S))
)
# Retry-After hint (seconds) on the 503 returned while draining.
_DRAIN_RETRY_AFTER_S = int(os.environ.get("GIT_WORKER_DRAIN_RETRY_AFTER", "5"))
# Backoff between retryable closeout bus.reply attempts (after initial post).
_CLOSEOUT_BUS_REPLY_BACKOFF_S = (2.0, 5.0)

# Deadline for taking the FIFO capacity slot inside a gated dispatch. Reaching
# _run_sdk_dispatch_gated means the ledger already named this dispatch the write
# lease holder, and the nest-park path transfers capacity before the gated run,
# so a correct system acquires in ~0s. A longer wait is ledger/gate split-brain
# and must fail loudly: this await sits upstream of the outer watchdog, so an
# unbounded one is invisible to every timeout and every reap.
_SDK_SLOT_ACQUIRE_TIMEOUT_S = float(
    os.environ.get("CURSOR_SDK_SLOT_ACQUIRE_TIMEOUT", "300")
)


def _config(request: Request) -> WorkerConfig:
    return getattr(request.app.state, "worker_config", _CONFIG)


def _mark_lane_b_abandon_disposition(*, dispatch_id: str, source_repo: Path) -> None:
    """Mark the lane abandoned unless an open conductor mission still owns it.

    Failed terminals (timeout, crash, refused or undelivered closeout) reach
    here from ``_mark_terminal_and_promote`` after ``mark_terminal``, so the
    closing row is already ``failed``. ``lane_retention_reason`` is the same
    predicate settlement uses: a crash with no stop token, or a nested limb
    on the conductor's lane, skips the marker ``gc_merged_dispatch_branches``
    deletes on. A ledger that cannot be read returns None and the mark
    proceeds, as settlement does. A limb's own lane branch is not the
    ancestor's and is still marked.
    """
    from services.git_integration_worker.cursor_sdk_closeout.conductor_lane_retention import (
        lane_retention_reason,
    )
    from services.git_integration_worker.cursor_sdk_lane_b_disposition import (
        branch_name_for_lane,
        mark_lane_b_disposition_for_dispatch,
    )
    from services.git_integration_worker.cursor_sdk_worktree_registry import (
        lookup_dispatch_worktree,
    )

    record = lookup_dispatch_worktree(dispatch_id=dispatch_id)
    branch_name = (
        record.branch_name if record is not None else branch_name_for_lane(dispatch_id)
    )
    try:
        retained = lane_retention_reason(
            dispatch_id=dispatch_id,
            branch_name=branch_name,
        )
    except Exception as exc:  # noqa: BLE001 — terminal path must not die here
        logger.warning(
            "lane_b abandon retention check failed dispatch_id=%s: %s",
            dispatch_id,
            exc,
        )
        retained = None
    if retained:
        logger.info(
            "lane_b abandon skipped; branch retained for open conductor mission "
            "branch=%s dispatch_id=%s reason=%s",
            branch_name,
            dispatch_id,
            retained,
        )
        return
    mark_lane_b_disposition_for_dispatch(
        dispatch_id=dispatch_id,
        source_repo=source_repo,
        reason="abandoned",
    )


def _controller(request: Request) -> WorkAdmissionController:
    controller = getattr(request.app.state, "admission_controller", None)
    if controller is None:
        # Lifespan didn't run (some test transports skip it); construct a lazy
        # controller bound to the ledger singleton so the route still functions.
        controller = WorkAdmissionController(
            ledger=CursorDispatchLedger.instance(),
            worker_id="lazy",
            pid=0,
            worker_started_at="lazy",
        )
        request.app.state.admission_controller = controller
    return controller


_DRAIN_REFUSAL_FIX_HINT = (
    "Refused, not queued: nothing will run for this dispatch_id "
    "(no live ledger row, park or intent). Safe to resubmit after "
    "retry_after_s; do not cancel the refused id."
)

_HOLDERS_CAP = 5


def _drain_refusal_holder_snapshot(
    controller: WorkAdmissionController,
) -> dict[str, object]:
    """In-memory drain holder projection for a refusal 503 (no I/O)."""
    state = controller.drain_state()
    started_mono = state.get("drain_started_monotonic")
    elapsed: float | None = None
    if started_mono is not None:
        elapsed = round(time.monotonic() - float(started_mono), 3)
    holders: list[dict[str, str]] = []
    for op in (state.get("active_ops") or [])[:_HOLDERS_CAP]:
        if not isinstance(op, dict):
            continue
        op_id = op.get("op_id") or op.get("dispatch_id")
        if not op_id:
            continue
        entry: dict[str, str] = {
            "kind": str(op.get("kind") or "unknown"),
            "id": str(op_id),
        }
        route = op.get("route")
        if route:
            entry["route"] = str(route)
        holders.append(entry)
    active_count = int(state.get("active_count") or len(holders))
    return {
        "drain_intent_id": state.get("intent_id"),
        "drain_started_at": state.get("drain_started_at"),
        "drain_elapsed_s": elapsed,
        "holders": holders,
        "holder_count": active_count,
    }


def _draining_response(
    exc: Draining503,
    *,
    controller: WorkAdmissionController,
    dispatch_id: str | None = None,
    drain_epoch: int | None = None,
) -> JSONResponse:
    """503 envelope + ``Retry-After`` for a dispatch rejected by drain."""
    epoch = 0 if drain_epoch is None else int(drain_epoch)
    holder = _drain_refusal_holder_snapshot(controller)
    data: dict[str, object] = {
        "queued": False,
        "admitted": False,
        "reason_code": "giw_draining",
        "dispatch_id": dispatch_id,
        "drain_epoch": epoch,
        "retry_after_s": _DRAIN_RETRY_AFTER_S,
        "resubmit": "safe",
        "fix_hint": _DRAIN_REFUSAL_FIX_HINT,
        **holder,
    }
    return JSONResponse(
        status_code=503,
        content=error_envelope(
            code="GIT_WORKER_DRAINING",
            message=str(exc),
            source="gateway",
            retryable=True,
            data=data,
        ),
        headers={"Retry-After": str(_DRAIN_RETRY_AFTER_S)},
    )


def _caller_explicitly_set_read_only(req: CursorDispatchRequest) -> bool:
    """True when the caller supplied ``read_only`` (omission is not explicit)."""
    return "read_only" in req.model_fields_set


def _effective_read_only(req: CursorDispatchRequest, contract: str) -> bool:
    """Resolve lease-exempt read-only intent once after contract classification."""
    if _caller_explicitly_set_read_only(req):
        return req.read_only
    if contract == "implement":
        return False
    if contract in ("consult", "none"):
        return True
    return False


def _emit_enriched_queued(
    *,
    req: CursorDispatchRequest,
    cached: CursorDispatchResponse,
    source_repo_str: str,
    packet_text: str,
    lease_key: str,
) -> None:
    """Emit association + ``admitted_via`` on ``worker.queued`` for all admits."""
    association = build_dispatch_association_fields(req=req, packet_text=packet_text)
    emit_sdk_worker_queued(
        dispatch_id=cached.dispatch_id,
        thread_id=cached.thread_id,
        source_repo=source_repo_str,
        queue_position=cached.queue_position,
        holder_dispatch_id=cached.holder_dispatch_id,
        holder_thread_id=cached.holder_thread_id,
        holder_resolved_model=cached.holder_resolved_model,
        holder_subject_preview=cached.holder_subject_preview,
        resolved_model=cached.model_id,
        execution_id=req.execution_id,
        admitted_via=req.admitted_via,
        asked_by=association["asked_by"],
        purpose=association["purpose"],
        story_id=association["story_id"],
        topic=association["topic"],
        nest_under=association["nest_under"],
        packet_kind=association["packet_kind"],
        model_knobs_requested=_stamp_model_knobs_requested(
            cached.model_id, req.model_knobs
        ),
        queued_on=f"write_lease:{lease_key}",
        workspace_inherited_from=req.workspace_inherited_from,
    )


def _stamp_model_knobs_requested(
    model: str,
    overrides: Mapping[str, str] | None,
) -> dict[str, str] | None:
    """Stamp ``model_knobs_requested`` from emitted ``ModelSelection.params``.

    Uses the same ``build_model_selection`` path as the bridge — not
    ``effective_knobs`` recomputation (a:24299 recurrence / Opus 869974272bca).
    """
    config = resolve_cursor(model)
    selection = build_model_selection(config, overrides)
    stamped = {param.id: param.value for param in selection.params}
    return stamped or None


def _stamp_model_knobs_from_outcome(
    outcome: SdkRunOutcome,
    model: str,
    overrides: Mapping[str, str] | None,
) -> dict[str, str] | None:
    """Prefer knobs captured at bridge emit time; fall back to rebuild."""
    if outcome.model_knobs_emitted:
        return dict(outcome.model_knobs_emitted)
    return _stamp_model_knobs_requested(model, overrides)


def _outcome_stream_event_fields(outcome: SdkRunOutcome) -> dict[str, Any]:
    """Kwargs safe to spread into ``emit_sdk_worker_completed``.

    Reuses stream-forensics offset gating (omit interaction offsets unless
    measured) but drops raw ``provider_error`` — completed events take
    ``provider_error_class`` stamped separately (a:38390; 15459#3).
    """
    fields = stream_capture_forensics_fields(
        StreamCapture(
            tool_calls=(),
            provider_error=outcome.provider_error,
            provider_status=outcome.provider_status,
            first_output_s=outcome.first_output_s,
            last_output_s=outcome.last_output_s,
            first_toolcall_s=outcome.first_toolcall_s,
            measures_interaction_output_offsets=(
                outcome.measures_interaction_output_offsets
            ),
        )
    )
    # Classified at the emit call site; raw text is not a completed kwarg (a:38390).
    fields.pop("provider_error", None)
    return fields


_DISPATCH_ROUTE = "/api/v1/cursor/dispatch"


def dispatch_result_href(dispatch_id: str) -> str:
    """Root-relative href for ``GET {_DISPATCH_ROUTE}/{{dispatch_id}}``."""
    return f"{_DISPATCH_ROUTE}/{dispatch_id}"


_NEST_UNDER_DISPATCH_ID_HINT = (
    "nest_under must be the dispatch_id that team_dispatch returned for the "
    "parent (for example 97d53fe54ef3-71669093; inside a cursor-sdk seat it "
    "is $CURSOR_SDK_DISPATCH_ID), not the execution_id UUID."
)

_NEST_PARENT_NOT_FOUND_HINT = (
    "nest_under must name a dispatch_id already in the cursor-sdk ledger "
    "(or cse:<holder_id>). A missing parent is a caller error; do not retry."
)


def _is_canonical_uuid(value: str) -> bool:
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        return False
    return str(parsed) == value.lower()


def _dispatch_id_for_execution_id(execution_id: str) -> str | None:
    with CursorDispatchLedger.instance()._connect() as conn:
        rows = conn.execute(
            "SELECT dispatch_id FROM cursor_sdk_dispatches WHERE execution_id=? "
            "ORDER BY started_at DESC",
            (execution_id,),
        ).fetchall()
    if not rows:
        return None
    return str(rows[0]["dispatch_id"])


def _reject_nest_under_uuid_misconfiguration(
    req: CursorDispatchRequest,
) -> JSONResponse | None:
    """422 when ``nest_under`` is UUID-shaped but not a ledger dispatch_id."""
    nest_under = req.nest_under
    if not nest_under or not _is_canonical_uuid(nest_under):
        return None
    ledger = CursorDispatchLedger.instance()
    if ledger.dispatch_status_by_id(dispatch_id=nest_under) is not None:
        return None
    resolved = _dispatch_id_for_execution_id(nest_under)
    hint = _NEST_UNDER_DISPATCH_ID_HINT
    if resolved:
        hint = (
            f"{hint} For this execution_id use dispatch_id {resolved!r} in nest_under."
        )
    return _reject_pre_admission(
        req,
        worker_error_code="nest_under_not_dispatch_id",
        failure_layer="validation",
        http_status=422,
        detail_summary=(
            "nest_under is an execution_id UUID; pass the ledger dispatch_id"
        ),
        invalid_fields=["nest_under"],
        retryable=False,
        validation_stage="nest_under",
        extra_data={"fix_hint": hint},
    )


def _stamp_cursor_auth(
    env_data: dict[str, Any],
    forensics: dict[str, Any] | None,
    *texts: str,
) -> None:
    """Copy bridge-abort provenance onto the failure envelope and cache plan_required."""
    if not isinstance(forensics, dict):
        return
    auth = forensics.get("cursor_auth")
    if not isinstance(auth, str) or not auth.strip():
        return
    env_data["cursor_auth"] = auth
    note_plan_required(*texts, provenance=auth)


def _reject_pre_admission(
    req: CursorDispatchRequest,
    *,
    worker_error_code: str,
    failure_layer: FailureLayer,
    http_status: int,
    detail_summary: str,
    invalid_fields: list[str] | None = None,
    retryable: bool | None = None,
    validation_stage: str = "pre_admission",
    extra_data: dict[str, Any] | None = None,
) -> JSONResponse:
    envelope = build_dispatch_error_envelope(
        execution_id=req.execution_id,
        thread_id=req.thread_id,
        dispatch_id=req.dispatch_id,
        failure_layer=failure_layer,
        http_status=http_status,
        worker_error_code=worker_error_code,
        route=_DISPATCH_ROUTE,
        method="POST",
        detail_summary=detail_summary,
        invalid_fields=invalid_fields,
        retryable=retryable,
        validation_stage=validation_stage,
    )
    emit_git_worker_dispatch_rejected(envelope)
    log_dispatch_rejection(envelope)
    content_data = {**(extra_data or {}), "validation_stage": validation_stage}
    return JSONResponse(
        status_code=http_status,
        content=error_envelope(
            code=worker_error_code,
            message=detail_summary,
            source="gateway",
            retryable=retryable,
            data=content_data,
        ),
    )


_PACKET_SCHEME_PREFIXES = (
    "workspaces://",
    "workspaces:",
    "ws://",
    "ws:",
)


def _normalize_packet_rel(rel: str, source_repo: Path) -> str:
    """Strip a share scheme and a doubled ``basename(source_repo)/`` prefix.

    Materializers emit ``{basename(GIT_INTEGRATION_SOURCE_REPO)}/{rel}``
    (sometimes as ``workspaces://``). ``source_repo`` is already that root,
    so joining both misses the file and intake 422s
    ``CURSOR_PACKET_INVALID`` (friction a:36662).
    """
    text = rel.strip()
    lower = text.lower()
    if lower.startswith("packet:"):
        text = text[len("packet:") :].lstrip("/")
        lower = text.lower()
    for prefix in _PACKET_SCHEME_PREFIXES:
        if lower.startswith(prefix):
            text = text[len(prefix) :].lstrip("/")
            break
    repo_name = source_repo.name
    doubled = f"{repo_name}/"
    if repo_name and text.startswith(doubled):
        text = text[len(doubled) :]
    return text


def _read_packet_text(req: CursorDispatchRequest, source_repo: Path) -> str:
    if req.message:
        return req.message
    if req.packet_path is None:
        raise ValueError("dispatch requires either message or packet_path")
    raw = req.packet_path.strip()
    if raw.startswith("/") or ".." in Path(raw).parts:
        raise ValueError(f"packet_path must be workspaces-relative: {raw!r}")
    rel = _normalize_packet_rel(raw, source_repo)
    if not rel or rel.startswith("/") or ".." in Path(rel).parts:
        raise ValueError(f"packet_path must be workspaces-relative: {raw!r}")
    packet = (source_repo / rel).resolve()
    if not packet.is_relative_to(source_repo.resolve()):
        raise ValueError(f"packet_path escapes source_repo: {rel!r}")
    if not packet.is_file():
        raise ValueError(f"packet_path not found: {rel!r}")
    return packet.read_text(encoding="utf-8")


def _branch_debt_refusal(req: CursorDispatchRequest) -> str | None:
    """Last rung: refuse a Lane-B lane that ignored its aged debt past the horizon."""
    if wire_lane_explicit(req) != "B":
        return None
    from services.git_integration_worker.cursor_sdk_branch_debt_escalation import (
        debt_admit_refusal,
    )

    return debt_admit_refusal(req.thread_id)


def _conductor_pool_refusal(
    req: CursorDispatchRequest,
    *,
    contract: str,
    packet_text: str,
) -> str | None:
    """Refuse conductor-pool admit when the house card marks conductor blocked."""
    if not req.continuity_root_thread_id:
        return None
    from services.git_integration_worker.cursor_sdk_packet import (
        _CONDUCTOR_PACKET_MARKER_RE,
    )

    is_conductor = contract == "conductor" or (
        bool(packet_text)
        and _CONDUCTOR_PACKET_MARKER_RE.search(packet_text) is not None
    )
    if not is_conductor:
        return None
    from agent_bus_store.house_pools import conductor_pool_gate

    gate = conductor_pool_gate(req.continuity_root_thread_id)
    if gate.basis != "blocked":
        return None
    cell = "" if gate.pool_status is None else gate.pool_status
    return f"status:blocked · pool_blocked · {cell}"


def _lane_branch_standing(req: CursorDispatchRequest) -> dict[str, Any]:
    """Branch obligation plus the lane's open debt, for the admit response.

    Shown at the moment a seat decides to dispatch again, which is where the
    outstanding residue can still change the decision.
    """
    if wire_lane_explicit(req) != "B" or not req.thread_id:
        return {}
    from services.git_integration_worker.cursor_sdk_branch_debt import (
        open_debts_for_thread,
    )
    from services.git_integration_worker.cursor_sdk_worktree import lane_branch_name

    try:
        debts = open_debts_for_thread(req.thread_id)
    except Exception as exc:  # standing is advisory; never block admit on it
        logger.warning(
            "lane debt standing unavailable thread_id=%s: %s", req.thread_id, exc
        )
        return {"lane_branch": lane_branch_name(req.thread_id)}
    return {
        "lane_branch": lane_branch_name(req.thread_id),
        "lane_open_debts": len(debts),
        "lane_debt_branches": [debt.branch_name for debt in debts] or None,
    }


def _preview_lane_worktree_path(
    req: CursorDispatchRequest, cfg: WorkerConfig
) -> Path | None:
    if wire_lane_explicit(req) != "B" or not req.thread_id:
        return None
    from services.git_integration_worker.cursor_sdk_worktree import lane_worktree_dir

    return lane_worktree_dir(
        cfg.worktree_root, req.thread_id, source_repo=cfg.source_repo
    )


def _resolve_prompt(
    req: CursorDispatchRequest,
    source_repo: Path,
    *,
    lane_worktree: Path | None = None,
    ctx: SdkDispatchContext | None = None,
) -> str:
    packet_text = _read_packet_text(req, source_repo)
    inferred_contract = None if req.message else infer_contract_from_text(packet_text)
    lane = "B" if wire_lane_explicit(req) == "B" else None
    lane_branch = None
    if lane == "B" and req.thread_id:
        from services.git_integration_worker.cursor_sdk_worktree import (
            lane_branch_name,
        )

        lane_branch = lane_branch_name(req.thread_id)
    lane_worktree_str = str(lane_worktree.resolve()) if lane_worktree else None
    from reasoning_posture_contracts import resolve_delegation_tier

    handoff_contract = ctx.handoff_contract if ctx is not None else req.handoff_contract
    delegation_tier = resolve_delegation_tier(
        handoff_contract,
        model=req.model,
        nest_under=req.nest_under,
        lane=ctx.lane if ctx is not None else lane,
    )
    run_limits_line = None
    with CursorDispatchLedger.instance()._connect() as conn:
        row = conn.execute(
            "SELECT record_json FROM cursor_sdk_dispatches WHERE dispatch_id=?",
            (req.dispatch_id,),
        ).fetchone()
    if row is not None:
        from services.git_integration_worker.cursor_sdk_run_limits import (
            format_run_limits_preamble_line,
            read_run_limits,
        )

        resolved_limits = read_run_limits(str(row["record_json"] or ""))
        if resolved_limits is not None:
            run_limits_line = format_run_limits_preamble_line(resolved_limits)
    preamble = resolve_prompt_preamble(
        handoff_contract=req.handoff_contract,
        prompt_preamble=req.prompt_preamble,
        inferred_contract=inferred_contract,
        lane=lane,
        existing_text=packet_text,
        lane_branch=lane_branch,
        dispatch_id=req.dispatch_id,
        has_packet_path=req.packet_path is not None,
        caller_agent=req.caller_agent,
        thread_id=req.thread_id,
        hop_seq=req.hop_seq,
        hop_from=req.hop_from,
        hop_reason=req.hop_reason,
        continuity_root_thread_id=req.continuity_root_thread_id,
        skills=req.skills,
        lane_worktree=lane_worktree_str,
        resolved_model=req.model,
        nest_under=req.nest_under,
        delegation_tier=delegation_tier,
        run_limits_line=run_limits_line,
    )
    return f"{preamble}{packet_text}"


async def _rollback_lane_b_mint_if_needed(
    *,
    dispatch_id: str,
    thread_id: str,
    source_repo: Path,
    minted_lane_b: bool,
    reason: str,
) -> None:
    if not minted_lane_b:
        return
    await asyncio.to_thread(
        rollback_dispatch_worktree,
        dispatch_id=dispatch_id,
        thread_id=thread_id,
        source_repo=source_repo,
    )
    if lookup_dispatch_worktree(dispatch_id=dispatch_id) is None:
        emit_sdk_lane_b_mint_rolled_back(
            dispatch_id=dispatch_id,
            thread_id=thread_id,
            reason=reason,
        )


class SdkRunAbortedError(RuntimeError):
    """SDK run aborted mid-flight (e.g. bridge ReadTimeout) — carries forensics.

    Friction 23050: a bridge death after minutes of real work must not destroy
    knowledge of what the run did. The wrapper preserves partial stream-capture
    state so the failure envelope can report elapsed time, tool-call progress,
    and the bridge state-root — and flag that side effects (browser automation,
    remote shell legs) may have continued or partially applied.
    """

    def __init__(
        self,
        message: str,
        *,
        forensics: dict[str, Any],
        stream_forensics: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.forensics = forensics
        self.stream_forensics = dict(stream_forensics or {})


class _LiveToolCallCounter:
    """Monotonic tool-call counter shared between stream capture and heartbeat.

    ``_n`` counts every emitted tool-call observation (heartbeat
    ``tool_call_count``). ``last_progress_at`` advances only on successful
    terminal ``status == \"completed\"`` observations — the sole idle-clock
    reset site for the outer watchdog.
    """

    __slots__ = (
        "_first_success_at",
        "_handshake",
        "_last_progress_at",
        "_n",
        "_now_fn",
        "_resume_started_at",
        "_started_at",
        "_success_n",
        "_usage_live",
    )

    def __init__(self, *, now_fn: Callable[[], float] | None = None) -> None:
        self._now_fn = now_fn or time.monotonic
        self._n = 0
        self._success_n = 0
        self._started_at = self._now_fn()
        self._last_progress_at = self._started_at
        self._first_success_at: float | None = None
        self._resume_started_at: float | None = None
        self._handshake: str | None = None
        self._usage_live: dict[str, Any] | None = None

    def bump(self, observation: object = None) -> None:
        self._n += 1
        if getattr(observation, "status", None) == "completed":
            now = self._now_fn()
            self._last_progress_at = now
            self._success_n += 1
            if self._first_success_at is None:
                self._first_success_at = now

    def note_resume_started(self) -> None:
        """Move the idle origin to resume time when no tool call has succeeded."""
        self._resume_started_at = self._now_fn()
        if self._success_n == 0:
            self._last_progress_at = self._resume_started_at

    def note_handshake(self, state: str) -> None:
        """Record the park-resume MCP handshake token for the terminal row."""
        self._handshake = state

    def handshake_state(self) -> str:
        """Return the recorded handshake token, or ``not_observed`` when unset."""
        return self._handshake or "not_observed"

    def handshake_observed(self) -> bool:
        """True after ``note_handshake`` ran for this counter."""
        return self._handshake is not None

    def had_successful_tool_call(self) -> bool:
        """True once a stream observation with ``status == completed`` arrived."""
        return self._success_n > 0

    def first_toolcall_s(self) -> float | None:
        """Seconds from run start, or resume start, to the first success.

        Returns ``None`` when no tool call has completed. The origin is the
        resume timestamp when ``note_resume_started`` ran, otherwise counter
        construction (the outer run start).
        """
        if self._first_success_at is None:
            return None
        origin = (
            self._resume_started_at
            if self._resume_started_at is not None
            else self._started_at
        )
        return round(self._first_success_at - origin, 3)

    def note_progress(self, observation: object = None) -> None:
        """Advance idle clock on successful stream tool calls."""
        self.bump(observation)

    def note_usage(self, usage_live: dict[str, Any] | None) -> None:
        if usage_live:
            self._usage_live = usage_live

    def value(self) -> int:
        return self._n

    def usage_live(self) -> dict[str, Any] | None:
        return self._usage_live

    def last_progress_at(self) -> float:
        return self._last_progress_at

    def since_last_progress_s(self) -> float:
        return self._now_fn() - self._last_progress_at


async def _idle_deadline_wait(
    worker_task: asyncio.Task[Any],
    *,
    live_counter: _LiveToolCallCounter,
    idle_budget_s: float,
    budget_fn: Callable[[], float] | None = None,
    now_fn: Callable[[], float] | None = None,
    wait_fn: Callable[
        [set[asyncio.Task[Any]], float],
        Awaitable[tuple[set[asyncio.Task[Any]], set[asyncio.Task[Any]]]],
    ]
    | Callable[
        ...,
        Awaitable[tuple[set[asyncio.Task[Any]], set[asyncio.Task[Any]]]],
    ]
    | None = None,
) -> bool:
    """Wait for ``worker_task`` with an idle-since-progress deadline.

    Returns ``True`` when no successful tool call occurred within the
    active budget of ``live_counter.last_progress_at()``. The budget is
    ``budget_fn()`` each loop when given, otherwise the constant
    ``idle_budget_s``. Returns ``False`` when the worker task completes
    first. Park-resume passes a budget that is short until the first
    successful tool call, then the outer budget.
    """
    now = now_fn or live_counter._now_fn
    wait = wait_fn or asyncio.wait
    while True:
        if worker_task.done():
            return False
        current = now()
        budget = budget_fn() if budget_fn is not None else idle_budget_s
        deadline = live_counter.last_progress_at() + budget
        if current >= deadline:
            return True
        slice_s = min(deadline - current, _SDK_IDLE_WAIT_SLICE_S)
        done, _ = await wait({worker_task}, timeout=slice_s)
        if done:
            return False


def _start_heartbeat(
    *,
    dispatch_id: str,
    thread_id: str,
    resolved_model: str,
    execution_id: str | None = None,
    tool_call_count_fn: Callable[[], int] | None = None,
    usage_live_fn: Callable[[], dict[str, Any] | None] | None = None,
) -> tuple[Thread, _ThreadEvent]:
    stop = _ThreadEvent()
    started = time.monotonic()

    def _loop() -> None:
        while not stop.wait(_SDK_HEARTBEAT_S):
            if is_dispatch_orphaned(dispatch_id=dispatch_id):
                break
            elapsed = time.monotonic() - started
            try:
                emit_sdk_worker_progress(
                    dispatch_id=dispatch_id,
                    thread_id=thread_id,
                    resolved_model=resolved_model,
                    elapsed_s=elapsed,
                    tool_call_count=(
                        tool_call_count_fn() if tool_call_count_fn is not None else 0
                    ),
                    execution_id=execution_id,
                    usage_live=usage_live_fn() if usage_live_fn is not None else None,
                )
                CursorDispatchLedger.instance().bump_heartbeat(dispatch_id=dispatch_id)
            except Exception as exc:  # heartbeat must never kill the dispatch
                logger.warning(
                    "sdk heartbeat emit failed: dispatch_id=%s err=%s",
                    dispatch_id,
                    exc,
                )

    t = Thread(target=_loop, name=f"sdk-hb-{dispatch_id}", daemon=True)
    t.start()
    return t, stop


# Heartbeat stays up through closeout. ``_run_sdk_sync`` used to ``hb_stop.set()``
# in its finally, while the admission ticket stayed open until
# ``_close_ticket_after`` → ``close_ticket``. A drain probe in that window saw
# a stale ``last_heartbeat_at`` and no ``claimed_at``.
_CLOSEOUT_HEARTBEATS: dict[str, tuple[Thread, _ThreadEvent]] = {}


def retain_heartbeat_through_closeout(
    dispatch_id: str, thread: Thread, stop: _ThreadEvent
) -> None:
    """Hold a run heartbeat until ``stop_closeout_heartbeat`` (close_ticket)."""
    _CLOSEOUT_HEARTBEATS[dispatch_id] = (thread, stop)


def stop_closeout_heartbeat(dispatch_id: str) -> None:
    """Stop the heartbeat retained for ``dispatch_id``. Idempotent."""
    pair = _CLOSEOUT_HEARTBEATS.pop(dispatch_id, None)
    if pair is None:
        return
    thread, stop = pair
    stop.set()
    thread.join(timeout=5.0)


def _usage_live_from_raw(
    raw_usage: Mapping[str, Any] | None,
    *,
    dispatch_id: str,
    resolved_model: str,
    window_limit_tokens: int | None,
) -> dict[str, Any] | None:
    from datetime import UTC, datetime

    from services.git_integration_worker.cursor_sdk_usage_normalize import (
        latest_turn_used_tokens,
    )

    if raw_usage is None:
        return None
    used = latest_turn_used_tokens((raw_usage,))
    if used is None:
        return None
    as_of = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    return {
        "used_tokens": used,
        "window_limit_tokens": window_limit_tokens,
        "model": resolved_model,
        "as_of": as_of,
        "epoch": dispatch_id,
        "source": "giw.sdk_stream",
    }


def _run_sdk_sync(
    *,
    ctx: SdkDispatchContext,
    prompt: str,
    config_model_id: str,
    selection_overrides: dict[str, str] | None,
    resolved_model: str,
    execution_id: str | None = None,
    gate_loop: asyncio.AbstractEventLoop,
    live_counter: _LiveToolCallCounter | None = None,
    skills: list[str] | None = None,
    delegation_tier: str = "A",
    admitted_via: str | None = None,
) -> SdkRunOutcome:
    # Pin operator home via passwd — never trust process HOME (may be a leaked
    # dispatch overlay; CURSOR_VENV_CONFIG / agent-bus:6468).
    real_home = operator_real_home()
    from services.git_integration_worker.cursor_sdk_worktree_remint import (
        ensure_spawn_workspace,
    )

    ctx = ensure_spawn_workspace(ctx)
    resume_ctx = load_resume_run_context(dispatch_id=ctx.dispatch_id)
    is_bare = (ctx.handoff_contract or "").strip().lower() == "bare"
    if resume_ctx is not None:
        store_bearing_id = resolve_store_bearing_dispatch_id(
            parent_id=resume_ctx.resume_of
        )
        dispatch_home = dispatch_home_path(store_bearing_id)
        if not dispatch_home.is_dir():
            with CursorDispatchLedger.instance()._connect() as conn:
                policy_row = conn.execute(
                    "SELECT record_json FROM cursor_sdk_dispatches WHERE dispatch_id=?",
                    (ctx.dispatch_id,),
                ).fetchone()
            record_json = (
                str(policy_row["record_json"] or "") if policy_row is not None else ""
            )
            from services.git_integration_worker.cursor_sdk_native_helper_policy import (
                load_native_helper_policy_from_record,
            )

            dispatch_home = setup_cursor_dispatch_home(
                store_bearing_id,
                real_home=real_home,
                bare=is_bare,
                delegation_tier=delegation_tier,
                lane=ctx.lane,
                native_helper_policy=load_native_helper_policy_from_record(
                    record_json,
                    contract=ctx.handoff_contract,
                ),
            )
        if ctx.read_only:
            sanitize_read_only_dispatch_home(dispatch_home)
        parent = load_parent_row(
            CursorDispatchLedger.instance(), parent_id=resume_ctx.resume_of
        )
        store_path = record_resolved_store_roots(
            parent_id=resume_ctx.resume_of,
            child_id=ctx.dispatch_id,
            parent_state_root=parent.state_root if parent else resume_ctx.state_root,
        )
        bridge_state = Path(store_path or resume_ctx.state_root)
    else:
        with CursorDispatchLedger.instance()._connect() as conn:
            policy_row = conn.execute(
                "SELECT record_json FROM cursor_sdk_dispatches WHERE dispatch_id=?",
                (ctx.dispatch_id,),
            ).fetchone()
        record_json = (
            str(policy_row["record_json"] or "") if policy_row is not None else ""
        )
        from services.git_integration_worker.cursor_sdk_native_helper_policy import (
            load_native_helper_policy_from_record,
        )

        dispatch_home = setup_cursor_dispatch_home(
            ctx.dispatch_id,
            real_home=real_home,
            bare=is_bare,
            delegation_tier=delegation_tier,
            lane=ctx.lane,
            native_helper_policy=load_native_helper_policy_from_record(
                record_json,
                contract=ctx.handoff_contract,
            ),
        )
        bridge_state = dispatch_home / "bridge-state"
        bridge_state.mkdir(parents=True, exist_ok=True)
        CursorDispatchLedger.instance().record_state_root(
            dispatch_id=ctx.dispatch_id, state_root=str(bridge_state)
        )
        if ctx.read_only:
            sanitize_read_only_dispatch_home(dispatch_home)
    # Mount requested skills into the HOME user layer before the bridge launches:
    # cursor-agent discovers skills from the filesystem, so this is the only window
    # in which `skills=` can become real. Guidance, not transport — a mount failure
    # is reported and the dispatch continues.
    mount_result = None
    staging_skills = skills
    try:
        from reasoning_posture_contracts import posture_staging_skills

        staging_skills = posture_staging_skills(skills, resolved_model=resolved_model)
        mount_result = stage_dispatch_skills(
            dispatch_home / ".cursor",
            staging_skills,
            source_repo=ctx.hub,
            workspace_roots=()
            if is_bare
            else (ctx.dispatch_workspace, ctx.workspace_root),
            delegation_tier=delegation_tier,
        )
    except Exception as exc:  # skill mount is advisory; never kill the dispatch
        logger.warning(
            "skills mount failed: dispatch_id=%s skills=%s err=%s",
            ctx.dispatch_id,
            staging_skills,
            exc,
        )
    else:
        if mount_result.rows:
            emit_sdk_skills_mounted(
                dispatch_id=ctx.dispatch_id,
                thread_id=ctx.thread_id,
                resolved_model=resolved_model,
                result=mount_result,
                execution_id=execution_id,
            )
            if mount_result.tier_prune_overrides:
                emit_sdk_skills_tier_prune_overrides(
                    dispatch_id=ctx.dispatch_id,
                    thread_id=ctx.thread_id,
                    resolved_model=resolved_model,
                    result=mount_result,
                    execution_id=execution_id,
                )
    # After overlay (inside setup) and skills= staging. Shared by generate,
    # queued promote, hop successor admits, the hop watchdog, and park-resume
    # children — each reaches this function.
    removed = trim_conductor_skill_catalog(
        dispatch_home / ".cursor",
        contract=ctx.handoff_contract,
        extra_slugs=[
            *(skills or ()),
            *(mount_result.mounted_slugs if mount_result else ()),
        ],
    )
    logger.info(
        "conductor skill trim: dispatch_id=%s contract=%s removed=%s",
        ctx.dispatch_id,
        ctx.handoff_contract,
        list(removed),
    )
    repo_venv = resolve_repo_venv(real_home=real_home)
    validate_repo_venv(repo_venv)
    try:
        config = resolve_cursor(config_model_id)
        selection = build_model_selection(config, selection_overrides)
        model_knobs_emitted = {p.id: p.value for p in selection.params} or None
        key_res = resolve_cursor_api_key(resolved_model, real_home=real_home)
        parity = validate_dispatch_context(
            ctx.hub, resolved_model=resolved_model, real_home=real_home
        )
        knob_summary = {p.id: p.value for p in selection.params}
        logger.info(
            "cursor sdk dispatch start: dispatch_id=%s model=%s knobs=%s parity=%s cursor_auth=%s",
            ctx.dispatch_id,
            config.model_id,
            knob_summary,
            parity,
            key_res.provenance,
        )
        substrate_ctx = SubstrateDispatchContext(
            dispatch_id=ctx.dispatch_id,
            thread_id=ctx.thread_id,
        )
        agent_options = build_agent_options(
            ctx.hub,
            ctx.dispatch_workspace,
            selection,
            workspace_root=ctx.workspace_root,
            real_home=real_home,
            substrate_ctx=substrate_ctx,
            state_root=str(bridge_state),
            handoff_contract=ctx.handoff_contract,
            api_key=key_res.api_key,
            sdk_mode=ctx.sdk_mode,
            read_only=ctx.read_only,
        )

        client = launch_sdk_bridge(
            ctx,
            bridge_state=bridge_state,
            dispatch_home=dispatch_home,
            repo_venv=repo_venv,
            real_home=real_home,
            local=agent_options.local,
            client_timeout=_SDK_CLIENT_TIMEOUT,
        )
        register_active_client(dispatch_id=ctx.dispatch_id, client=client)
        bridge_tap = start_bridge_stderr_drain(
            dispatch_id=ctx.dispatch_id,
            thread_id=ctx.thread_id,
            client=client,
            spawn_cwd=str(ctx.dispatch_workspace.resolve()),
        )
        if live_counter is None:
            live_counter = _LiveToolCallCounter()
        outer_idle_s = _outer_idle_budget_s(contract=ctx.handoff_contract or "none")

        # The model card's verified window is the headless CONTEXT_BUDGET stop.
        # No flat stand-in when the card carries none.
        from services.git_integration_worker.cursor_models import (
            selected_context_window_tokens,
        )

        budget_window = selected_context_window_tokens(resolved_model, knob_summary)
        run_started = time.monotonic()

        from services.git_integration_worker.cursor_sdk_row_density_harness_meter import (
            DensityHarnessStreamHook,
        )

        density_harness = DensityHarnessStreamHook(
            dispatch_id=ctx.dispatch_id,
            user_text=prompt,
        )
        from services.git_integration_worker.cursor_sdk_run_budget_meter import (
            CombinedToolCallStreamHooks,
            RunBudgetStreamHook,
            maybe_tick_run_budget_meter,
        )

        run_budget_harness = RunBudgetStreamHook(dispatch_id=ctx.dispatch_id)
        stream_tool_hooks = CombinedToolCallStreamHooks(
            density_harness,
            run_budget_harness,
        )

        def _on_tool_call(observation: object = None) -> None:
            live_counter.note_progress(observation)
            if observation is not None:
                from services.git_integration_worker.cursor_sdk_shell_cwd import (
                    note_shell_tool_call,
                )

                note_shell_tool_call(
                    ctx.dispatch_id,
                    tool_name=str(getattr(observation, "tool_name", "") or ""),
                    status=str(getattr(observation, "status", "") or ""),
                    args=getattr(observation, "args", None),
                )
            from services.git_integration_worker.cursor_sdk_conductor_identity import (
                is_density_harness_steer_row,
            )

            if is_density_harness_steer_row({"contract": ctx.handoff_contract or ""}):
                from services.git_integration_worker.conductor_hop_watchdog import (
                    maybe_tick_density_harness_steer,
                )

                maybe_tick_density_harness_steer(
                    dispatch_id=ctx.dispatch_id,
                    tool_call_count=live_counter.value(),
                )
            maybe_tick_run_budget_meter(
                dispatch_id=ctx.dispatch_id,
                tool_call_count=live_counter.value(),
            )
            touch_bridge_read_deadline(
                client,
                idle_budget_s=outer_idle_s,
                margin_s=BRIDGE_READ_IDLE_MARGIN_S,
            )

        def _on_usage(raw_usage: Mapping[str, Any] | None = None) -> None:
            try:
                usage_live = _usage_live_from_raw(
                    raw_usage,
                    dispatch_id=ctx.dispatch_id,
                    resolved_model=resolved_model,
                    window_limit_tokens=budget_window,
                )
                if usage_live is None:
                    return
                live_counter.note_usage(usage_live)
                CursorDispatchLedger.instance().merge_record_json(
                    dispatch_id=ctx.dispatch_id,
                    patch={"usage_live": usage_live},
                )
                emit_sdk_worker_progress(
                    dispatch_id=ctx.dispatch_id,
                    thread_id=ctx.thread_id,
                    resolved_model=resolved_model,
                    elapsed_s=round(time.monotonic() - run_started, 1),
                    tool_call_count=live_counter.value(),
                    execution_id=execution_id,
                    usage_live=usage_live,
                )
            except Exception:  # noqa: BLE001 — telemetry callback must not break capture
                logger.debug(
                    "on_usage callback failed: dispatch_id=%s",
                    ctx.dispatch_id,
                    exc_info=True,
                )

        hb_thread, hb_stop = _start_heartbeat(
            dispatch_id=ctx.dispatch_id,
            thread_id=ctx.thread_id,
            resolved_model=resolved_model,
            execution_id=execution_id,
            tool_call_count_fn=live_counter.value,
            usage_live_fn=live_counter.usage_live,
        )
        agent = None
        run = None
        stream_capture = None

        def _abort_forensics(exc: BaseException) -> dict[str, Any]:
            # Friction 23050: preserve knowledge of a mid-flight bridge death.
            last_calls: list[dict[str, str]] = []
            if stream_capture is not None:
                last_calls = [
                    {"tool_name": tc.tool_name, "status": tc.status}
                    for tc in stream_capture.tool_calls[-3:]
                ]
            forensics: dict[str, Any] = {
                "cause": f"{type(exc).__name__}: {exc}",
                "elapsed_s": round(time.monotonic() - run_started, 1),
                "stream_tool_call_count": live_counter.value(),
                "first_toolcall_s": live_counter.first_toolcall_s(),
                "last_tool_calls": last_calls,
                "state_root": str(bridge_state),
                "agent_id": getattr(agent, "id", None),
                "run_id": getattr(run, "id", None),
                # Assertion 31706: a refused connection only says the bridge
                # is gone. Its exit code and dying stderr say why.
                **bridge_exit_snapshot(bridge_tap),
                "cursor_auth": key_res.provenance,
                "note": (
                    "bridge failure, not verified run death — the underlying "
                    "cursor-agent and any remote side effects (browser "
                    "automation, ssh legs) may have continued or partially "
                    "applied; verify outcome independently. Per-call telemetry: "
                    "frontier.sdk.worker.{progress,toolcall} events for this "
                    "dispatch_id."
                ),
            }
            if admitted_via == "giw_park_resume":
                forensics["admitted_via"] = admitted_via
                forensics["mcp_handshake"] = live_counter.handshake_state()
            return forensics

        try:
            stderr_text = None
            if bridge_tap is not None:
                tail = bridge_tap.tail()
                if tail:
                    stderr_text = "\n".join(tail)
            if resume_ctx is not None and live_counter is not None:
                live_counter.note_resume_started()
            agent, run = start_or_resume_agent(
                client=client,
                agent_options=agent_options,
                prompt=prompt,
                resume_ctx=resume_ctx,
                on_handshake=(
                    live_counter.note_handshake if live_counter is not None else None
                ),
                stderr_text=stderr_text,
                fail_on_mcp_handshake=admitted_via == "giw_park_resume",
            )
            # Local bridge Send rejects Idempotency-Key (cloud-only in SDK v1).
            register_live_run(
                dispatch_id=ctx.dispatch_id,
                thread_id=ctx.thread_id,
                source_repo=str(ctx.hub),
                run=run,
            )
            CursorDispatchLedger.instance().record_sdk_identity(
                dispatch_id=ctx.dispatch_id,
                agent_id=sdk_agent_id_from_agent(agent),
                run_id=getattr(run, "id", None),
            )
            # Drain the live stream BEFORE wait() — safe/additive: a fully
            # consumed stream leaves Run._terminal_result cached, so wait()
            # below returns it directly instead of issuing a second RPC.
            # This is the ONLY channel that can see a tool call the runtime
            # truncates/rejects upstream of conversation() (friction 21654).
            stream_capture = observe_run_stream(
                run,
                dispatch_id=ctx.dispatch_id,
                thread_id=ctx.thread_id,
                resolved_model=resolved_model,
                execution_id=execution_id,
                on_tool_call=_on_tool_call,
                on_usage=_on_usage,
                density_harness=stream_tool_hooks,
            )
            result = run.wait()
            try:
                model_readback = build_run_model_readback_fields(
                    agent_options=agent_options,
                    result=result,
                )
                persist_run_progress(ctx.dispatch_id, model_readback)
                emit_run_model_readback_mismatch_event(
                    dispatch_id=ctx.dispatch_id,
                    thread_id=ctx.thread_id,
                    readback=model_readback,
                    execution_id=execution_id,
                )
            except Exception:
                logger.exception(
                    "cursor sdk run model readback failed dispatch_id=%s",
                    ctx.dispatch_id,
                )
            usage_record = finalize_dispatch_usage(
                stream_capture, run=run, result=result
            )
            CursorDispatchLedger.instance().merge_record_json(
                dispatch_id=ctx.dispatch_id,
                patch={
                    "get_usage": capture_local_get_usage(agent),
                },
            )
            stream_capture = replace(
                stream_capture,
                usage=usage_record.usage,
                usage_capture_status=usage_record.usage_capture_status,
                usage_total_derived=False,
            )
            persist_dispatch_usage(
                CursorDispatchLedger.instance(),
                dispatch_id=ctx.dispatch_id,
                record=usage_record,
            )
            assert run is not None and result is not None
            stream_capture = finalize_request_id_capture(
                stream_capture, run=run, result=result
            )
            post_wait = read_post_wait_snapshot(
                run=run,
                agent=agent,
                result=result,
                poll_fallback=True,
            )
            turns = post_wait.conversation
            artifact_paths = list(post_wait.artifact_paths)
            capture_branch = classify_mcp_capture_branch(turns)
            effects_manifest = build_effects_manifest(
                dispatch_id=ctx.dispatch_id,
                thread_id=ctx.thread_id,
                turns=turns,
                capture_branch=capture_branch,
                contract=ctx.handoff_contract,
            )
            effects_manifest = merge_stream_tool_calls(
                effects_manifest,
                stream_capture.tool_calls,
                source_repo=ctx.hub,
            )
            effects_manifest = merge_stream_subagent_calls(
                effects_manifest,
                stream_capture.tool_calls,
            )
            if artifact_paths:
                effects_manifest = merge_artifact_paths(
                    effects_manifest,
                    artifact_paths,
                    source_repo=ctx.hub,
                )
            conversation_tool_call_count = count_tool_calls(turns)
            tool_call_count = (
                stream_capture.tool_call_count or conversation_tool_call_count
            )
            if stream_capture.tool_call_count != conversation_tool_call_count:
                logger.info(
                    "cursor sdk stream/conversation tool-call count delta: "
                    "dispatch_id=%s stream=%d conversation=%d delta=%d "
                    "truncated_calls=%d",
                    ctx.dispatch_id,
                    stream_capture.tool_call_count,
                    conversation_tool_call_count,
                    stream_capture.tool_call_count - conversation_tool_call_count,
                    len(stream_capture.truncated_tool_calls),
                )
            sdk_request_id = stream_capture.sdk_request_id
            request_id_source = stream_capture.request_id_source or "absent"
            git_probe = probe_run_git_info(
                path_label=LOCAL_BRIDGE_PATH_LABEL,
                result=result,
            )
            extra_reasons = git_probe_degraded_reasons(
                probe=git_probe,
                sdk_git=post_wait.sdk_git,
                source_repo=ctx.hub,
            )
            stream_deviations = stream_only_effect_deviations(
                stream_tool_calls=stream_capture.tool_calls,
                conversation_tool_call_count=conversation_tool_call_count,
            )
            return SdkRunOutcome(
                body=resolve_run_body(result.result, turns),
                conversation_turns=tuple(turns),
                status=str(result.status),
                duration_ms=result.duration_ms,
                tool_call_count=tool_call_count,
                effects_manifest=effects_manifest,
                capture_branch=capture_branch,
                tool_calls=stream_capture.tool_calls,
                usage=stream_capture.usage,
                usage_capture_status=stream_capture.usage_capture_status,
                sdk_request_id=sdk_request_id,
                request_id_source=request_id_source,
                sdk_run_id=getattr(run, "id", None) or getattr(result, "id", None),
                sdk_agent_id=(
                    getattr(agent, "id", None) or getattr(result, "agent_id", None)
                ),
                degraded_reasons=extra_reasons,
                sdk_git=post_wait.sdk_git,
                stream_only_deviations=stream_deviations,
                model_knobs_emitted=model_knobs_emitted,
                provider_error=stream_capture.provider_error,
                provider_status=(
                    dict(stream_capture.provider_status)
                    if stream_capture.provider_status is not None
                    else None
                ),
                first_output_s=stream_capture.first_output_s,
                last_output_s=stream_capture.last_output_s,
                first_toolcall_s=(
                    live_counter.first_toolcall_s()
                    if live_counter is not None
                    else stream_capture.first_toolcall_s
                ),
                measures_interaction_output_offsets=(
                    stream_capture.measures_interaction_output_offsets
                ),
                stream_tool_call_count=(
                    live_counter.value()
                    if live_counter is not None
                    else stream_capture.tool_call_count
                ),
                mcp_handshake=(
                    live_counter.handshake_state()
                    if live_counter is not None and live_counter.handshake_observed()
                    else None
                ),
            )
        except WorktreeMintError:
            raise
        except ResumeMcpHandshakeError:
            # The gated runner matches this type. Wrapping it as
            # SdkRunAbortedError makes that handler dead (friction:41850).
            raise
        except BaseException as exc:
            sdk_request_id, request_id_source = request_id_from_sdk_error(exc)
            if sdk_request_id:
                logger.info(
                    "cursor sdk error request_id captured: dispatch_id=%s "
                    "sdk_request_id=%s source=%s",
                    ctx.dispatch_id,
                    sdk_request_id,
                    request_id_source,
                )
            # Friction 23050: wrap any mid-flight abort (APITimeoutError /
            # bridge ReadTimeout / dying SDK) with partial forensics so the
            # failure envelope does not destroy all knowledge of the run.
            raise SdkRunAbortedError(
                str(exc),
                forensics=_abort_forensics(exc),
                stream_forensics=stream_capture_forensics_fields(stream_capture),
            ) from exc
        finally:
            retain_heartbeat_through_closeout(ctx.dispatch_id, hb_thread, hb_stop)
            unregister_live_run(dispatch_id=ctx.dispatch_id)
            stop_bridge_stderr_drain(bridge_tap)
            if client is not None:
                client.close()
            clear_dispatch_orphan_state(dispatch_id=ctx.dispatch_id)
    finally:
        # Release the capacity slot from this thread — not from the async
        # coroutine — so a timed-out orphan thread holds the slot until exit.
        # A1: if a parked parent waits for this child, transfer (no waiter wake).
        # A waiter TimeoutError must not replace a settled return: Future.result
        # raises TimeoutError() with an empty message, and a finally that
        # propagates it discards a finished SdkRunOutcome (run 4bce501cb95a).
        try:
            release_or_restore_for_child_sync(gate_loop, dispatch_id=ctx.dispatch_id)
        except TimeoutError:
            logger.warning(
                "cursor sdk slot release timed out; keeping settled run: "
                "dispatch_id=%s",
                ctx.dispatch_id,
            )


async def _mark_terminal_and_promote(
    *,
    dispatch_id: str,
    terminal_status: str,
    controller: WorkAdmissionController,
    request: Request | None = None,
    emit_tag: str,
    memo_facts: dict | None = None,
    registry_work_status: str | None = None,
) -> None:
    """Mark terminal, release or restore the lease, prune, and promote.

    When the controller is draining or armed, an exited nest parent stays
    ``parked_waiting``. Admitting ``resume_of`` would cancel that row, and
    the drain's 503 would leave nothing for the sweeper to retry.
    """
    if memo_facts:
        from services.git_integration_worker.cursor_sdk_closeout.closeout_memo_emit import (
            record_memo_closeout,
        )

        await asyncio.to_thread(record_memo_closeout, dispatch_id, memo_facts)
    from services.git_integration_worker.cursor_sdk_nest_resume import (
        admit_nest_parent_resume,
        nest_resume_parent_id,
    )

    nest_parent = nest_resume_parent_id(dispatch_id)
    if nest_parent is not None:
        # Keep the slot off the FIFO. Cleanup may already have moved it onto
        # the parked parent; transferring again is a no-op when the child
        # no longer holds.
        try:
            from services.git_integration_worker.cursor_sdk_gate import (
                transfer_sdk_dispatch_slot,
            )

            await transfer_sdk_dispatch_slot(from_id=dispatch_id, to_id=nest_parent)
        except Exception:
            logger.info(
                "nest terminal slot transfer skipped child=%s parent=%s",
                dispatch_id,
                nest_parent,
            )
        disposition = "nest_pending"
    else:
        disposition = await release_or_restore_for_child(dispatch_id=dispatch_id)
    ledger = CursorDispatchLedger.instance()
    lease_key = await asyncio.to_thread(
        ledger.mark_terminal,
        dispatch_id=dispatch_id,
        terminal_status=terminal_status,
        registry_work_status=registry_work_status,
    )
    try:
        from services.git_integration_worker.cursor_sdk_steer_inject import (
            expire_undelivered_on_terminal,
        )

        await asyncio.to_thread(expire_undelivered_on_terminal, dispatch_id)
    except Exception:
        logger.exception(
            "steer expire on terminal failed dispatch=%s",
            dispatch_id,
        )
    # a:37197 — flip armed wait_for_boundary drain BEFORE hop successor admit
    try:
        controller.maybe_activate_armed_drain(dispatch_id=dispatch_id)
    except Exception:  # noqa: BLE001 — armed flip must not block terminal
        logger.exception(
            "armed drain activate failed dispatch_id=%s",
            dispatch_id,
        )
    from services.git_integration_worker.cursor_sdk_closeout.conductor_exit_reasons import (
        conductor_has_live_nested,
    )
    from services.git_integration_worker.cursor_sdk_closeout.conductor_hop import (
        _is_conductor_row,
        maybe_fire_conductor_hop_reactor,
        maybe_wake_conductor_on_nest_child_terminal,
    )

    try:
        await maybe_wake_conductor_on_nest_child_terminal(child_dispatch_id=dispatch_id)
    except Exception:  # noqa: BLE001 — nest wake is advisory
        logger.exception(
            "conductor nest-child wake failed child dispatch_id=%s",
            dispatch_id,
        )

    parked_parent = await asyncio.to_thread(
        ledger.find_park_parent_any_status, child_id=dispatch_id
    )
    if parked_parent is not None:
        parent_id, _parent_repo, parent_status = parked_parent
        if parent_status in ("completed", "failed", "cancelled"):

            def _load_parent_row() -> dict | None:
                with ledger._connect() as conn:
                    row = conn.execute(
                        "SELECT * FROM cursor_sdk_dispatches WHERE dispatch_id=?",
                        (parent_id,),
                    ).fetchone()
                if row is None:
                    return None
                return {k: row[k] for k in row.keys()}

            parent_dict = await asyncio.to_thread(_load_parent_row)
            if (
                parent_dict
                and _is_conductor_row(parent_dict)
                and not conductor_has_live_nested(dispatch_id=parent_id)
            ):
                record_json = str(parent_dict.get("record_json") or "")
                from services.git_integration_worker.cursor_sdk_ledger_hop import (
                    hop_fields_from_record_json,
                )

                if not hop_fields_from_record_json(record_json).get("hop_successor"):
                    try:
                        await maybe_fire_conductor_hop_reactor(
                            dispatch_id=parent_id,
                            producer_completion_wake=True,
                        )
                    except Exception:  # noqa: BLE001
                        logger.exception(
                            "conductor hop reactor failed parent dispatch_id=%s",
                            parent_id,
                        )
                await asyncio.to_thread(ledger.clear_park_child, parent_id=parent_id)

    try:
        await maybe_fire_conductor_hop_reactor(dispatch_id=dispatch_id)
    except Exception:  # noqa: BLE001 — reactor is advisory; terminal path must proceed
        logger.exception(
            "conductor hop reactor failed dispatch_id=%s",
            dispatch_id,
        )
    try:
        from services.git_integration_worker.cursor_sdk_closeout.closeout_memo_emit import (
            try_emit,
        )

        await try_emit(dispatch_id)
    except Exception:  # noqa: BLE001 — AC-10: memo emit never changes terminal
        logger.exception("closeout memo fast path failed dispatch_id=%s", dispatch_id)
    if not terminal_emitted(dispatch_id):
        orphan_row = await asyncio.to_thread(
            load_ledger_row, ledger, dispatch_id=dispatch_id
        )
        thread_id = orphan_row.thread_id if orphan_row is not None else dispatch_id
        execution_id = (
            (orphan_row.execution_id or dispatch_id)
            if orphan_row is not None
            else dispatch_id
        )
        emit_sdk_worker_unclassified_terminal(
            dispatch_id=dispatch_id,
            thread_id=thread_id,
            execution_id=execution_id,
            worker_error_code=emit_tag,
            detail_summary=terminal_status,
        )
    cfg = _config(request) if request is not None else _CONFIG
    if terminal_status == "failed":
        await asyncio.to_thread(
            _mark_lane_b_abandon_disposition,
            dispatch_id=dispatch_id,
            source_repo=cfg.source_repo,
        )
    await asyncio.to_thread(
        maybe_prune_worktree_on_terminal,
        dispatch_id=dispatch_id,
        source_repo=cfg.source_repo,
    )
    if disposition == "nest_pending":
        # Child is terminal. Seal the exited parent and admit resume_of.
        # admitted and lost both leave the lease with the resume claim.
        # lost means the other resumer already sealed the row and may not
        # have inserted its resume yet, so promote would wake a FIFO waiter
        # onto that slot. refused falls through so a declined park cannot
        # hold the lease. Draining or armed skips the admit: the claim
        # would cancel the parent and the 503 would leave it unretried.
        draining = getattr(controller, "is_draining", None)
        armed = getattr(controller, "is_armed", None)
        if (callable(draining) and draining()) or (callable(armed) and armed()):
            return
        resumed = await admit_nest_parent_resume(
            nest_parent,
            child_id=dispatch_id,
            controller=controller,
            cfg=_config(request) if request is not None else _CONFIG,
        )
        if resumed.outcome in ("admitted", "lost"):
            return
    if disposition == "restored":
        # Parked parent regained capacity — siblings stay queued (Q4).
        return
    emit_write_lease_released(dispatch_id=dispatch_id, source_repo=lease_key)
    # Armed pending intent: do not start a queued successor before the drain
    # flips. Draining already skips promote; this covers the still-armed case.
    if lease_key and not controller.is_draining() and not controller.is_armed():
        await _promote_queued_for_lease(
            lease_key=lease_key,
            controller=controller,
            request=request,
        )


async def promote_queued_when_fence_lifts(
    *,
    controller: WorkAdmissionController,
    request: Request | None = None,
    intent_status: str | None = None,
    released: bool = False,
) -> None:
    """Start fence-queued rows once nothing is still holding the lane.

    A matching ``release_drain`` / cancel-drain passes ``released=True`` and
    promotes even while the intent store still says ``pending_drain`` — cancel
    runs before the store row moves. The admit route passes the store status
    with ``released=False`` so a row queued from the store, while this process
    was never armed, starts when that status leaves ``pending_drain``.
    Draining or still-armed returns without starting anyone. A free lease
    promotes; a held lease stays queued.
    """
    if controller.is_draining() or controller.is_armed():
        return
    from scripts.model_manager.ui.controller.restart_intent_states import (
        STATUS_PENDING_DRAIN,
    )

    if not released and intent_status == STATUS_PENDING_DRAIN:
        return
    ledger = CursorDispatchLedger.instance()
    lease_keys = await asyncio.to_thread(ledger.queued_writer_lease_keys)
    for lease_key in lease_keys:
        await _promote_queued_for_lease(
            lease_key=lease_key,
            controller=controller,
            request=request,
        )


async def _promote_queued_for_lease(
    *,
    lease_key: str,
    controller: WorkAdmissionController,
    request: Request | None = None,
) -> None:
    ledger = CursorDispatchLedger.instance()
    promoted = await asyncio.to_thread(
        ledger.promote_next_queued,
        lease_key=lease_key,
        worker_instance=controller.worker_id,
    )
    if promoted is None:
        return
    emit_write_lease_promoted(
        dispatch_id=promoted.dispatch_id,
        source_repo=promoted.source_repo or lease_key,
    )
    emit_write_lease_acquired(
        dispatch_id=promoted.dispatch_id,
        source_repo=promoted.source_repo or lease_key,
    )
    await _start_promoted_dispatch(
        promoted=promoted,
        controller=controller,
        request=request,
    )


async def _start_promoted_dispatch(
    *,
    promoted: PromotedDispatch,
    controller: WorkAdmissionController,
    request: Request | None,
) -> None:
    ledger = CursorDispatchLedger.instance()
    req = ledger.load_promoted_request(promoted)
    cfg = _config(request) if request is not None else _CONFIG
    contract = sdk_contract_or_missing(promoted.contract)
    binding = binding_for_dispatch(
        cfg=cfg,
        lease_key=promoted.lease_key or promoted.source_repo,
        dispatch_source_repo=Path(promoted.source_repo or cfg.source_repo).resolve(),
    )
    dispatch_workspace = resolve_promoted_workspace(
        lease_key=promoted.lease_key or promoted.source_repo,
        source_repo=cfg.source_repo,
        cfg=cfg,
    )
    from services.git_integration_worker.cursor_sdk_mode import (
        sdk_mode_from_record_json,
    )

    promoted_mode = sdk_mode_from_record_json(promoted.record_json) or "agent"
    ctx = SdkDispatchContext(
        dispatch_id=req.dispatch_id,
        thread_id=req.thread_id,
        handoff_contract=contract,
        hub=cfg.source_repo,
        dispatch_workspace=dispatch_workspace,
        capture_binding=binding,
        sdk_mode=promoted_mode,
        read_only=ledger.read_read_only(dispatch_id=promoted.dispatch_id),
    )
    # Friction 23001: baseline capture deferred into _run_sdk_dispatch_gated
    # (post slot acquisition) — also fixes misattribution where a queued
    # dispatch's baseline included none of its predecessor's edits.
    try:
        ticket = controller.try_admit(
            "cursor_sdk",
            op_id=promoted.dispatch_id,
            route="/api/v1/cursor/dispatch",
        )
    except Draining503:
        # Race: promote_next_queued ran before drain flipped; restore FIFO head.
        await release_or_restore_for_child(dispatch_id=promoted.dispatch_id)
        await asyncio.to_thread(
            ledger.demote_admitted_to_queued,
            dispatch_id=promoted.dispatch_id,
        )
        return
    bus = CursorBusClient()
    task = controller.create_tracked_task(
        _close_ticket_after(
            _run_sdk_dispatch_gated(
                req=req,
                ctx=ctx,
                bus=bus,
                controller=controller,
                worktree_isolated=req.worktree_isolated,
            ),
            controller=controller,
            op_id=promoted.dispatch_id,
        ),
        op_id=promoted.dispatch_id,
    )
    ledger.register_task(promoted.dispatch_id, task)
    ticket.mark_running()
    await asyncio.to_thread(ledger.mark_running, dispatch_id=promoted.dispatch_id)


async def _resume_parked_rows(
    *,
    controller: WorkAdmissionController,
    cfg: WorkerConfig,
    code_version: str,
) -> None:
    """Re-admit open park rows (steer-restart D5); advisory — never kills the caller."""
    from services.git_integration_worker.cursor_sdk_park_resume import (
        resume_parked_dispatches,
    )

    try:
        summary = await resume_parked_dispatches(
            cfg=cfg, controller=controller, code_version=code_version
        )
    except Exception:  # noqa: BLE001 — resume is recovery; boot/tick must proceed
        logger.exception("park auto-resume pass failed")
        return
    if summary.admitted or summary.refused or summary.expired or summary.reconciled:
        logger.info(
            "park auto-resume admitted=%s refused=%s expired=%s reconciled=%s",
            summary.admitted,
            summary.refused,
            summary.expired,
            summary.reconciled,
        )


async def _resume_await_reply_rows(
    *,
    controller: WorkAdmissionController,
    cfg: WorkerConfig,
    code_version: str,
) -> None:
    """Admit resume children for ``await_cdp_reply`` parks (friction 34156)."""
    from services.git_integration_worker.cursor_sdk_await_reply import (
        await_reply_enabled,
        resume_await_parked_dispatches,
    )

    if not await_reply_enabled():
        return
    try:
        summary = await resume_await_parked_dispatches(
            cfg=cfg, controller=controller, code_version=code_version
        )
    except Exception:  # noqa: BLE001 — resume is recovery; tick must proceed
        logger.exception("await-reply auto-resume pass failed")
        return
    if (
        summary.admitted
        or summary.refused
        or summary.expired
        or summary.reconciled
        or summary.waiting
    ):
        logger.info(
            "await-reply auto-resume admitted=%s refused=%s expired=%s "
            "reconciled=%s waiting=%s",
            summary.admitted,
            summary.refused,
            summary.expired,
            summary.reconciled,
            summary.waiting,
        )


async def reconcile_stale_leases(
    controller: WorkAdmissionController,
    *,
    reap_only: bool = False,
    worker_cfg: WorkerConfig | None = None,
    code_version: str | None = None,
) -> None:
    """Periodic sweeper: release stale lease holders and promote queued writers.

    ``reap_only`` keeps the reap half and drops the promote half. Used while
    draining, where clearing a wedged holder is exactly what lets the drain
    finish, but starting its queued successor would admit new work into a
    worker that is shutting down. The same flag skips nest-parent
    ``resume_of`` so a drain does not admit a harvest dispatch. The promote
    half also re-drives park auto-resume for rows refused on an earlier pass.
    """
    from services.git_integration_worker.cursor_sdk_gate import (
        reclaim_cross_lane_phantom_holders,
    )
    from services.git_integration_worker.cursor_sdk_land_lease import (
        reap_stale_land_leases,
    )

    reclaimed = await reclaim_cross_lane_phantom_holders()
    if reclaimed:
        logger.info("cross-lane phantom gate holders reclaimed=%s", reclaimed)
    await asyncio.to_thread(reap_stale_land_leases)
    cfg = worker_cfg or _CONFIG
    sweep = await asyncio.to_thread(
        reap_orphan_worktrees,
        source_repo=cfg.source_repo,
        worktree_root=cfg.worktree_root,
    )
    if sweep.reaped:
        logger.info(
            "orphan worktree reaper reaped=%d salvaged=%d branches_retained=%d "
            "branches_gc=%d stale_metadata_pruned=%s",
            sweep.reaped,
            sweep.salvaged,
            sweep.branches_retained,
            sweep.branches_gc,
            sweep.stale_metadata_pruned,
        )
    ledger = CursorDispatchLedger.instance()
    from services.git_integration_worker.cursor_sdk_work_claim import expire_claims

    expired_claims = await asyncio.to_thread(expire_claims)
    if expired_claims:
        logger.info("claim expiry cancelled=%d", len(expired_claims))
    orphan_ids = await asyncio.to_thread(
        ledger.orphan_holders,
        threshold_s=_STALE_LEASE_S,
        dead_run_grace_s=_DEAD_RUN_GRACE_S,
        worker_instance=controller.worker_id,
        arming_timeout_s=_SDK_ARM_TIMEOUT_S,
    )
    repos: set[str] = set()
    for dispatch_id in orphan_ids:
        orphan_row = await asyncio.to_thread(
            load_ledger_row, ledger, dispatch_id=dispatch_id
        )
        reclaimed = await reclaim_orphan_holder(
            ledger,
            dispatch_id=dispatch_id,
            controller=controller,
            cfg=cfg,
            reap_only=reap_only,
        )
        # Admitted resume owns the lease. A refusal cancels the row first,
        # so ledger status is not the gate — ``resume_admitted`` is.
        if reclaimed.resume_admitted or not reclaimed.lease_key:
            continue
        lease_key = reclaimed.lease_key
        repos.add(lease_key)
        prune_result = await asyncio.to_thread(
            salvage_restart_survivor_worktree,
            dispatch_id=dispatch_id,
            source_repo=cfg.source_repo,
        )
        if prune_result.pruned and (
            prune_result.salvaged or prune_result.branch_retained
        ):
            logger.info(
                "stale-lease survivor worktree salvaged dispatch_id=%s "
                "salvaged=%s branch_retained=%s",
                dispatch_id,
                prune_result.salvaged,
                prune_result.branch_retained,
            )
        if orphan_row is not None and not terminal_emitted(dispatch_id):
            emit_restart_survivor_terminal(orphan_row, bridge_aborted=False)
        emit_write_lease_released(
            dispatch_id=dispatch_id,
            source_repo=lease_key,
            stale=True,
        )
    if reap_only:
        return
    await _resume_parked_rows(
        controller=controller, cfg=cfg, code_version=code_version or "unknown"
    )
    await _resume_await_reply_rows(
        controller=controller, cfg=cfg, code_version=code_version or "unknown"
    )
    for lease_key in repos:
        await _promote_queued_for_lease(
            lease_key=lease_key,
            controller=controller,
            request=None,
        )
    for lease_key in await asyncio.to_thread(queue_stall_lease_keys, ledger):
        emit_write_lease_queue_stalled(source_repo=lease_key)
    from services.git_integration_worker.conductor_hop_watchdog import (
        sweep_density_harness_steers,
    )
    from services.git_integration_worker.cursor_sdk_closeout.conductor_hop_watchdog import (
        sweep_conductor_hop_watchdog,
    )

    await asyncio.to_thread(sweep_density_harness_steers, ledger)
    await sweep_conductor_hop_watchdog(ledger)


async def frontier_registry_reaper(app: FastAPI) -> None:
    """Fail frontier registry rows past TTL on an independent sweep clock.

    Does not consult ``admission_controller`` or ``reconcile_stale_leases`` so a
    hung stale-lease reconcile cannot starve the backstop reaper.
    """
    from datetime import UTC, datetime

    from services.git_integration_worker.cursor_sdk_work_registry_admit import (
        reap_stale_frontier_registry_rows,
    )

    last_stall_warn_monotonic = 0.0
    while True:
        await asyncio.sleep(_STALE_SWEEP_S)
        started = getattr(app.state, "stale_lease_sweep_started_at", None)
        finished = getattr(app.state, "stale_lease_sweep_finished_at", None)
        if started is not None:
            now = datetime.now(UTC)
            reconcile_open = finished is None or finished < started
            age_s = (now - started).total_seconds()
            if reconcile_open and age_s > 10 * _STALE_SWEEP_S:
                if time.monotonic() - last_stall_warn_monotonic >= 600.0:
                    logger.warning(
                        "stale-lease reconcile stalled: started=%s finished=%s",
                        started,
                        finished,
                    )
                    last_stall_warn_monotonic = time.monotonic()
        try:
            reaped = await asyncio.to_thread(reap_stale_frontier_registry_rows)
        except Exception as exc:  # reaper must never kill the worker
            logger.warning("frontier registry reaper failed: %s", exc)
            continue
        if reaped:
            logger.info(
                "frontier registry reaper reaped n=%s ids=%s",
                len(reaped),
                reaped[:10],
            )


async def stale_lease_sweeper(app: FastAPI) -> None:
    """Background task started at worker lifespan."""
    from datetime import UTC, datetime

    while True:
        await asyncio.sleep(_STALE_SWEEP_S)
        controller = getattr(app.state, "admission_controller", None)
        if controller is None:
            continue
        app.state.stale_lease_sweep_started_at = datetime.now(UTC)
        try:
            await reconcile_stale_leases(
                controller,
                reap_only=controller.is_draining(),
                worker_cfg=getattr(app.state, "worker_config", None),
                code_version=getattr(app.state, "worker_version", None),
            )
        except Exception as exc:  # sweeper must never kill the worker
            logger.warning("stale-lease sweeper failed: %s", exc)
        finally:
            app.state.stale_lease_sweep_finished_at = datetime.now(UTC)


async def bridge_sweeper(app: FastAPI) -> None:
    """Collect aged cursor-sdk bridges that outlived their dispatch.

    Sole caller of the sweep, and it sleeps before the first pass on purpose.
    ``startup_ledger_reconcile`` looks like the natural home, but tests invoke
    that directly (``test_cursor_sdk_restart_orphan``), which would let a unit
    test kill bridge processes on the host.
    """
    from services.git_integration_worker import cursor_sdk_orphan

    while True:
        await asyncio.sleep(_BRIDGE_SWEEP_S)
        try:
            controller = getattr(app.state, "admission_controller", None)
            draining = controller.is_draining() if controller is not None else False
            min_age = cursor_sdk_orphan.sweep_min_age_s(restart_intent_pending=draining)
            result = await asyncio.to_thread(
                cursor_sdk_orphan.sweep_unowned_bridges,
                min_age_s=min_age,
            )
            stale_result = await asyncio.to_thread(
                cursor_sdk_orphan.sweep_stale_terminal_bridges,
            )
        except Exception as exc:  # sweeper must never kill the worker
            logger.warning("bridge sweeper failed: %s", exc)
            continue
        if (
            result.killed
            or result.kill_failed
            or stale_result.killed
            or stale_result.kill_failed
        ):
            logger.info(
                "bridge sweep scanned=%d killed=%s kill_failed=%s "
                "stale_scanned=%d stale_killed=%s stale_kill_failed=%s",
                result.scanned,
                result.killed,
                result.kill_failed,
                stale_result.scanned,
                stale_result.killed,
                stale_result.kill_failed,
            )


def _row_hop_defers_link_terminate(
    *,
    hop_terminal: str,
    closeout_body: str,
    record_json: str | None,
) -> bool:
    """True when ROW_HOP closeout must keep the bus link open for successor admit."""
    if hop_terminal != "completed":
        return False
    if not record_json:
        return False
    try:
        data = json.loads(record_json)
    except json.JSONDecodeError:
        return False
    if not isinstance(data, dict):
        return False
    tokens = data.get("closeout_stop_tokens") or []
    if "ROW_HOP" not in tokens:
        return False
    if hop_fields_from_record_json(record_json).get("hop_successor"):
        return False
    if is_exit_persist_stop(closeout_body):
        return False
    return True


def _load_dispatch_record_json_sync(*, dispatch_id: str) -> str | None:
    ledger = CursorDispatchLedger.instance()
    with ledger._connect() as conn:
        row = conn.execute(
            "SELECT record_json FROM cursor_sdk_dispatches WHERE dispatch_id=?",
            (dispatch_id,),
        ).fetchone()
    if row is None:
        return None
    return row["record_json"]


async def _terminate_link(
    bus: CursorBusClient,
    *,
    thread_id: str,
    terminal_status: str,
    execution_id: str | None = None,
) -> None:
    result = await bus.terminate_dispatch(
        thread_id=thread_id,
        terminal_status=terminal_status,
        execution_id=execution_id,
    )
    if result.status_code >= 400:
        logger.error(
            "cursor bus terminate failed: status=%s body=%s",
            result.status_code,
            result.body,
        )


async def _emergency_orphan_link_terminate(
    *,
    dispatch_id: str,
    controller: WorkAdmissionController,
) -> None:
    """Terminate the bus link when a gated coro escaped without finalize (O14 ghost)."""
    ledger = CursorDispatchLedger.instance()
    row = await asyncio.to_thread(load_ledger_row, ledger, dispatch_id=dispatch_id)
    if row is None or not row.thread_id:
        return
    execution_id = row.execution_id or dispatch_id
    bus = CursorBusClient()
    await _terminate_link(
        bus,
        thread_id=row.thread_id,
        terminal_status="failed",
        execution_id=execution_id,
    )
    await _mark_terminal_and_promote(
        dispatch_id=dispatch_id,
        terminal_status="failed",
        controller=controller,
        emit_tag="CURSOR_SDK_ESCAPE_ORPHAN",
    )


async def _deliver_sdk_closeout(
    *,
    req: CursorDispatchRequest,
    source_repo: Path,
    binding: CaptureBinding | None = None,
    outcome: SdkRunOutcome,
    degraded_reason: str | None,
    bus: CursorBusClient,
    reply_to: str,
    work_item_ref: str | None,
    controller: WorkAdmissionController,
    packet_text: str = "",
    land_text: str | None = None,
    deliverables_expected: bool = False,
    residual_expected_paths: tuple[str, ...] = (),
    extra_deviations: tuple[str, ...] = (),
    worktree_isolated: bool = False,
) -> None:
    from services.git_integration_worker.cursor_sdk_closeout.conductor_closeout_pager import (
        page_conductor_silence,
    )
    from services.git_integration_worker.cursor_sdk_packet import (
        infer_contract_from_text,
    )

    wire_contract = infer_contract_from_text(packet_text or "")
    await page_conductor_silence(
        degraded_reason=degraded_reason,
        nest_under=req.nest_under,
        dispatch_id=req.dispatch_id,
        thread_id=req.thread_id,
        is_conductor=(wire_contract == "conductor"),
    )
    baseline = await asyncio.to_thread(
        CursorDispatchLedger.instance().read_wt_baseline,
        dispatch_id=req.dispatch_id,
    )
    delivery = await prepare_closeout_delivery_async(
        source_repo=source_repo,
        binding=binding,
        dispatch_id=req.dispatch_id,
        outcome=outcome,
        degraded_reason=degraded_reason,
        thread_id=req.thread_id,
        work_item_ref=work_item_ref,
        baseline=baseline,
        packet_text=packet_text or None,
        land_text=land_text,
        deliverables_expected=deliverables_expected,
        residual_expected_paths=residual_expected_paths,
        execution_id=req.execution_id,
        extra_deviations=extra_deviations,
        worktree_isolated=worktree_isolated,
        resolved_model=req.model,
    )
    try:
        record_json_raw = await asyncio.to_thread(
            _load_dispatch_record_json_sync, dispatch_id=req.dispatch_id
        )
        if record_json_raw:
            try:
                record_data = json.loads(record_json_raw)
            except json.JSONDecodeError:
                record_data = {}
            if isinstance(record_data, dict):
                readback = model_readback_from_record(record_data)
                if readback is not None:
                    merged_body = merge_model_readback_into_closeout_body(
                        delivery.body,
                        model_requested=readback["model_requested"],
                        model_observed=readback["model_observed"],
                        model_observed_source=str(readback["model_observed_source"]),
                    )
                    if merged_body != delivery.body:
                        from services.git_integration_worker.cursor_sdk_closeout.closeout_records import (
                            CloseoutDelivery,
                        )

                        delivery = CloseoutDelivery(
                            body=merged_body,
                            sidecar_ref=delivery.sidecar_ref,
                            sidecar_path=delivery.sidecar_path,
                            full_result_bytes=len(merged_body.encode("utf-8")),
                            closeout_status=delivery.closeout_status,
                        )
    except Exception:
        logger.exception(
            "cursor sdk closeout model readback merge failed dispatch_id=%s",
            req.dispatch_id,
        )
    from services.git_integration_worker.cursor_sdk_closeout.liaison_successor_checkout import (
        apply_liaison_successor_checkout_refusal,
    )

    # Closeout already shows whether a commit reached the checkout. A liaison
    # successor (contract=none, caller=liaison-ticker) that shows one is refused
    # here — after that evidence, before the hop is marked completed.
    refused_body, refusal = apply_liaison_successor_checkout_refusal(
        delivery.body,
        caller_agent=req.caller_agent,
        contract=req.handoff_contract,
    )
    if refusal is not None:
        from implement_admission.spec import CloseoutStatus

        from services.git_integration_worker.cursor_sdk_closeout.closeout_records import (
            CloseoutDelivery,
        )

        delivery = CloseoutDelivery(
            body=refused_body,
            sidecar_ref=delivery.sidecar_ref,
            sidecar_path=delivery.sidecar_path,
            full_result_bytes=delivery.full_result_bytes,
            closeout_status=CloseoutStatus.FAILED,
        )
        degraded_reason = refusal
    run_outcome = resolve_run_outcome_label(degraded_reason)
    if delivery.closeout_status.value == "failed":
        run_outcome = "degraded"
    elif delivery.closeout_status.value == "partial" and degraded_reason:
        run_outcome = "degraded"
    duration_s = outcome.duration_ms / 1000.0
    completed_reasons = list(
        merge_degraded_reasons(degraded_reason, *outcome.degraded_reasons)
    )
    captured_provider_error_class = provider_error_class(outcome.provider_error or "")
    envelope_request_id = resolve_envelope_request_id(
        dispatch_id=req.dispatch_id,
        explicit_request_id=req.request_id,
    )
    from systems.frontier_consult.story_wire import build_association_envelope

    association = build_association_envelope(
        purpose_body=packet_text or req.message,
        caller_agent=req.caller_agent,
        request_id=envelope_request_id,
        dispatch_id=req.dispatch_id,
        packet_path=req.packet_path,
    )
    association_fields = {
        "asked_by": association.asked_by,
        "purpose": association.purpose,
        "story_id": association.story_id,
        "admitted_via": req.admitted_via,
    }

    closeout_contract = sdk_contract_or_missing(req.handoff_contract)
    from systems.frontier_consult.cursor_sdk_role_delivery import closeout_for_job

    shaped = closeout_for_job(closeout_contract, delivery.body)
    if shaped != delivery.body:
        from services.git_integration_worker.cursor_sdk_closeout.closeout_records import (
            CloseoutDelivery,
        )

        delivery = CloseoutDelivery(
            body=shaped,
            sidecar_ref=delivery.sidecar_ref,
            sidecar_path=delivery.sidecar_path,
            full_result_bytes=len(shaped.encode("utf-8")),
            closeout_status=delivery.closeout_status,
        )
    try:
        from services.git_integration_worker.cursor_sdk_steer_inject import (
            apply_steer_undelivered_closeout,
        )

        steered_body = await asyncio.to_thread(
            apply_steer_undelivered_closeout,
            delivery.body,
            dispatch_id=req.dispatch_id,
        )
    except Exception:
        logger.exception(
            "steer undelivered closeout failed dispatch=%s",
            req.dispatch_id,
        )
        steered_body = delivery.body
    if steered_body != delivery.body:
        from services.git_integration_worker.cursor_sdk_closeout.closeout_records import (
            CloseoutDelivery,
        )

        delivery = CloseoutDelivery(
            body=steered_body,
            sidecar_ref=delivery.sidecar_ref,
            sidecar_path=delivery.sidecar_path,
            full_result_bytes=len(steered_body.encode("utf-8")),
            closeout_status=delivery.closeout_status,
        )
    closeout_reply_kwargs = {
        "thread_id": req.thread_id,
        "to_agent": reply_to,
        "from_agent": "cursor-sdk",
        "subject": build_sdk_closeout_subject(req, contract=closeout_contract),
        "body": delivery.body,
        "allow_long_body": True,
    }
    bus_result = await bus.reply(**closeout_reply_kwargs)
    for backoff_s in _CLOSEOUT_BUS_REPLY_BACKOFF_S:
        if bus_result.status_code < 400:
            break
        if not terminal_post_retryable(bus_result.status_code):
            break
        logger.warning(
            "cursor bus reply failed (retryable): status=%s — retry in %.0fs",
            bus_result.status_code,
            backoff_s,
        )
        await asyncio.sleep(backoff_s)
        bus_result = await bus.reply(**closeout_reply_kwargs)

    if bus_result.status_code < 400:
        # model_knobs_requested: emitted ModelSelection.params (or rebuild at
        # closeout); queued/dispatched stamps use the same build path at admit.
        # Missing SDK requestId is an observability gap (R F-1), not a crash.
        # Emit with request_id_source=absent + degrade token so fleet join stays
        # diagnosable without aborting an otherwise successful closeout.
        if outcome.sdk_request_id is None:
            if "sdk_request_id_absent" not in completed_reasons:
                completed_reasons.append("sdk_request_id_absent")
            logger.warning(
                "cursor sdk completed without sdk_request_id: dispatch_id=%s "
                "request_id_source=%s",
                req.dispatch_id,
                outcome.request_id_source or "absent",
            )
        emit_sdk_worker_completed(
            dispatch_id=req.dispatch_id,
            thread_id=req.thread_id,
            execution_id=req.execution_id,
            duration_s=duration_s,
            tool_call_count=outcome.tool_call_count,
            result_bytes=delivery.full_result_bytes,
            outcome=resolve_completion_outcome(
                run_outcome=run_outcome, delivery_ok=True
            ),
            resolved_model=req.model,
            model_knobs_requested=_stamp_model_knobs_from_outcome(
                outcome, req.model, req.model_knobs
            ),
            usage=outcome.usage,
            usage_capture_status=outcome.usage_capture_status,
            request_id=envelope_request_id,
            sdk_request_id=outcome.sdk_request_id,
            request_id_source=outcome.request_id_source or "absent",
            sdk_run_id=outcome.sdk_run_id,
            sdk_agent_id=outcome.sdk_agent_id,
            degraded_reasons=completed_reasons,
            provider_error_class=captured_provider_error_class,
            **_outcome_stream_event_fields(outcome),
            **association_fields,
        )
        turn_number = extract_turn_number(bus_result.body)
        # friction 37490: trigger can raise (json.loads before its inner try);
        # a non-terminal dispatch is worse than a missed Stargate POST.
        try:
            await emit_implement_closeout_trigger(
                body_json=delivery.body,
                source_ref=normalize_closeout_source_ref(
                    work_item_ref or delivery.sidecar_ref
                ),
                idempotency_key=build_closeout_idempotency_key(
                    execution_id=req.execution_id,
                    thread_id=req.thread_id,
                    turn_number=turn_number,
                ),
            )
        except Exception:  # noqa: BLE001 — closeout always marks terminal
            logger.exception(
                "emit_implement_closeout_trigger raised dispatch=%s",
                req.dispatch_id,
            )
        hop_terminal = "failed" if refusal is not None else "completed"
        # friction 37488: Exception swallow lives inside the merge function.
        await asyncio.to_thread(
            merge_conductor_closeout_hop_authority,
            dispatch_id=req.dispatch_id,
            closeout_body=outcome.body,
            thread_id=req.thread_id,
            closeout_turn=turn_number,
        )
        # friction 34156: park columns before terminal mark so resume_retain is
        # stamped and the bus link can stay open (D3). Import + hook are inside
        # the try so an ImportError cannot skip the terminal mark (1c / F1).
        await_parked = False
        try:
            from services.git_integration_worker.cursor_sdk_await_reply import (
                announce_await_parked,
                maybe_await_park_at_terminal,
                resume_await_parked_dispatches,
            )

            await_parked = await maybe_await_park_at_terminal(
                dispatch_id=req.dispatch_id,
                thread_id=req.thread_id,
                execution_id=req.execution_id,
                bus=bus,
            )
        except Exception:  # noqa: BLE001 — F1: closeout always marks terminal
            logger.exception(
                "await_cdp_reply park hook raised dispatch=%s", req.dispatch_id
            )
            await_parked = False
        registry_work_status = (
            "landed"
            if refusal is None and delivery.closeout_status.value == "complete"
            else (
                "partial"
                if delivery.closeout_status.value == "partial"
                else "abandoned"
            )
        )
        await _mark_terminal_and_promote(
            dispatch_id=req.dispatch_id,
            terminal_status=hop_terminal,
            controller=controller,
            emit_tag=(
                "CURSOR_CLOSEOUT_REFUSED"
                if refusal is not None
                else "CURSOR_CLOSEOUT_COMPLETED"
            ),
            registry_work_status=registry_work_status,
            memo_facts={
                "emit_tag": (
                    "CURSOR_CLOSEOUT_REFUSED"
                    if refusal is not None
                    else "CURSOR_CLOSEOUT_COMPLETED"
                ),
                "closeout_status": (
                    "refused" if refusal is not None else delivery.closeout_status.value
                ),
                "turn": turn_number,
                "sidecar_ref": delivery.sidecar_ref,
            },
        )
        record_json = await asyncio.to_thread(
            _load_dispatch_record_json_sync, dispatch_id=req.dispatch_id
        )
        if await_parked:
            # Awareness after terminal mark so a hung bus.reply cannot block it.
            try:
                await announce_await_parked(
                    dispatch_id=req.dispatch_id,
                    thread_id=req.thread_id,
                    bus=bus,
                )
            except Exception:  # noqa: BLE001 — best-effort
                logger.exception(
                    "await_cdp_reply announce failed dispatch=%s", req.dispatch_id
                )
            # R1: replies already on the bus but never received → resume now.
            # Scope to this dispatch; use the worker's real code_version (F7).
            try:
                from services.git_integration_worker.app import _resolve_version

                closeout_code_version = _resolve_version()
            except Exception:  # noqa: BLE001
                closeout_code_version = "unknown"
            try:
                await resume_await_parked_dispatches(
                    cfg=_CONFIG,
                    controller=controller,
                    code_version=closeout_code_version,
                    bus=bus,
                    parent_dispatch_id=req.dispatch_id,
                )
            except Exception:  # noqa: BLE001 — tick will retry
                logger.exception(
                    "await-reply immediate resume failed dispatch=%s",
                    req.dispatch_id,
                )
        elif not _row_hop_defers_link_terminate(
            hop_terminal=hop_terminal,
            closeout_body=outcome.body,
            record_json=record_json,
        ):
            await _terminate_link(
                bus,
                thread_id=req.thread_id,
                terminal_status=hop_terminal,
                execution_id=req.execution_id,
            )
        if closeout_qualifies_for_resume_retain(
            closeout_body=delivery.body,
        ):
            await asyncio.to_thread(persist_resume_retain, dispatch_id=req.dispatch_id)
        return

    logger.error(
        "cursor bus reply failed: status=%s body=%s",
        bus_result.status_code,
        bus_result.body,
    )
    emit_sdk_worker_delivery_failed(
        dispatch_id=req.dispatch_id,
        thread_id=req.thread_id,
        execution_id=req.execution_id,
        status_code=bus_result.status_code,
        result_bytes=delivery.full_result_bytes,
        sidecar_ref=delivery.sidecar_ref,
    )
    fallback_body = format_delivery_fallback_body(
        status_code=bus_result.status_code,
        sidecar_ref=delivery.sidecar_ref,
        result_bytes=delivery.full_result_bytes,
    )
    await bus.reply(
        thread_id=req.thread_id,
        to_agent=reply_to,
        from_agent="cursor-sdk",
        subject=f"cursor-sdk dispatch {req.dispatch_id} DELIVERY FAILED",
        body=fallback_body,
    )
    emit_sdk_worker_completed(
        dispatch_id=req.dispatch_id,
        thread_id=req.thread_id,
        execution_id=req.execution_id,
        duration_s=duration_s,
        tool_call_count=outcome.tool_call_count,
        result_bytes=delivery.full_result_bytes,
        outcome=resolve_completion_outcome(run_outcome=run_outcome, delivery_ok=False),
        resolved_model=req.model,
        model_knobs_requested=_stamp_model_knobs_from_outcome(
            outcome, req.model, req.model_knobs
        ),
        usage=outcome.usage,
        usage_capture_status=outcome.usage_capture_status,
        request_id=envelope_request_id,
        sdk_request_id=outcome.sdk_request_id,
        request_id_source=outcome.request_id_source or "absent",
        sdk_run_id=outcome.sdk_run_id,
        sdk_agent_id=outcome.sdk_agent_id,
        degraded_reasons=completed_reasons,
        provider_error_class=captured_provider_error_class,
        **_outcome_stream_event_fields(outcome),
        **association_fields,
    )
    await _terminate_link(
        bus,
        thread_id=req.thread_id,
        terminal_status="failed",
        execution_id=req.execution_id,
    )
    await _mark_terminal_and_promote(
        dispatch_id=req.dispatch_id,
        terminal_status="failed",
        controller=controller,
        emit_tag="CURSOR_CLOSEOUT_DELIVERY_FAILED",
        memo_facts={
            "emit_tag": "CURSOR_CLOSEOUT_DELIVERY_FAILED",
            "closeout_status": "delivery_failed",
            "sidecar_ref": delivery.sidecar_ref,
        },
    )


async def _close_ticket_after(
    coro: Awaitable[None], *, controller: WorkAdmissionController, op_id: str
) -> None:
    """Run a gated dispatch coro, then close its admission ticket on-loop.

    The ticket is closed only after ``coro`` has fully completed — i.e. after the
    dispatch's ``ledger.mark_terminal`` on whichever path it exits — so the
    recomputed ``active_count`` no longer counts this dispatch and a 1->0
    transition emits ``git_worker.drain.completed`` exactly once. This runs as the
    body of the tracked dispatch task, so the close always happens on the loop.
    The ledger already holds the authoritative terminal status; the ticket's
    status is a cosmetic close marker.
    """
    try:
        await coro
    except BaseException:  # noqa: BLE001
        # Defense in depth: the gated coro finalizes its own failures; anything
        # escaping here would otherwise be swallowed by the tracked task with no
        # log (especially CancelledError), reproducing the silent-orphan signature.
        logger.exception("cursor sdk dispatch coro escaped finalize: op_id=%s", op_id)
        await _emergency_orphan_link_terminate(
            dispatch_id=op_id,
            controller=controller,
        )
        raise
    finally:
        controller.close_ticket(op_id, terminal_status="closed")
        stop_closeout_heartbeat(op_id)


async def _run_sdk_dispatch_gated(
    *,
    req: CursorDispatchRequest,
    ctx: SdkDispatchContext,
    bus: CursorBusClient,
    controller: WorkAdmissionController,
    worktree_isolated: bool = False,
) -> None:
    reply_to = req.caller_agent or "dispatch"
    contract = (req.handoff_contract or "none").lower()
    outer_timeout_s = _outer_idle_budget_s(contract=contract)
    gate_loop = asyncio.get_running_loop()
    capacity_lane = sdk_dispatch_lane(
        caller_agent=req.caller_agent,
        dispatch_id=req.dispatch_id,
    )
    capacity_wait_emitted = False

    def _emit_capacity_wait() -> None:
        nonlocal capacity_wait_emitted
        if capacity_wait_emitted:
            return
        capacity_wait_emitted = True
        association = build_dispatch_association_fields(
            req=req,
            packet_text=_read_packet_text(req, ctx.hub)
            if req.packet_path
            else (req.message or ""),
        )
        emit_sdk_worker_queued(
            dispatch_id=req.dispatch_id,
            thread_id=req.thread_id,
            source_repo=str(ctx.hub.resolve()),
            queue_position=None,
            execution_id=req.execution_id,
            resolved_model=req.model,
            admitted_via=req.admitted_via,
            asked_by=association["asked_by"],
            purpose=association["purpose"],
            story_id=association["story_id"],
            queued_on=f"capacity:{capacity_lane}",
        )

    # Acquire slot before spawning — released inside _run_sdk_sync finally block.
    # Bounded: everything below (including the outer watchdog) is downstream of
    # this await, so an unbounded wait here is unobservable — no heartbeat row,
    # no timeout event, no stale reap. Fail the dispatch instead of wedging the
    # write lease.
    try:
        await acquire_sdk_dispatch_slot(
            dispatch_id=req.dispatch_id,
            caller_agent=req.caller_agent,
            timeout=_SDK_SLOT_ACQUIRE_TIMEOUT_S,
            on_wait=_emit_capacity_wait,
        )
    except SdkSlotAcquireStallError as exc:
        logger.error(
            "cursor sdk capacity slot stalled on cross-lane phantom holder(s): "
            "dispatch_id=%s lane=%s waited=%.0fs misplaced=%s gate=%s",
            req.dispatch_id,
            exc.lane,
            exc.waited_s,
            exc.misplaced_holders,
            exc.gate_stats,
        )
        await _finalize_failed(
            req=req,
            bus=bus,
            reply_to=reply_to,
            controller=controller,
            code="CURSOR_SDK_SLOT_ACQUIRE_STALL",
            message=str(exc),
            subject_suffix="FAILED (slot acquire stall — cross-lane gate holder)",
            error="capacity slot acquire stall",
            retryable=True,
            data={
                "gate": exc.gate_stats,
                "lane": exc.lane,
                "misplaced_holders": exc.misplaced_holders,
            },
        )
        return
    except TimeoutError:
        logger.error(
            "cursor sdk capacity slot unavailable to the ledger's lease holder: "
            "dispatch_id=%s waited=%.0fs gate=%s",
            req.dispatch_id,
            _SDK_SLOT_ACQUIRE_TIMEOUT_S,
            sdk_dispatch_gate_stats(),
        )
        await _finalize_failed(
            req=req,
            bus=bus,
            reply_to=reply_to,
            controller=controller,
            code="CURSOR_SDK_SLOT_ACQUIRE_TIMEOUT",
            message=(
                "cursor-sdk dispatch holds the ledger write lease but could not "
                f"acquire the capacity slot within {_SDK_SLOT_ACQUIRE_TIMEOUT_S:.0f}s"
            ),
            subject_suffix="FAILED (slot acquire timeout)",
            error="capacity slot acquire timeout",
            retryable=True,
            data={"gate": sdk_dispatch_gate_stats()},
        )
        return

    # Friction 23001: capture the implement wt baseline here — after the FIFO
    # slot is held (predecessor edits are included) and off the admission HTTP
    # request path (caller gets 200/202 immediately; no Stargate read-timeout
    # 599 on slow dirty-checkout baselines).
    # Operator implement maps to handoff_contract pure-mechanical
    # (wire_map.derive_contract); both need admit_head for lane git_refs.
    if ctx.handoff_contract in (
        "implement",
        "pure-mechanical",
    ) or not _effective_read_only(req, ctx.handoff_contract):
        baseline_map = await asyncio.to_thread(
            capture_wt_baseline_with_hashes,
            ctx.workspace_root,
            mount_root=ctx.capture_binding.mount_root,
            repo_roots=ctx.capture_binding.repo_roots,
        )
        if baseline_map is not None:
            await asyncio.to_thread(
                CursorDispatchLedger.instance().set_wt_baseline,
                dispatch_id=req.dispatch_id,
                wt_baseline=json.dumps(baseline_map),
            )

    prompt = _resolve_prompt(
        req,
        ctx.hub,
        lane_worktree=(
            ctx.dispatch_workspace if wire_lane_explicit(req) == "B" else None
        ),
        ctx=ctx,
    )
    from services.git_integration_worker.cursor_sdk_gate import (
        release_sdk_dispatch_slot,
    )
    from services.git_integration_worker.cursor_sdk_prompt_expand import (
        maybe_expand_giw_prompt,
    )

    expand_result = await maybe_expand_giw_prompt(
        req,
        prompt,
        handoff_contract=ctx.handoff_contract,
        resolved_model=req.model,
    )
    if expand_result.skip_dispatch:
        await release_sdk_dispatch_slot(dispatch_id=req.dispatch_id)
        consume_payload = {
            "consume_branch": (
                expand_result.decision.branch.value if expand_result.decision else None
            ),
            "task_prime": expand_result.prompt,
        }
        if expand_result.decision is not None:
            consume_payload["consume_reason"] = expand_result.decision.reason
        if expand_result.consume_advisory:
            consume_payload["consume_advisory"] = True
        if expand_result.activation_envelope:
            consume_payload["activation"] = {
                "kind": "prompt_expand_consume",
                "headers": dict(expand_result.activation_envelope),
            }
        await bus.reply(
            thread_id=req.thread_id,
            to_agent=reply_to,
            from_agent="cursor-sdk",
            subject=f"cursor-sdk dispatch {req.dispatch_id} CONSUME",
            body=f"```json\n{json.dumps(consume_payload, indent=2)}\n```",
        )
        await _terminate_link(
            bus,
            thread_id=req.thread_id,
            terminal_status="completed",
            execution_id=req.execution_id,
        )
        await _mark_terminal_and_promote(
            dispatch_id=req.dispatch_id,
            terminal_status="completed",
            controller=controller,
            emit_tag="CURSOR_PROMPT_EXPAND_CONSUME",
        )
        return
    from consult_substrate_notice import apply_substrate_notice_if_warranted

    prompt = apply_substrate_notice_if_warranted(
        expand_result.prompt,
        ctx.handoff_contract,
        req.handoff_contract,
        getattr(req, "operator_contract", None),
    )

    from reasoning_posture_contracts import resolve_delegation_tier

    delegation_tier = resolve_delegation_tier(
        ctx.handoff_contract,
        model=req.model,
        nest_under=req.nest_under,
        lane=ctx.lane,
    )
    live_counter = _LiveToolCallCounter()
    worker_task = controller.create_tracked_task(
        asyncio.to_thread(
            _run_sdk_sync,
            ctx=ctx,
            prompt=prompt,
            config_model_id=req.model,
            selection_overrides=req.model_knobs,
            resolved_model=req.model,
            execution_id=req.execution_id,
            gate_loop=gate_loop,
            live_counter=live_counter,
            skills=req.skills,
            delegation_tier=delegation_tier,
            admitted_via=req.admitted_via,
        ),
        op_id=f"{req.dispatch_id}:worker",
    )

    def _idle_budget() -> float:
        if (
            req.admitted_via == "giw_park_resume"
            and not live_counter.had_successful_tool_call()
        ):
            return min(resume_no_toolcall_budget_s(), outer_timeout_s)
        return outer_timeout_s

    timed_out = await _idle_deadline_wait(
        worker_task,
        live_counter=live_counter,
        idle_budget_s=outer_timeout_s,
        budget_fn=_idle_budget,
    )

    if timed_out and park_mark(req.dispatch_id) is not None:
        # A park cancelled the run right as the idle deadline fired; the cancel
        # unblocks the worker thread within seconds, so give the parked path
        # precedence over the orphan/timeout path.
        done, _ = await asyncio.wait({worker_task}, timeout=_SDK_IDLE_WAIT_SLICE_S)
        timed_out = not done

    if not timed_out and park_mark(req.dispatch_id) is not None:
        park_outcome: SdkRunOutcome | None = None
        park_exc: BaseException | None = None
        try:
            park_outcome = worker_task.result()
        except BaseException as exc:  # noqa: BLE001 — a cancelled stream may raise
            park_exc = exc
        mark = park_mark(req.dispatch_id)
        assert mark is not None
        if mark.mode == "discard":
            await finalize_discarded(
                req=req,
                source_repo=ctx.hub,
                bus=bus,
                reply_to=reply_to,
                controller=controller,
                mark=mark,
                outcome=park_outcome,
                exc=park_exc,
            )
        else:
            await finalize_parked(
                req=req,
                source_repo=ctx.hub,
                bus=bus,
                reply_to=reply_to,
                controller=controller,
                mark=mark,
                outcome=park_outcome,
                exc=park_exc,
            )
        return

    if timed_out:
        since_last_progress_s = live_counter.since_last_progress_s()
        tool_call_count = live_counter.value()
        park_fast = (
            req.admitted_via == "giw_park_resume"
            and not live_counter.had_successful_tool_call()
        )
        fail_budget_s = (
            min(resume_no_toolcall_budget_s(), outer_timeout_s)
            if park_fast
            else outer_timeout_s
        )
        progress = run_progress_fields(
            first_toolcall_s=live_counter.first_toolcall_s(),
            stream_tool_call_count=tool_call_count,
            admitted_via=req.admitted_via,
            mcp_handshake=live_counter.handshake_state(),
        )
        if park_fast:
            fail_code = "CURSOR_SDK_RESUME_NO_TOOLCALL"
            fail_message = format_park_resume_failure_message(
                kind="no_toolcall",
                since_last_progress_s=since_last_progress_s,
                budget_s=fail_budget_s,
                first_toolcall_s=live_counter.first_toolcall_s(),
                mcp_handshake=str(progress["mcp_handshake"]),
                admitted_via="giw_park_resume",
            )
            fail_subject = "FAILED (resume no toolcall)"
        else:
            fail_code = "CURSOR_SDK_TIMEOUT"
            fail_message = (
                f"cursor-sdk dispatch idle timeout: no successful tool call "
                f"for {since_last_progress_s:.0f}s (budget {fail_budget_s:.0f}s)"
            )
            fail_subject = "FAILED (timeout)"
        # Do NOT cancel worker_task. The thread is non-cancellable and owns the
        # gate slot until its finally block runs release_sdk_dispatch_slot_sync.
        # Mark orphaned first so heartbeats stop misleading observability, then
        # hard-kill the bridge — active tool legs reset the httpx read deadline
        # so read-timeout alone may never unblock (friction 23851).
        orphan_client = mark_dispatch_orphaned(dispatch_id=req.dispatch_id)
        emit_sdk_worker_timeout(
            dispatch_id=req.dispatch_id,
            thread_id=req.thread_id,
            execution_id=req.execution_id,
            resolved_model=req.model,
            timeout_s=fail_budget_s,
            since_last_progress_s=since_last_progress_s,
            tool_call_count=tool_call_count,
        )
        bridge_aborted = await asyncio.to_thread(
            abort_orphaned_bridge,
            dispatch_id=req.dispatch_id,
            client=orphan_client,
        )
        emit_sdk_worker_orphaned(
            dispatch_id=req.dispatch_id,
            thread_id=req.thread_id,
            execution_id=req.execution_id,
            resolved_model=req.model,
            timeout_s=fail_budget_s,
            bridge_aborted=bridge_aborted,
            since_last_progress_s=since_last_progress_s,
        )
        worker_task.add_done_callback(
            lambda fut: logger.warning(
                "late cursor-sdk worker completed after timeout: dispatch_id=%s "
                "bridge_aborted=%s exc=%r",
                req.dispatch_id,
                bridge_aborted,
                fut.exception() if fut.done() and not fut.cancelled() else None,
            )
        )
        if tool_call_count > 0:
            from services.git_integration_worker.cursor_sdk_closeout.bridge_death_harvest import (
                emit_partial_harvest_on_bridge_death,
            )

            await asyncio.to_thread(
                emit_partial_harvest_on_bridge_death,
                req.dispatch_id,
                tool_call_count=tool_call_count,
                last_tools=[],
                cortex_writes_observed=[],
                thread_id=req.thread_id,
                forensics={
                    "cause": "outer_idle_timeout",
                    "since_last_progress_s": since_last_progress_s,
                    "timeout_s": fail_budget_s,
                    **progress,
                },
            )
        env = error_envelope(
            code=fail_code,
            message=fail_message,
            source="gateway",
            data=progress,
        )
        await _terminate_link(
            bus,
            thread_id=req.thread_id,
            terminal_status="failed",
            execution_id=req.execution_id,
        )
        await bus.reply(
            thread_id=req.thread_id,
            to_agent=reply_to,
            from_agent="cursor-sdk",
            subject=f"cursor-sdk dispatch {req.dispatch_id} {fail_subject}",
            body=f"```json\n{json.dumps(env, indent=2)}\n```",
        )
        await asyncio.to_thread(persist_run_progress, req.dispatch_id, progress)
        await asyncio.to_thread(persist_timeout_retain, dispatch_id=req.dispatch_id)
        await _mark_terminal_and_promote(
            dispatch_id=req.dispatch_id,
            terminal_status="failed",
            controller=controller,
            emit_tag=fail_code,
        )
        return

    # Worker completed — slot already released by _run_sdk_sync finally block.
    try:
        outcome = worker_task.result()
    except CursorHomeConfigError as exc:
        logger.error(
            "cursor sdk home/auth config failed: dispatch_id=%s err=%s",
            req.dispatch_id,
            exc,
        )
        env = error_envelope(
            code="CURSOR_HOME_CONFIG", message=str(exc), source="gateway"
        )
        await _terminate_link(
            bus,
            thread_id=req.thread_id,
            terminal_status="failed",
            execution_id=req.execution_id,
        )
        await bus.reply(
            thread_id=req.thread_id,
            to_agent=reply_to,
            from_agent="cursor-sdk",
            subject=f"cursor-sdk dispatch {req.dispatch_id} FAILED (home/auth)",
            body=f"```json\n{json.dumps(env, indent=2)}\n```",
        )
        await _mark_terminal_and_promote(
            dispatch_id=req.dispatch_id,
            terminal_status="failed",
            controller=controller,
            emit_tag="CURSOR_HOME_CONFIG",
        )
        return
    except CursorVenvConfigError as exc:
        logger.error(
            "cursor sdk venv config failed: dispatch_id=%s err=%s", req.dispatch_id, exc
        )
        env = error_envelope(
            code="CURSOR_VENV_CONFIG", message=str(exc), source="gateway"
        )
        await _terminate_link(
            bus,
            thread_id=req.thread_id,
            terminal_status="failed",
            execution_id=req.execution_id,
        )
        await bus.reply(
            thread_id=req.thread_id,
            to_agent=reply_to,
            from_agent="cursor-sdk",
            subject=f"cursor-sdk dispatch {req.dispatch_id} FAILED (venv config)",
            body=f"```json\n{json.dumps(env, indent=2)}\n```",
        )
        await _mark_terminal_and_promote(
            dispatch_id=req.dispatch_id,
            terminal_status="failed",
            controller=controller,
            emit_tag="CURSOR_VENV_CONFIG",
        )
        return
    except WorktreeMintError as exc:
        logger.error(
            "cursor sdk lane worktree remint failed at spawn: dispatch_id=%s err=%s",
            req.dispatch_id,
            exc,
        )
        env = error_envelope(
            code="CURSOR_WORKTREE_MINT_FAILED",
            message=str(exc),
            source="gateway",
            retryable=getattr(exc, "retryable", True),
        )
        await _terminate_link(
            bus,
            thread_id=req.thread_id,
            terminal_status="failed",
            execution_id=req.execution_id,
        )
        await bus.reply(
            thread_id=req.thread_id,
            to_agent=reply_to,
            from_agent="cursor-sdk",
            subject=(f"cursor-sdk dispatch {req.dispatch_id} FAILED (worktree remint)"),
            body=f"```json\n{json.dumps(env, indent=2)}\n```",
        )
        await _mark_terminal_and_promote(
            dispatch_id=req.dispatch_id,
            terminal_status="failed",
            controller=controller,
            emit_tag="CURSOR_WORKTREE_MINT_FAILED",
        )
        return
    except ResumeMcpHandshakeError as exc:
        logger.error(
            "cursor sdk park-resume mcp handshake failed: dispatch_id=%s state=%s",
            req.dispatch_id,
            exc.handshake_state,
        )
        live_counter.note_handshake(exc.handshake_state)
        progress = run_progress_fields(
            first_toolcall_s=live_counter.first_toolcall_s(),
            stream_tool_call_count=live_counter.value(),
            admitted_via=req.admitted_via or "giw_park_resume",
            mcp_handshake=exc.handshake_state,
        )
        message = format_park_resume_failure_message(
            kind="mcp_handshake",
            since_last_progress_s=live_counter.since_last_progress_s(),
            budget_s=0.0,
            first_toolcall_s=live_counter.first_toolcall_s(),
            mcp_handshake=exc.handshake_state,
            admitted_via=str(progress.get("admitted_via") or "giw_park_resume"),
        )
        await asyncio.to_thread(persist_run_progress, req.dispatch_id, progress)
        await _finalize_failed(
            req=req,
            bus=bus,
            reply_to=reply_to,
            controller=controller,
            code="CURSOR_SDK_RESUME_MCP_HANDSHAKE",
            message=message,
            subject_suffix="FAILED (resume mcp handshake)",
            error=exc.handshake_state,
            retryable=False,
            data=progress,
            exc=exc,
        )
        return
    except BaseException as exc:  # noqa: BLE001
        # BaseException (not just Exception): a dying SDK/fastmcp bridge can
        # surface as BaseException/BaseExceptionGroup. A narrow ``except
        # Exception`` would let it escape — leaving the row stuck ``running``
        # with zero delivery (the orphaned-dispatch failure mode). Finalize on
        # ANY worker outcome so there is no silent path.
        logger.exception("cursor sdk dispatch failed: dispatch_id=%s", req.dispatch_id)
        progress = run_progress_fields(
            first_toolcall_s=live_counter.first_toolcall_s(),
            stream_tool_call_count=live_counter.value(),
            admitted_via=req.admitted_via,
            mcp_handshake=live_counter.handshake_state(),
        )
        await asyncio.to_thread(persist_run_progress, req.dispatch_id, progress)
        if isinstance(exc, SdkRunAbortedError):
            tool_call_count = int(exc.forensics.get("stream_tool_call_count") or 0)
            if tool_call_count > 0:
                await _finalize_bridge_abort_partial(
                    req=req,
                    bus=bus,
                    reply_to=reply_to,
                    controller=controller,
                    exc=exc,
                    source_repo=ctx.hub,
                )
                return
        forensics = getattr(exc, "forensics", None)
        fail_data = dict(progress)
        if isinstance(forensics, dict):
            fail_data = {**forensics, **progress}
        await _finalize_failed(
            req=req,
            bus=bus,
            reply_to=reply_to,
            controller=controller,
            code="CURSOR_SDK_DISPATCH",
            message=str(exc),
            subject_suffix="FAILED",
            error=f"{type(exc).__name__}: {exc}",
            exc=exc,
            data=fail_data,
        )
        return

    # The idle watchdog never runs once the worker has returned. A park-resumed
    # run with zero completed tool calls is still a failure (friction:41850).
    # Outcome text is not a completed call; the counter is the same clock the
    # idle budget uses.
    if (
        req.admitted_via == "giw_park_resume"
        and not live_counter.had_successful_tool_call()
    ):
        progress = run_progress_fields(
            first_toolcall_s=live_counter.first_toolcall_s(),
            stream_tool_call_count=live_counter.value(),
            admitted_via=req.admitted_via,
            mcp_handshake=live_counter.handshake_state(),
        )
        await asyncio.to_thread(persist_run_progress, req.dispatch_id, progress)
        await _finalize_failed(
            req=req,
            bus=bus,
            reply_to=reply_to,
            controller=controller,
            code="CURSOR_SDK_RESUME_NO_TOOLCALL",
            message=format_park_resume_failure_message(
                kind="no_toolcall",
                since_last_progress_s=live_counter.since_last_progress_s(),
                budget_s=resume_no_toolcall_budget_s(),
                first_toolcall_s=live_counter.first_toolcall_s(),
                mcp_handshake=str(progress["mcp_handshake"]),
                admitted_via="giw_park_resume",
            ),
            subject_suffix="FAILED (resume no toolcall)",
            retryable=False,
            data=progress,
        )
        return

    outcome_progress = run_progress_fields(
        first_toolcall_s=outcome.first_toolcall_s,
        stream_tool_call_count=(
            outcome.stream_tool_call_count
            if outcome.stream_tool_call_count is not None
            else outcome.tool_call_count
        ),
        admitted_via=req.admitted_via,
        mcp_handshake=outcome.mcp_handshake,
    )
    await asyncio.to_thread(persist_run_progress, req.dispatch_id, outcome_progress)
    try:
        from services.git_integration_worker.cursor_sdk_nest_resume import (
            defer_finished_parent_for_live_nest,
        )

        if await defer_finished_parent_for_live_nest(
            dispatch_id=req.dispatch_id,
            thread_id=req.thread_id,
            reply_to=reply_to,
            bus=bus,
            closeout_body=outcome.body or "",
        ):
            return
        await _finalize_success(
            req=req,
            source_repo=ctx.hub,
            binding=ctx.capture_binding,
            outcome=outcome,
            bus=bus,
            reply_to=reply_to,
            controller=controller,
            worktree_isolated=worktree_isolated,
        )
    except BaseException as exc:  # noqa: BLE001
        # The run succeeded but finalize (sidecar/cortex/bus) raised. Without
        # this guard the row would be stuck ``running`` despite a finished run.
        logger.exception(
            "cursor sdk closeout/delivery failed: dispatch_id=%s", req.dispatch_id
        )
        await _finalize_failed(
            req=req,
            bus=bus,
            reply_to=reply_to,
            controller=controller,
            code="CURSOR_SDK_CLOSEOUT",
            message=str(exc),
            subject_suffix="FAILED (closeout)",
            error=f"closeout {type(exc).__name__}: {exc}",
            retryable=True,
            data={
                "sidecar_ref": sidecar_workspaces_ref(req.dispatch_id),
                "recovery": "full Composer result persisted in sidecar; re-deliver from sidecar",
            },
        )


def _format_bridge_abort_sidecar(
    *,
    dispatch_id: str,
    forensics: dict[str, Any],
    tool_call_count: int,
) -> str:
    """Sidecar body for a bridge-death partial with resume hint."""
    lines = [
        "status: partial",
        "degraded_reason: bridge_read_timeout",
        f"resume_of: {dispatch_id}",
        f"stream_tool_call_count: {tool_call_count}",
        f"sidecar_ref: {sidecar_workspaces_ref(dispatch_id)}",
        "",
        "## forensics",
        "```json",
        json.dumps(forensics, indent=2),
        "```",
    ]
    return "\n".join(lines)


async def _finalize_bridge_abort_partial(
    *,
    req: CursorDispatchRequest,
    bus: CursorBusClient,
    reply_to: str,
    controller: WorkAdmissionController,
    exc: SdkRunAbortedError,
    source_repo: Path,
) -> None:
    """Partial terminal when bridge dies after substantive tool work (10269 class)."""
    forensics = exc.forensics
    tool_call_count = int(forensics.get("stream_tool_call_count") or 0)
    last_tools = forensics.get("last_tool_calls")
    if not isinstance(last_tools, list):
        last_tools = []
    from services.git_integration_worker.cursor_sdk_closeout.bridge_death_harvest import (
        emit_partial_harvest_on_bridge_death,
    )

    harvest = await asyncio.to_thread(
        emit_partial_harvest_on_bridge_death,
        req.dispatch_id,
        tool_call_count=tool_call_count,
        last_tools=last_tools,
        cortex_writes_observed=[],
        thread_id=req.thread_id,
        forensics=forensics,
    )
    sidecar_ref = harvest.get("sidecar_uri") or sidecar_workspaces_ref(req.dispatch_id)
    sidecar_body = _format_bridge_abort_sidecar(
        dispatch_id=req.dispatch_id,
        forensics=forensics,
        tool_call_count=tool_call_count,
    )
    await asyncio.to_thread(
        write_repo_sidecar, source_repo, req.dispatch_id, sidecar_body
    )
    degraded_reasons = degraded_reasons_from_exception(exc)
    delivery = bridge_failure_delivery_from_forensics(
        forensics=forensics,
        exc=exc,
        default_code="CURSOR_SDK_BRIDGE_ABORT",
    )
    fail_code = delivery.code if delivery else "CURSOR_SDK_BRIDGE_ABORT"
    fail_message = delivery.message if delivery else str(exc)
    fail_retryable = delivery.retryable if delivery else True
    fail_error = delivery.worker_error if delivery else f"{type(exc).__name__}: {exc}"
    emit_sdk_worker_failed(
        dispatch_id=req.dispatch_id,
        thread_id=req.thread_id,
        execution_id=req.execution_id,
        error=fail_error,
        worker_error_code=fail_code,
        degraded_reasons=list(degraded_reasons) if degraded_reasons else None,
        stream_forensics=exc.stream_forensics,
    )
    env_data: dict[str, Any] = {
        "status": "partial",
        "sidecar_ref": sidecar_ref,
        "resume_of": req.dispatch_id,
        "stream_tool_call_count": tool_call_count,
        "forensics": forensics,
    }
    if "first_toolcall_s" in forensics:
        env_data["first_toolcall_s"] = forensics["first_toolcall_s"]
    if "mcp_handshake" in forensics:
        env_data["mcp_handshake"] = forensics["mcp_handshake"]
    if "admitted_via" in forensics:
        env_data["admitted_via"] = forensics["admitted_via"]
    if degraded_reasons:
        env_data["degraded_reasons"] = list(degraded_reasons)
    _stamp_cursor_auth(env_data, forensics, fail_message, str(exc))
    env = error_envelope(
        code=fail_code,
        message=fail_message,
        source="gateway",
        retryable=fail_retryable,
        data=env_data,
    )
    await _terminate_link(
        bus,
        thread_id=req.thread_id,
        terminal_status="failed",
        execution_id=req.execution_id,
    )
    await bus.reply(
        thread_id=req.thread_id,
        to_agent=reply_to,
        from_agent="cursor-sdk",
        subject=(
            f"cursor-sdk dispatch {req.dispatch_id} PARTIAL "
            f"(bridge abort after {tool_call_count} tool calls)"
        ),
        body=f"```json\n{json.dumps(env, indent=2)}\n```",
    )
    await _mark_terminal_and_promote(
        dispatch_id=req.dispatch_id,
        terminal_status="failed",
        controller=controller,
        emit_tag="CURSOR_SDK_BRIDGE_ABORT",
    )


def _nonempty_dispatch_message(
    message: str,
    *,
    exc: BaseException | None,
    provider_error: str | None = None,
) -> str:
    """Never publish a blank CURSOR_SDK_DISPATCH ``message``.

    ``TimeoutError()`` stringifies to ``""``. The envelope then carries
    ``<type>: <str>`` (still non-empty when ``str`` is empty) or the provider
    status sentence.
    """
    text = (message or "").strip()
    if text:
        return text
    if exc is not None:
        return f"{type(exc).__name__}: {exc}"
    provider = (provider_error or "").strip()
    if provider:
        return f"provider_error: {provider}"
    return "cursor-sdk dispatch failed"


async def _finalize_failed(
    *,
    req: CursorDispatchRequest,
    bus: CursorBusClient,
    reply_to: str,
    controller: WorkAdmissionController,
    code: str,
    message: str,
    subject_suffix: str,
    error: str | None = None,
    retryable: bool = False,
    data: dict[str, Any] | None = None,
    exc: BaseException | None = None,
) -> None:
    """Single failure-finalize path: emit, terminate the bus link, deliver envelope.

    Terminate runs before the closeout reply so a worker restart between the
    two steps cannot leave ``thread_dispatch_links.terminal_status`` NULL while
    a FAILED turn exists (O14 ghost projection; friction a:32612).
    """
    forensics = data if isinstance(data, dict) else None
    delivery = (
        bridge_failure_delivery_from_forensics(
            forensics=forensics,
            exc=exc,
            default_code=code,
        )
        if forensics is not None
        else None
    )
    effective_code = delivery.code if delivery else code
    provider_error = None
    if isinstance(forensics, dict):
        raw_provider = forensics.get("provider_error")
        if isinstance(raw_provider, str):
            provider_error = raw_provider
    effective_message = _nonempty_dispatch_message(
        delivery.message if delivery else message,
        exc=exc,
        provider_error=provider_error,
    )
    effective_retryable = delivery.retryable if delivery else retryable
    effective_error = (
        delivery.worker_error
        if delivery
        else (error if error is not None else f"{code}: {message}")
    )
    degraded_reasons = degraded_reasons_from_exception(exc) if exc is not None else ()
    stream_forensics = (
        exc.stream_forensics if isinstance(exc, SdkRunAbortedError) else None
    )
    emit_sdk_worker_failed(
        dispatch_id=req.dispatch_id,
        thread_id=req.thread_id,
        execution_id=req.execution_id,
        error=effective_error,
        worker_error_code=effective_code,
        degraded_reasons=list(degraded_reasons) if degraded_reasons else None,
        stream_forensics=stream_forensics,
    )
    env_data = dict(data) if data else {}
    if degraded_reasons:
        env_data["degraded_reasons"] = list(degraded_reasons)
    _stamp_cursor_auth(
        env_data,
        forensics,
        effective_message,
        effective_error,
        str(exc) if exc is not None else "",
    )
    env = error_envelope(
        code=effective_code,
        message=effective_message,
        source="gateway",
        retryable=effective_retryable,
        data=env_data if env_data else None,
    )
    await _terminate_link(
        bus,
        thread_id=req.thread_id,
        terminal_status="failed",
        execution_id=req.execution_id,
    )
    await bus.reply(
        thread_id=req.thread_id,
        to_agent=reply_to,
        from_agent="cursor-sdk",
        subject=f"cursor-sdk dispatch {req.dispatch_id} {subject_suffix}",
        body=f"```json\n{json.dumps(env, indent=2)}\n```",
    )
    await _mark_terminal_and_promote(
        dispatch_id=req.dispatch_id,
        terminal_status="failed",
        controller=controller,
        emit_tag=code,
    )


async def _finalize_success(
    *,
    req: CursorDispatchRequest,
    source_repo: Path,
    binding: CaptureBinding | None = None,
    outcome: SdkRunOutcome,
    bus: CursorBusClient,
    reply_to: str,
    controller: WorkAdmissionController,
    worktree_isolated: bool = False,
) -> None:
    read_packet = _read_packet_text(req, source_repo)
    if req.packet_path:
        packet_text = read_packet
        land_text = read_packet
    else:
        packet_text = ""
        land_text = req.message or ""
    instruction_text = packet_text if req.packet_path else land_text
    inferred_contract = (
        infer_contract_from_text(packet_text)
        if (not req.handoff_contract and not req.message and packet_text)
        else None
    )
    work_item_ref = extract_source_ref_from_packet(packet_text) if packet_text else None
    contract = (req.handoff_contract or inferred_contract or "none").lower()
    wt_baseline_row = CursorDispatchLedger.instance().read_wt_baseline(
        dispatch_id=req.dispatch_id
    )
    wt_baseline = None if wt_baseline_row is None else json.dumps(wt_baseline_row)
    applies_residual = residual_deliverable_applies(
        contract=contract,
        wt_baseline=wt_baseline,
    )
    degraded_reason = (
        degraded_implement_reason(outcome) if contract == "implement" else None
    )
    residual_expected_paths = (
        extract_instructed_paths(instruction_text) if applies_residual else ()
    )
    cortex_root = cortex_files_root()
    path_present = (
        residual_deliverable_present(
            residual_expected_paths,
            source_repo=source_repo,
            cortex_root=cortex_root,
        )
        if applies_residual
        else False
    )
    manifest_landed = (
        fs_write_landed(
            outcome.effects_manifest,
            source_repo=source_repo,
            cortex_root=cortex_root,
        )
        if applies_residual
        else False
    )
    deliverable_present = path_present or manifest_landed
    # Hollow-no-op invariant (friction 24299) applies to ALL contracts and ALL
    # run statuses: an empty body with zero tool calls is a model no-op that must
    # outrank the downstream pinned_deliverable_* reason derived in
    # prepare_closeout_delivery_async, else a secondary pin-write miss becomes the
    # primary degraded_reason and the no-op is misdiagnosed. Checked first so it
    # closes the gap left by the finished-gated empty_output guard and the
    # implement-only zero_tool_calls reason.
    # Empty-output invariant (friction 19819) applies to ALL contracts: a finished
    # run whose captured body (after transcript reconstruction in resolve_run_body)
    # is empty must never report status:complete + 0B. Implement-specific reasons
    # (run_status / zero_tool_calls) take precedence when present.
    # Closeout-truth backstop (friction 21654 fix #3): a none dispatch
    # must not claim complete when a named deliverable never landed. Holds
    # regardless of whether the #1/#2 write-path instrumentation saw the choke.
    if degraded_reason is None:
        from services.git_integration_worker.cursor_sdk_closeout.degraded_reasons import (
            conductor_closeout_degraded_reason,
        )

        _is_conductor = contract == "conductor" or (
            extract_packet_kind_from_packet(packet_text) == "conductor"
            if packet_text
            else False
        )
        _nested_live = False
        if _is_conductor:
            from services.git_integration_worker.cursor_sdk_closeout.conductor_exit_reasons import (
                conductor_has_live_nested,
            )

            _nested_live = conductor_has_live_nested(dispatch_id=req.dispatch_id)
        _conductor_reason = conductor_closeout_degraded_reason(
            body=outcome.body,
            packet_text=packet_text or None,
            nested_live=_nested_live,
        )
        if _is_conductor:
            degraded_reason = (
                provider_error_reason(outcome)
                or _conductor_reason
                or empty_assistant_turn_reason(outcome)
                or empty_output_degraded_reason(outcome)
                or residual_deliverable_reason(
                    body=outcome.body,
                    tool_calls=outcome.tool_calls,
                    contract=contract,
                    wt_baseline=wt_baseline,
                    deliverable_present=deliverable_present,
                )
            )
        else:
            degraded_reason = (
                provider_error_reason(outcome)
                or empty_assistant_turn_reason(outcome)
                or empty_output_degraded_reason(outcome)
                or _conductor_reason
                or residual_deliverable_reason(
                    body=outcome.body,
                    tool_calls=outcome.tool_calls,
                    contract=contract,
                    wt_baseline=wt_baseline,
                    deliverable_present=deliverable_present,
                )
            )
        # Observability: if filesystem ground truth suppressed a would-be
        # none degrade, surface it (frontier.sdk.closeout.reconciled).
        if deliverable_present and degraded_reason is None:
            suppressed_reason = residual_deliverable_reason(
                body=outcome.body,
                tool_calls=outcome.tool_calls,
                contract=contract,
                wt_baseline=wt_baseline,
            )
            if suppressed_reason is not None:
                verifying_path = (
                    residual_expected_paths[0]
                    if path_present and residual_expected_paths
                    else first_landed_fs_uri(
                        outcome.effects_manifest,
                        source_repo=source_repo,
                        cortex_root=cortex_root,
                    )
                )
                emit_sdk_closeout_reconciled(
                    dispatch_id=req.dispatch_id,
                    thread_id=req.thread_id,
                    suppressed_reason=suppressed_reason,
                    verifying_path=verifying_path,
                )
    await _deliver_sdk_closeout(
        req=req,
        source_repo=source_repo,
        binding=binding,
        outcome=outcome,
        degraded_reason=degraded_reason,
        bus=bus,
        reply_to=reply_to,
        work_item_ref=work_item_ref,
        controller=controller,
        packet_text=packet_text,
        land_text=land_text,
        deliverables_expected=compute_deliverables_expected(
            contract=contract,
            instruction_text=instruction_text,
            residual_expected_paths=residual_expected_paths,
        ),
        residual_expected_paths=residual_expected_paths,
        extra_deviations=implement_gate_bypass_deviations(
            contract=contract,
            work_item_ref=work_item_ref,
        ),
        worktree_isolated=worktree_isolated,
    )


@router.post("/dispatch", response_model=CursorDispatchResponse)
async def cursor_dispatch(
    req: CursorDispatchRequest, request: Request
) -> CursorDispatchResponse:
    return await admit_cursor_dispatch(  # type: ignore[return-value]
        req,
        cfg=_config(request),
        controller=_controller(request),
        request=request,
    )


async def admit_cursor_dispatch(
    req: CursorDispatchRequest,
    *,
    cfg: WorkerConfig,
    controller: WorkAdmissionController,
    request: Request | None = None,
) -> JSONResponse:
    """Full admission path shared by the POST route and in-process re-admits.

    ``cursor_sdk_park_resume`` calls this without a ``Request`` so a parked
    row's ``resume_of`` child passes every gate the wire path applies — lane
    binding (S1 re-pin), write lease, work-key identity, resume eligibility —
    rather than a shortcut that would skip them.
    """
    try:
        config = resolve_cursor(req.model)
    except ValueError as exc:
        return _reject_pre_admission(
            req,
            worker_error_code="CURSOR_MODEL_UNTRUSTED",
            failure_layer="validation",
            http_status=422,
            detail_summary=str(exc),
            invalid_fields=["model"],
            validation_stage="model_resolution",
        )
    from services.git_integration_worker.cursor_sdk_model_ban import (
        cursor_sdk_model_set_extra_data,
        evaluate_cursor_dispatch_model_ban,
    )

    ban_verdict, _ban_model = evaluate_cursor_dispatch_model_ban(req)
    if not ban_verdict.allowed:
        env = ban_verdict.reject_envelope or {}
        return _reject_pre_admission(
            req,
            worker_error_code=str(env.get("code") or "MODEL_BANNED"),
            failure_layer="validation",
            http_status=int(env.get("status_code") or 403),
            detail_summary=str(env.get("reason") or "model is banned"),
            invalid_fields=["model"],
            validation_stage="model_ban",
            retryable=False,
        )
    from cursor_capabilities import (
        CURSOR_MODEL_CAPABILITIES,
        is_cursor_sdk_model_admitted,
    )

    if not is_cursor_sdk_model_admitted(req.model, explicit_pin=True):
        return _reject_pre_admission(
            req,
            worker_error_code="CURSOR_MODEL_UNTRUSTED",
            failure_layer="validation",
            http_status=422,
            detail_summary="model is outside the cursor-sdk admitted set",
            invalid_fields=["model"],
            validation_stage="model_set",
            retryable=False,
            extra_data=cursor_sdk_model_set_extra_data(),
        )
    from services.git_integration_worker.cursor_sdk_pool_fence import (
        other_models_pool_dispatch_rejected,
    )

    if other_models_pool_dispatch_rejected(req, resolved_bare_model=config.model_id):
        return _reject_pre_admission(
            req,
            worker_error_code="other_models_pool_denied",
            failure_layer="validation",
            http_status=422,
            detail_summary=(
                "cursor-sdk Other Models pool is retired "
                "(cursor_sdk_other_models_pool=deny)"
            ),
            invalid_fields=["model"],
            validation_stage="other_models_pool",
            retryable=False,
            extra_data={
                "code": "other_models_pool_denied",
                "requested_model": req.model,
                "resolved_model": f"cursor/{config.model_id}",
                "pool": "other_models",
            },
        )

    card_entry = CURSOR_MODEL_CAPABILITIES.get(config.model_id)
    if card_entry is None:
        return _reject_pre_admission(
            req,
            worker_error_code="CURSOR_MODEL_UNPROBED",
            failure_layer="validation",
            http_status=422,
            detail_summary=(
                f"cursor model {config.model_id!r} is absent from "
                "CURSOR_MODEL_CAPABILITIES"
            ),
            invalid_fields=["model"],
            validation_stage="model_registry",
        )
    if card_entry.probed_at is None:
        return _reject_pre_admission(
            req,
            worker_error_code="CURSOR_MODEL_UNPROBED",
            failure_layer="validation",
            http_status=422,
            detail_summary=(
                f"cursor model {config.model_id!r} has no ListModels probe stamp "
                "(probed_at is unset)"
            ),
            invalid_fields=["model"],
            validation_stage="model_registry",
        )
    try:
        _resolve_prompt(
            req,
            cfg.source_repo,
            lane_worktree=_preview_lane_worktree_path(req, cfg),
        )
    except ValueError as exc:
        return _reject_pre_admission(
            req,
            worker_error_code="CURSOR_PACKET_INVALID",
            failure_layer="validation",
            http_status=422,
            detail_summary=str(exc),
            invalid_fields=["packet_path"] if req.packet_path else ["message"],
        )
    try:
        parity = validate_dispatch_context(
            cfg.source_repo, resolved_model=config.model_id
        )
    except CursorSdkParityError as exc:
        return _reject_pre_admission(
            req,
            worker_error_code="CURSOR_SDK_PARITY",
            failure_layer="validation",
            http_status=422,
            detail_summary=str(exc),
        )
    logger.info(
        "cursor sdk dispatch validated (pre-admission): dispatch_id=%s thread_id=%s parity=%s",
        req.dispatch_id,
        req.thread_id,
        parity,
    )
    auth_source = str(parity.get("cursor_auth_source") or "")
    # Re-read the live key so a secrets.env rotation clears a dead-key mark
    # for the previous value. The raw key stays off the parity log.
    auth_key: str | None = None
    if auth_source.startswith("env:"):
        try:
            auth_key = resolve_cursor_api_key(config.model_id).api_key
        except CursorSdkParityError:
            auth_key = None
    if auth_source and is_not_entitled(auth_source, api_key=auth_key):
        return _reject_pre_admission(
            req,
            worker_error_code="cursor_key_not_entitled",
            failure_layer="validation",
            http_status=422,
            detail_summary=(
                f"Cursor key is not entitled ({auth_source}); "
                "refusing admit before dispatch HOME or bridge spawn"
            ),
            retryable=False,
            extra_data={"cursor_auth": auth_source},
        )

    # Early synchronous drain reject: skip creating a ledger row at all in the
    # common draining case. The binding TOCTOU guarantee is in try_admit below
    # (its drain check and ticket reservation share one synchronous frame).
    if controller.is_draining():
        return _draining_response(
            Draining503(
                f"git-integration-worker is draining (epoch={controller.drain_epoch})"
            ),
            controller=controller,
            dispatch_id=req.dispatch_id,
            drain_epoch=controller.drain_epoch,
        )

    debt_refusal = await asyncio.to_thread(_branch_debt_refusal, req)
    if debt_refusal is not None:
        return _reject_pre_admission(
            req,
            worker_error_code="lane_branch_debt_unpaid",
            failure_layer=FailureLayer.WORKER,
            http_status=409,
            detail_summary=debt_refusal,
            retryable=False,
        )

    admission = CursorDispatchResponse(
        admitted=True,
        dispatch_id=req.dispatch_id,
        thread_id=req.thread_id,
        model_id=config.model_id,
        **_lane_branch_standing(req),
    )
    ledger = CursorDispatchLedger.instance()
    fingerprint = ledger.fingerprint(req)
    packet_text = (
        _read_packet_text(req, cfg.source_repo)
        if req.packet_path
        else (req.message or "")
    )
    inferred_contract = (
        infer_contract_from_text(packet_text)
        if (not req.handoff_contract and packet_text)
        else None
    )
    contract = sdk_contract_or_missing(req.handoff_contract, inferred_contract)
    from implement_admission.mechanical_executor_gate import (
        evaluate_mechanical_executor_gate,
        mechanical_executor_gate_applies,
        primary_mechanical_contract_signal,
    )

    from services.git_integration_worker.cursor_sdk_model_ban import (
        _parent_resolved_model,
    )

    operator_contract = getattr(req, "operator_contract", None)
    gate_applies = mechanical_executor_gate_applies(
        handoff_contract=req.handoff_contract,
        operator_contract=operator_contract,
        inferred_contract=inferred_contract,
    )
    mech_contract = primary_mechanical_contract_signal(
        handoff_contract=req.handoff_contract,
        operator_contract=operator_contract,
        inferred_contract=inferred_contract,
    )
    parent_model = (
        _parent_resolved_model(str(req.resume_of).strip()) if req.resume_of else None
    )
    mech_verdict = evaluate_mechanical_executor_gate(
        gate_applies=gate_applies,
        effective_contract=mech_contract,
        wire_model=str(req.model or ""),
        resolved_bare_model=config.model_id,
        ban_override=req.ban_override,
        ban_override_reason=req.ban_override_reason,
        model_ban_override_event_id=req.model_ban_override_event_id,
        resume_of=str(req.resume_of).strip() if req.resume_of else None,
        parent_resolved_model=parent_model,
    )
    if not mech_verdict.allowed:
        return _reject_pre_admission(
            req,
            worker_error_code=str(
                mech_verdict.code or "MECHANICAL_EXECUTOR_MODEL_REFUSED"
            ),
            failure_layer="validation",
            http_status=int(mech_verdict.http_status or 422),
            detail_summary=str(
                mech_verdict.reason or "mechanical executor model refused"
            ),
            invalid_fields=["model", "handoff_contract"],
            retryable=False,
            validation_stage=str(mech_verdict.validation_stage or "contract_model"),
            extra_data=mech_verdict.details,
        )
    pool_refusal = _conductor_pool_refusal(
        req, contract=contract, packet_text=packet_text
    )
    if pool_refusal is not None:
        return _reject_pre_admission(
            req,
            worker_error_code="pool_blocked",
            failure_layer="validation",
            http_status=422,
            detail_summary=pool_refusal,
            retryable=False,
        )
    effective_read_only = _effective_read_only(req, contract)
    from services.git_integration_worker.cursor_sdk_mode import (
        PLAN_DISABLED_FIX_HINT,
        plan_admit_refusal,
        resolve_sdk_mode,
        sdk_mode_for_dispatch,
    )

    resume_parent_mode = None
    if req.resume_of:
        resume_parent_mode = sdk_mode_for_dispatch(str(req.resume_of).strip())
    resolved_sdk = resolve_sdk_mode(
        req,
        packet_text=packet_text,
        resume_parent_mode=resume_parent_mode,
    )
    plan_refusal = plan_admit_refusal(resolved_sdk)
    if plan_refusal is not None:
        return _reject_pre_admission(
            req,
            worker_error_code="CURSOR_SDK_MODE_PLAN_DISABLED",
            failure_layer="validation",
            http_status=422,
            detail_summary=plan_refusal,
            invalid_fields=["sdk_mode"],
            retryable=False,
            validation_stage="pre_admission",
            extra_data={
                "plan_signal_source": resolved_sdk.plan_signal_source,
                "resume_of": str(req.resume_of).strip() if req.resume_of else None,
                "fix_hint": PLAN_DISABLED_FIX_HINT,
            },
        )
    resolved_sdk_mode = resolved_sdk.mode
    if req.resume_of:
        parent_id = str(req.resume_of).strip()
        if parent_id:
            parent_row = load_parent_row(ledger, parent_id=parent_id)
            if parent_row is None:
                logger.warning(
                    "resume_of parent missing for read_only inherit: "
                    "parent_id=%s child_dispatch_id=%s",
                    parent_id,
                    req.dispatch_id,
                )
            elif ledger.read_read_only(dispatch_id=parent_id):
                effective_read_only = True
    if wire_lane_explicit(req) == "A":
        return _reject_pre_admission(
            req,
            worker_error_code="CURSOR_LANE_A_REFUSED",
            failure_layer="validation",
            http_status=422,
            detail_summary="lane='A' is refused at admit",
            invalid_fields=["lane"],
            retryable=False,
            extra_data={
                "fix_hint": (
                    'Pass lane="B". Lane A is refused at admit. '
                    "In-repo work and empty files_expected use a lane-B worktree. "
                    "cortex:// paths and paths outside the repo remain 422 "
                    "CURSOR_LANE_B_SCOPE_REFUSED."
                )
            },
        )
    if effective_read_only and contract == "implement":
        return _reject_pre_admission(
            req,
            worker_error_code="CURSOR_READONLY_IMPLEMENT_CONFLICT",
            failure_layer="validation",
            http_status=422,
            detail_summary="read_only=true is incompatible with contract=implement",
            invalid_fields=["read_only"],
        )
    from services.git_integration_worker.cursor_sdk_native_helper_policy import (
        native_helper_policy_record,
        resolve_native_helper_enforcement,
        resolve_native_helper_policy,
    )
    from services.git_integration_worker.cursor_sdk_run_limits import (
        RunLimitsRefusal,
        resolve_run_limits,
    )
    from services.git_integration_worker.cursor_sdk_run_limits_events import (
        emit_run_budget_declared,
    )

    native_enforcement = resolve_native_helper_enforcement()
    try:
        admitted_run_limits = resolve_run_limits(
            packet_text=packet_text or "",
            native_helper_enforcement=native_enforcement,
        )
    except RunLimitsRefusal as exc:
        return _reject_pre_admission(
            req,
            worker_error_code="RUN_LIMITS_OUT_OF_BOUNDS",
            failure_layer="validation",
            http_status=422,
            detail_summary=str(exc),
            invalid_fields=["packet_path", "message"],
            retryable=False,
            extra_data={
                "floor": exc.bounds.floor,
                "ceiling": exc.bounds.ceiling,
            },
        )
    native_helper_policy = resolve_native_helper_policy(
        packet_text=packet_text or "",
        contract=contract,
        enforcement=native_enforcement,
    )
    candidate_source_ref = req.source_ref or extract_source_ref_from_packet(packet_text)
    packet_kind = (
        extract_packet_kind_from_packet(packet_text) if packet_text else None
    ) or (contract if contract in ("conductor", "sketch") else None)
    packet_work_key = extract_work_key_from_packet(packet_text) if packet_text else None
    from services.git_integration_worker.cursor_sdk_work_key_gate import (
        compute_write_class,
        derive_work_identity,
        gate_mode,
    )

    content_wf = ledger.work_fingerprint(req)
    write_class = compute_write_class(
        read_only=effective_read_only,
        lane=wire_lane_explicit(req),
        contract=contract,
    )
    candidate_work_key, identity_class = derive_work_identity(
        req_work_key=req.work_key,
        packet_work_key=packet_work_key,
        source_ref=candidate_source_ref,
        work_fingerprint=content_wf,
        write_class=write_class,
    )
    if identity_class == "invalid":
        return _reject_pre_admission(
            req,
            worker_error_code="work_key_unparseable",
            failure_layer="validation",
            http_status=422,
            detail_summary="work_key uses an unrecognized scheme prefix",
            invalid_fields=["work_key"],
        )
    if write_class and not candidate_work_key:
        from services.git_integration_worker.cursor_sdk_events import (
            emit_sdk_admit_work_key_required_refused,
        )

        emit_sdk_admit_work_key_required_refused(
            dispatch_id=req.dispatch_id,
            thread_id=req.thread_id,
            contract=contract,
            caller_agent=req.caller_agent,
            mode=gate_mode(),
        )
        if gate_mode() == "enforce":
            return _reject_pre_admission(
                req,
                worker_error_code="CURSOR_WORK_KEY_REQUIRED",
                failure_layer="validation",
                http_status=422,
                detail_summary=(
                    "write-class cursor-sdk admit requires work_key "
                    "(todo:, plan:, agent-bus:, packet:, friction:, decision:)"
                ),
                invalid_fields=["work_key"],
            )
    if req.force and not req.caller_agent:
        return _reject_pre_admission(
            req,
            worker_error_code="force_caller_required",
            failure_layer="validation",
            http_status=422,
            detail_summary="force=true requires caller_agent",
            invalid_fields=["caller_agent", "force"],
        )
    if identity_class == "adhoc" and candidate_work_key:
        from services.git_integration_worker.cursor_sdk_events import (
            emit_sdk_admit_identity_adhoc,
        )

        emit_sdk_admit_identity_adhoc(
            dispatch_id=req.dispatch_id,
            thread_id=req.thread_id,
            work_key=candidate_work_key,
            contract=contract,
            caller_agent=req.caller_agent,
            mode=gate_mode(),
        )
    if not candidate_work_key and candidate_source_ref:
        candidate_work_key = candidate_source_ref
        if identity_class == "missing":
            identity_class = "derived"
    files_expected = _files_from_packet(packet_text) if packet_text else []
    parent_id = req.resume_of or req.nest_under
    inherited: str | None = None
    parent_row = None
    if parent_id:
        parent_row = load_parent_row(
            CursorDispatchLedger.instance(), parent_id=parent_id
        )
        if parent_row is not None:
            inherited = recorded_workspace(
                record_json=parent_row.record_json,
                source_repo=parent_row.source_repo,
                hub=cfg.source_repo,
            )
    try:
        if parent_id and parent_row is not None:
            refuse_parent_workspace_mismatch(explicit=req.workspace, recorded=inherited)
        if inherited and not (req.workspace and str(req.workspace).strip()):
            req.stamp_inherited_workspace(parent_id, inherited)
        resolved_source_repo = resolve_dispatch_source_repo(
            req.workspace,
            hub=cfg.source_repo,
            projects_root=cfg.dispatch_workspace,
        )
    except CursorWorkspaceError as exc:
        return _reject_pre_admission(
            req,
            worker_error_code=exc.code,
            failure_layer="validation",
            http_status=422,
            detail_summary=exc.message,
            invalid_fields=["workspace"],
        )
    prior_lane = lookup_lane_worktree(
        thread_id=req.thread_id,
        source_repo=resolved_source_repo,
    )
    prior_lane_tree = (
        prior_lane.worktree_path
        if prior_lane is not None and prior_lane.worktree_path.is_dir()
        else None
    )
    dispatch_git_str = str(resolved_source_repo.resolve())
    parent_isolated: bool | None = None
    inherit_parent = req.nest_under or req.resume_of
    if inherit_parent:
        parent_key = lookup_parent_lease_key(inherit_parent)
        if parent_key is not None:
            # Isolation is lease_key ≠ this admit's git identity. Hub would
            # make a satellite Lane-A checkout look isolated (a:37534).
            parent_isolated = lease_is_isolated_worktree(
                lease_key=parent_key,
                source_repo=dispatch_git_str,
            )
    try:
        selected_lane, lane_advisories, lane_reason = select_lane(
            req=req,
            regime_active=lane_b_regime_active(),
            source_repo=resolved_source_repo,
            files_expected=files_expected,
            contract=contract,
            lane_worktree=prior_lane_tree,
            parent_isolated=parent_isolated,
        )
    except LaneScopeRefused as exc:
        return _reject_pre_admission(
            req,
            worker_error_code="CURSOR_LANE_B_SCOPE_REFUSED",
            failure_layer="validation",
            http_status=422,
            detail_summary=str(exc),
            invalid_fields=["lane", "files_expected"],
        )
    req.lane = selected_lane
    if effective_read_only:
        lane_reason = "read_only"
    if lane_advisories:
        logger.info(
            "cursor sdk lane advisories dispatch_id=%s advisories=%s",
            req.dispatch_id[:8],
            lane_advisories,
        )
    resume_reject = reject_resume_if_ineligible(req)
    if resume_reject is not None:
        return resume_reject
    # UUID-shaped nest_under: allow hop successors whose dispatch_id is a bare
    # uuid4(); 422 when the value is an execution_id (with dispatch_id in hint).
    nest_uuid_reject = _reject_nest_under_uuid_misconfiguration(req)
    if nest_uuid_reject is not None:
        return nest_uuid_reject
    minted_lane_b = False
    mint_wait_ms = 0.0
    try:
        mint_started = time.monotonic()
        binding = await asyncio.to_thread(
            resolve_admit_binding,
            req=req,
            source_repo=resolved_source_repo,
            hub=cfg.source_repo,
            worktree_root=cfg.worktree_root,
            dispatch_workspace_default=cfg.dispatch_workspace,
            lane=selected_lane,
        )
        mint_wait_ms = (time.monotonic() - mint_started) * 1000.0
        dispatch_workspace = collapse_doubled_worktree_root(
            binding.workspace,
            cfg.worktree_root,
            call_site="admit_dispatch_workspace",
            dispatch_id=req.dispatch_id,
            thread_id=req.thread_id,
        )
        lease_key = str(dispatch_workspace)
        binding = type(binding)(
            workspace=dispatch_workspace,
            lease_key=lease_key,
            binding_kind=binding.binding_kind,
        )
        minted_lane_b = binding.binding_kind == "minted"
        isolation_materialized = b_worktree_materialized(
            admit_lane=selected_lane,
            lease_key=lease_key,
            source_repo=dispatch_git_str,
        )
        if binding.binding_kind in ("minted", "adopted"):
            from services.git_integration_worker.cursor_sdk_worktree_registry import (
                lookup_dispatch_worktree,
            )

            record = lookup_dispatch_worktree(dispatch_id=req.dispatch_id)
            branch_name = record.branch_name if record is not None else None
            emit_sdk_lane_b_admit_bound(
                dispatch_id=req.dispatch_id,
                thread_id=req.thread_id,
                binding_kind=binding.binding_kind,
                worktree_path=str(dispatch_workspace.resolve()),
                branch=branch_name,
            )
            if record is not None:
                if binding.binding_kind == "minted":
                    emit_sdk_lane_b_minted(
                        dispatch_id=req.dispatch_id,
                        thread_id=req.thread_id,
                        worktree_path=str(record.worktree_path),
                        branch=record.branch_name,
                        branch_point=record.branch_point,
                        mint_wait_ms=round(mint_wait_ms, 1),
                    )
                await associate_lane_branch(
                    thread_id=req.thread_id,
                    branch_name=record.branch_name,
                )
        # Nested child inherits parent Lane-B worktree; parent thread holds the pin.
        if selected_lane == "B" and binding.binding_kind in (
            "minted",
            "adopted",
            "reused",
            "resumed",
        ):
            from services.git_integration_worker.cse_nest_parent_lease import (
                inherit_lane_thread_id_for_admit,
            )
            from services.git_integration_worker.cursor_sdk_worktree import (
                pin_lane_worktree_on_admit,
            )

            # cse: nest_under inherits the holder lane. resume_of of a nested
            # child inherits the nest parent's lock (friction 37432) so the
            # child's worker thread can pin without stealing it.
            inherit_lane_thread_id = inherit_lane_thread_id_for_admit(
                nest_under=req.nest_under,
                resume_of=req.resume_of,
            )

            try:
                await asyncio.to_thread(
                    pin_lane_worktree_on_admit,
                    source_repo=resolved_source_repo,
                    thread_id=req.thread_id,
                    dispatch_id=req.dispatch_id,
                    worktree_path=binding.workspace,
                    inherit_lane_thread_id=inherit_lane_thread_id,
                )
            except Exception as exc:
                await _rollback_lane_b_mint_if_needed(
                    dispatch_id=req.dispatch_id,
                    thread_id=req.thread_id,
                    source_repo=resolved_source_repo,
                    minted_lane_b=minted_lane_b,
                    reason="lane_pin_failed",
                )
                return _reject_pre_admission(
                    req,
                    worker_error_code="CURSOR_LANE_PIN_FAILED",
                    failure_layer="admission",
                    http_status=503,
                    detail_summary=str(exc),
                    retryable=True,
                    validation_stage="lane_pin",
                )
    except NestParentNotFoundError as exc:
        return _reject_pre_admission(
            req,
            worker_error_code="nest_parent_not_found",
            failure_layer="validation",
            http_status=422,
            detail_summary=str(exc),
            invalid_fields=["nest_under"],
            retryable=False,
            validation_stage="nest_under",
            extra_data={"fix_hint": _NEST_PARENT_NOT_FOUND_HINT},
        )
    except StaleLaneError as exc:
        return _reject_pre_admission(
            req,
            worker_error_code="CURSOR_STALE_LANE",
            failure_layer="admission",
            http_status=409,
            detail_summary=str(exc),
            retryable=False,
            validation_stage="stale_lane",
        )
    except WorktreeMintError as exc:
        return _reject_pre_admission(
            req,
            worker_error_code="CURSOR_WORKTREE_MINT_FAILED",
            failure_layer="admission",
            http_status=503,
            detail_summary=str(exc),
            retryable=getattr(exc, "retryable", False),
            validation_stage="worktree_mint",
        )
    binding = binding_for_dispatch(
        cfg=cfg,
        lease_key=lease_key,
        dispatch_source_repo=resolved_source_repo,
    )
    ctx = SdkDispatchContext(
        dispatch_id=req.dispatch_id,
        thread_id=req.thread_id,
        handoff_contract=contract,
        hub=cfg.source_repo,
        dispatch_workspace=dispatch_workspace,
        capture_binding=binding,
        sdk_mode=resolved_sdk_mode,
        read_only=effective_read_only,
    )
    gate_lane = sdk_dispatch_lane(
        caller_agent=req.caller_agent,
        dispatch_id=req.dispatch_id,
    )
    concurrency_posture = derive_concurrency_posture(
        admit_lane=selected_lane,
        gate_lane=gate_lane,
        read_only=effective_read_only,
        nest_under=req.nest_under,
        worktree_path=Path(lease_key) if selected_lane == "B" else None,
        source_repo=dispatch_git_str,
    )
    if lane_b_worktree_missing(
        selected_lane=selected_lane,
        lease_key=lease_key,
        source_repo=dispatch_git_str,
    ):
        emit_sdk_lane_b_worktree_missing_observed(
            dispatch_id=req.dispatch_id,
            thread_id=req.thread_id,
            lease_key=lease_key,
            source_repo=dispatch_git_str,
        )
        await _rollback_lane_b_mint_if_needed(
            dispatch_id=req.dispatch_id,
            thread_id=req.thread_id,
            source_repo=resolved_source_repo,
            minted_lane_b=minted_lane_b,
            reason="b_worktree_missing",
        )
        return _reject_pre_admission(
            req,
            worker_error_code="CURSOR_LANE_B_WORKTREE_MISSING",
            failure_layer="admission",
            http_status=422,
            detail_summary=(
                "Lane-B write requires a materialized worktree "
                "(minted or inherited); shared-master lease is Lane A"
            ),
            retryable=False,
            validation_stage="lane_b_materialization",
            invalid_fields=["lane"],
            extra_data={
                "lease_key": lease_key,
                "source_repo": dispatch_git_str,
            },
        )
    slot_limit = (
        write_lease_slot_limit(admit_lane=selected_lane, posture=concurrency_posture)
        if concurrency_posture is not None
        else 1
    )
    from scripts.model_manager.ui.controller.intent_admit_fence import (
        pending_service_intent_status,
        queue_kw_for_pending_intent,
        release_expired_arm,
    )

    released_expired = release_expired_arm(controller)
    intent_status = pending_service_intent_status("git_integration_worker")
    intent_fence = queue_kw_for_pending_intent(
        intent_status=intent_status,
        armed=controller.is_armed(),
        read_only=effective_read_only,
        nest_under=req.nest_under,
    )
    # Store left pending_drain and this process is not armed: the fence
    # queued a free lease that boot reconcile will not see until restart.
    if not intent_fence:
        await promote_queued_when_fence_lifts(
            controller=controller,
            request=request,
            intent_status=intent_status,
            released=released_expired,
        )
    hand_claim = None
    if req.resume_of:
        # Claim only once eligibility, lane pin, and worktree mint have
        # passed. An earlier claim left the parent cancelled when those
        # later checks refused.
        from services.git_integration_worker.cursor_sdk_nest_resume import (
            refuse_second_parked_resume,
        )

        hand_claim = await refuse_second_parked_resume(req)
        if hand_claim.refusal is not None:
            return _reject_pre_admission(
                req,
                worker_error_code="NEST_PARENT_RESUME_CLAIMED",
                failure_layer="admission",
                http_status=422,
                detail_summary=hand_claim.refusal,
                retryable=False,
            )
    try:
        admit_kwargs: dict[str, object] = {
            "req": req,
            "fingerprint": fingerprint,
            "execution_id": req.execution_id,
            "caller_agent": req.caller_agent,
            "resolved_model": config.model_id,
            "admission": admission,
            "contract": contract,
            "source_repo": dispatch_git_str,
            "lease_key": lease_key,
            "read_only": effective_read_only,
            "worker_instance": controller.worker_id,
            "source_ref": candidate_source_ref,
            "work_key": candidate_work_key,
            "force": req.force,
            "nest_under": req.nest_under,
            "refuse_if_lease_held": req.refuse_if_lease_held,
            "concurrency_posture": concurrency_posture,
            "write_lease_slot_limit": slot_limit,
            "isolation_materialized": isolation_materialized,
            "identity_class": identity_class,
            "packet_kind": packet_kind,
        }
        admit_kwargs.update(intent_fence)
        if (
            req.hop_seq is not None
            and req.hop_from is not None
            and req.hop_reason is not None
        ):
            admit_kwargs["hop_seq"] = req.hop_seq
            admit_kwargs["hop_from"] = req.hop_from
            admit_kwargs["hop_reason"] = req.hop_reason
        if req.hop_park_release:
            admit_kwargs["hop_park_release"] = True
        if req.claim_id:
            admit_kwargs["claim_id"] = req.claim_id
        try:
            cached = await asyncio.to_thread(ledger.admit, **admit_kwargs)
        except Exception:
            if hand_claim is not None and hand_claim.claimed:
                from services.git_integration_worker.cursor_sdk_nest_resume import (
                    undo_unadmitted_hand_claim,
                )

                await undo_unadmitted_hand_claim(
                    parent_id=str(req.resume_of),
                    resume_id=req.dispatch_id,
                    park_child_id=hand_claim.park_child_id,
                )
            raise
    except WriteLeaseHeld as exc:
        await _rollback_lane_b_mint_if_needed(
            dispatch_id=req.dispatch_id,
            thread_id=req.thread_id,
            source_repo=resolved_source_repo,
            minted_lane_b=minted_lane_b,
            reason="write_lease_held",
        )
        return _reject_pre_admission(
            req,
            worker_error_code="CURSOR_WRITE_LEASE_HELD",
            failure_layer="admission",
            http_status=409,
            detail_summary=str(exc),
            retryable=True,
            validation_stage="ledger_write_lease",
            extra_data={
                "lease_key": exc.lease_key,
                "holder_dispatch_id": exc.holder_dispatch_id,
                "holder_thread_id": exc.holder_thread_id,
                "queue_depth": exc.queue_depth,
            },
        )
    except ResumeBehindCaller as exc:
        await _rollback_lane_b_mint_if_needed(
            dispatch_id=req.dispatch_id,
            thread_id=req.thread_id,
            source_repo=resolved_source_repo,
            minted_lane_b=minted_lane_b,
            reason="resume_behind_caller",
        )
        return _reject_pre_admission(
            req,
            worker_error_code="CURSOR_RESUME_BEHIND_CALLER",
            failure_layer="admission",
            http_status=422,
            detail_summary=str(exc),
            retryable=False,
            validation_stage="ledger_resume_behind_caller",
            extra_data={
                "lease_key": exc.lease_key,
                "holder_dispatch_id": exc.holder_dispatch_id,
                "holder_thread_id": exc.holder_thread_id,
                "fix_hint": exc.fix_hint,
            },
        )
    except ResumeAlreadyAdmitted as exc:
        await _rollback_lane_b_mint_if_needed(
            dispatch_id=req.dispatch_id,
            thread_id=req.thread_id,
            source_repo=resolved_source_repo,
            minted_lane_b=minted_lane_b,
            reason="resume_already_admitted",
        )
        return _reject_pre_admission(
            req,
            worker_error_code="CURSOR_RESUME_ALREADY_ADMITTED",
            failure_layer="admission",
            http_status=409,
            detail_summary=str(exc),
            retryable=False,
            validation_stage="ledger_await_resume",
            extra_data={
                "parent_dispatch_id": exc.parent_dispatch_id,
                "existing_child_id": exc.existing_child_id,
                "holder_thread_id": exc.thread_id,
            },
        )
    except SourceRefConflict as exc:
        await _rollback_lane_b_mint_if_needed(
            dispatch_id=req.dispatch_id,
            thread_id=req.thread_id,
            source_repo=resolved_source_repo,
            minted_lane_b=minted_lane_b,
            reason="source_ref_conflict",
        )
        if exc.work_fingerprint:
            from services.git_integration_worker.cursor_sdk_cancel_events import (
                emit_sdk_admit_duplicate_refused,
            )

            emit_sdk_admit_duplicate_refused(
                dispatch_id=req.dispatch_id,
                thread_id=req.thread_id,
                work_fingerprint=exc.work_fingerprint,
                holder_dispatch_id=exc.holder_dispatch_id,
                holder_thread_id=exc.holder_thread_id,
            )
            worker_code = "CURSOR_WORK_FINGERPRINT_IN_FLIGHT"
            validation_stage = "ledger_work_fingerprint"
        else:
            from services.git_integration_worker.cursor_sdk_events import (
                emit_sdk_admit_work_key_in_flight_refused,
            )

            emit_sdk_admit_work_key_in_flight_refused(
                dispatch_id=req.dispatch_id,
                thread_id=req.thread_id,
                work_key=exc.work_key,
                identity_class=identity_class,
                contract=contract,
                caller_agent=req.caller_agent,
                holder_kind=exc.holder_kind,
            )
            worker_code = "CURSOR_SOURCE_REF_IN_FLIGHT"
            validation_stage = "ledger_work_key"
        return _reject_pre_admission(
            req,
            worker_error_code=worker_code,
            failure_layer="admission",
            http_status=409,
            detail_summary=str(exc),
            retryable=False,
            validation_stage=validation_stage,
            extra_data={
                "source_ref": exc.source_ref,
                "work_key": exc.work_key,
                "work_fingerprint": exc.work_fingerprint,
                "holder_dispatch_id": exc.holder_dispatch_id,
                "holder_thread_id": exc.holder_thread_id,
                "holder_kind": exc.holder_kind,
                "steer": exc.steer,
                **(
                    {"holder_surface": exc.holder_surface} if exc.holder_surface else {}
                ),
                **(
                    {"lease_epoch": exc.lease_epoch}
                    if exc.lease_epoch is not None
                    else {}
                ),
            },
        )
    except RemintCapExceeded as exc:
        await _rollback_lane_b_mint_if_needed(
            dispatch_id=req.dispatch_id,
            thread_id=req.thread_id,
            source_repo=resolved_source_repo,
            minted_lane_b=minted_lane_b,
            reason="remint_cap",
        )
        return _reject_pre_admission(
            req,
            worker_error_code="CURSOR_WORK_KEY_REMINT_CAP",
            failure_layer="admission",
            http_status=409,
            detail_summary=str(exc),
            retryable=False,
            validation_stage="ledger_remint_cap",
            extra_data={
                "work_key": exc.work_key,
                "work_key_seq": exc.work_key_seq,
                "cap": exc.cap,
            },
        )
    except DispatchConflict as exc:
        await _rollback_lane_b_mint_if_needed(
            dispatch_id=req.dispatch_id,
            thread_id=req.thread_id,
            source_repo=resolved_source_repo,
            minted_lane_b=minted_lane_b,
            reason="dispatch_conflict",
        )
        return _reject_pre_admission(
            req,
            worker_error_code="CURSOR_DISPATCH_CONFLICT",
            failure_layer="admission",
            http_status=409,
            detail_summary=str(exc),
            retryable=False,
            validation_stage="ledger_dedup",
        )
    except NestDepthExceeded as exc:
        await _rollback_lane_b_mint_if_needed(
            dispatch_id=req.dispatch_id,
            thread_id=req.thread_id,
            source_repo=resolved_source_repo,
            minted_lane_b=minted_lane_b,
            reason="nest_depth_exceeded",
        )
        return _reject_pre_admission(
            req,
            worker_error_code="CURSOR_NEST_DEPTH_EXCEEDED",
            failure_layer="admission",
            http_status=422,
            detail_summary=str(exc),
            retryable=False,
            validation_stage="ledger_nest_depth",
        )
    except WorkerThreadOccupied as exc:
        await _rollback_lane_b_mint_if_needed(
            dispatch_id=req.dispatch_id,
            thread_id=req.thread_id,
            source_repo=resolved_source_repo,
            minted_lane_b=minted_lane_b,
            reason="worker_thread_occupied",
        )
        return _reject_pre_admission(
            req,
            worker_error_code="CURSOR_WORKER_THREAD_OCCUPIED",
            failure_layer="admission",
            http_status=422,
            detail_summary=str(exc),
            retryable=False,
            validation_stage="ledger_thread_occupied",
            extra_data={
                "holder_dispatch_id": exc.holder_dispatch_id,
                "holder_thread_id": exc.holder_thread_id,
            },
        )
    except NestParentNotLive as exc:
        await _rollback_lane_b_mint_if_needed(
            dispatch_id=req.dispatch_id,
            thread_id=req.thread_id,
            source_repo=resolved_source_repo,
            minted_lane_b=minted_lane_b,
            reason="nest_parent_not_live",
        )
        return _reject_pre_admission(
            req,
            worker_error_code="CURSOR_NEST_PARENT_NOT_LIVE",
            failure_layer="admission",
            http_status=422,
            detail_summary=str(exc),
            retryable=False,
            validation_stage="ledger_nest_parent",
        )
    except ConductorMissionParked as exc:
        from services.git_integration_worker.cursor_sdk_hop_events import (
            emit_frontier_sdk_conductor_hop_admit_refused_parked,
        )

        park = exc.park_state
        emit_frontier_sdk_conductor_hop_admit_refused_parked(
            thread_id=req.thread_id,
            work_key=candidate_work_key,
            parked_dispatch_id=park.parked_dispatch_id,
            reason=park.reason,
        )
        await _rollback_lane_b_mint_if_needed(
            dispatch_id=req.dispatch_id,
            thread_id=req.thread_id,
            source_repo=resolved_source_repo,
            minted_lane_b=minted_lane_b,
            reason="conductor_mission_parked",
        )
        return JSONResponse(status_code=409, content=exc.to_protocol_error().to_dict())
    except ProtocolError as exc:
        await _rollback_lane_b_mint_if_needed(
            dispatch_id=req.dispatch_id,
            thread_id=req.thread_id,
            source_repo=resolved_source_repo,
            minted_lane_b=minted_lane_b,
            reason=str(exc.code),
        )
        return JSONResponse(status_code=422, content=exc.to_dict())
    if req.resume_of:
        # Friction 37401: child bridge ledger starts empty; copy parent's
        # outstanding CDP fire rows so receive/await still see them. Idempotent
        # so a cached replay after a crash between insert and copy still lands.
        # Import and copy both fail-open — a missing module must not 500
        # park resumes at GIW startup. Copy off the loop: restart fan-out
        # is many small files.
        try:
            from services.git_integration_worker.cursor_sdk_generate_ledger_inherit import (
                inherit_outstanding_generates,
            )

            await asyncio.to_thread(
                inherit_outstanding_generates,
                parent_id=req.resume_of,
                child_id=req.dispatch_id,
                admitted_via=req.admitted_via,
            )
        except Exception:  # noqa: BLE001 — never block resume_of admit
            logger.exception(
                "generate-ledger inherit failed open parent=%s child=%s",
                req.resume_of,
                req.dispatch_id,
            )
    if cached is not None:
        status_code = 202 if cached.status == "queued" else 200
        if cached.status == "queued":
            _emit_enriched_queued(
                req=req,
                cached=cached,
                source_repo_str=dispatch_git_str,
                packet_text=packet_text,
                lease_key=lease_key or dispatch_git_str,
            )
        return JSONResponse(status_code=status_code, content=cached.model_dump())

    if packet_kind == "conductor":
        conductor_patch: dict[str, object] = {
            "contract": "conductor",
            "work_key": candidate_work_key,
        }
        identity_ref = candidate_work_key or candidate_source_ref or req.source_ref
        if identity_ref:
            conductor_patch["source_ref"] = identity_ref
        summon_mode = extract_summon_mode_from_packet(packet_text or "")
        if summon_mode:
            conductor_patch["summon_mode"] = summon_mode
            conductor_patch["generation_options"] = {"summon_mode": summon_mode}
        summoning_thread_id = resolve_conductor_summoning_thread_id(
            packet_summoning_thread_id=extract_summoning_thread_id_from_packet(
                packet_text or ""
            ),
            worker_thread_id=req.thread_id,
        )
        if summoning_thread_id:
            conductor_patch["summoning_thread_id"] = summoning_thread_id
        gen_opts = (
            req.generation_options if isinstance(req.generation_options, dict) else {}
        )
        hop_default = gen_opts.get("hop_successor_default")
        if hop_default:
            conductor_patch["hop_successor_default"] = str(hop_default).strip()
        hop_knobs = gen_opts.get("hop_successor_default_knobs")
        if isinstance(hop_knobs, dict) and hop_knobs:
            conductor_patch["hop_successor_default_knobs"] = {
                str(k): str(v) for k, v in hop_knobs.items()
            }
        ledger.merge_record_json(
            dispatch_id=req.dispatch_id,
            patch=conductor_patch,
        )

    ledger.merge_record_json(
        dispatch_id=req.dispatch_id,
        patch={"sdk_mode": resolved_sdk_mode},
    )
    if effective_read_only:
        from services.git_integration_worker.cursor_sdk_context import (
            cursor_sdk_disallowed_tools,
        )

        ledger.merge_record_json(
            dispatch_id=req.dispatch_id,
            patch={
                "read_only_enforcement": {
                    "sdk_tools": list(
                        cursor_sdk_disallowed_tools(read_only=True)
                    ),
                    "mcp": "allow_list_v1",
                    "mcp_home": "gateway_only",
                    "shell": "unrestricted",
                    "web": "unrestricted",
                }
            },
        )
    run_limits_record = admitted_run_limits.to_record()
    ledger.merge_record_json(
        dispatch_id=req.dispatch_id,
        patch={
            "run_limits": run_limits_record,
            "native_helper_policy": native_helper_policy_record(native_helper_policy),
        },
    )
    admission.run_limits = run_limits_record
    emit_run_budget_declared(
        dispatch_id=req.dispatch_id,
        thread_id=req.thread_id,
        tool_call_budget=admitted_run_limits.tool_call_budget,
        warn_at=admitted_run_limits.warn_at,
    )

    from services.git_integration_worker.cursor_sdk_work_registry_admit import (
        build_cursor_sdk_registry_address,
        record_dispatch_registry_best_effort,
        resolve_registry_seat_name,
    )

    record_dispatch_registry_best_effort(
        dispatch_id=req.dispatch_id,
        thread_id=req.thread_id,
        caller_agent=req.caller_agent or "cursor-sdk",
        seat_name=resolve_registry_seat_name(
            caller_agent=req.caller_agent,
            seat="cursor-sdk",
        ),
        address=build_cursor_sdk_registry_address(
            dispatch_id=req.dispatch_id,
            worker_thread=req.thread_id,
            worktree=_preview_lane_worktree_path(req, cfg),
        ),
        work_key=candidate_work_key,
        resolved_model=config.model_id,
        contract=contract,
        ledger=ledger,
    )

    if req.resume_of:
        parent_row = load_parent_row(ledger, parent_id=req.resume_of)
        if parent_row is not None and parent_row.sdk_agent_id:
            store_dir = resolve_sdk_store_dir(
                parent_id=req.resume_of,
                state_root=parent_row.state_root,
            )
            store_root = str(store_dir) if store_dir is not None else ""
            emit_sdk_worker_resumed(
                dispatch_id=req.dispatch_id,
                resume_of=req.resume_of,
                sdk_agent_id=parent_row.sdk_agent_id,
                state_root=store_root,
                thread_id=req.thread_id,
                execution_id=req.execution_id,
                parent_terminal_status=getattr(parent_row, "terminal_status", None)
                or parent_row.status,
                workspace_inherited_from=req.workspace_inherited_from,
            )

    if not effective_read_only and concurrency_posture is not None:
        emit_write_lease_acquired(
            dispatch_id=req.dispatch_id,
            source_repo=lease_key or dispatch_git_str,
        )

    emit_sdk_lane_selected(
        dispatch_id=req.dispatch_id,
        thread_id=req.thread_id,
        lane=selected_lane,
        reason=lane_reason,
        regime_active=lane_b_regime_active(),
        contract=contract,
        selecting_predicate=lane_selection_predicate(
            reason=lane_reason,
            contract=contract,
            regime_active=lane_b_regime_active(),
        ),
        workspace_inherited_from=req.workspace_inherited_from,
    )

    # Nest park: ledger already moved parent → parked_waiting; transfer capacity
    # to the child before the gated run (child acquire is idempotent if holding).
    if req.nest_under and not effective_read_only:
        parked = await asyncio.to_thread(
            ledger.find_parked_parent_for_child, child_id=req.dispatch_id
        )
        if parked is not None and parked[0] == req.nest_under:
            nest_depth = await asyncio.to_thread(
                ledger.nest_child_depth,
                nest_under=req.nest_under,
                child_dispatch_id=req.dispatch_id,
            )
            try:
                await transfer_capacity_after_park(
                    parent_id=req.nest_under,
                    child_id=req.dispatch_id,
                    source_repo=dispatch_git_str,
                    nest_depth=nest_depth,
                )
            except Exception as exc:
                logger.error(
                    "nest park capacity transfer failed: parent=%s child=%s err=%s",
                    req.nest_under[:8],
                    req.dispatch_id[:8],
                    exc,
                )
                await release_or_restore_for_child(dispatch_id=req.dispatch_id)
                await _mark_terminal_and_promote(
                    dispatch_id=req.dispatch_id,
                    terminal_status="failed",
                    controller=controller,
                    request=request,
                    emit_tag="CURSOR_NEST_PARK_TRANSFER_FAILED",
                )
                return _reject_pre_admission(
                    req,
                    worker_error_code="CURSOR_NEST_PARK_TRANSFER_FAILED",
                    failure_layer="admission",
                    http_status=503,
                    detail_summary=str(exc),
                    retryable=True,
                )

    # Friction 23001: wt-baseline capture is deferred into
    # _run_sdk_dispatch_gated (post slot acquisition) so the admission HTTP
    # response returns immediately. Capturing here blocked the response for
    # ~26s on a 58-path dirty checkout, exceeding Stargate's read timeout and
    # producing false-negative 599s while the dispatch executed anyway.

    # Reserve the admission ticket synchronously. try_admit re-checks drain with
    # no await between the check and the reservation; if a drain began during the
    # ledger.admit await above, it raises and we roll the fresh ledger row back to
    # terminal so it never lingers as a phantom pending dispatch.
    try:
        ticket = controller.try_admit(
            "cursor_sdk",
            op_id=req.dispatch_id,
            route="/api/v1/cursor/dispatch",
        )
    except Draining503 as exc:
        await _rollback_lane_b_mint_if_needed(
            dispatch_id=req.dispatch_id,
            thread_id=req.thread_id,
            source_repo=resolved_source_repo,
            minted_lane_b=minted_lane_b,
            reason="draining503",
        )
        await release_or_restore_for_child(dispatch_id=req.dispatch_id)
        await _mark_terminal_and_promote(
            dispatch_id=req.dispatch_id,
            terminal_status="failed",
            controller=controller,
            request=request,
            emit_tag="CURSOR_DRAINING503_ADMIT",
        )
        return _draining_response(
            exc,
            controller=controller,
            dispatch_id=req.dispatch_id,
            drain_epoch=controller.drain_epoch,
        )

    bus = CursorBusClient()
    task = controller.create_tracked_task(
        _close_ticket_after(
            _run_sdk_dispatch_gated(
                req=req,
                ctx=ctx,
                bus=bus,
                controller=controller,
                worktree_isolated=req.lane == "B" or req.worktree_isolated,
            ),
            controller=controller,
            op_id=req.dispatch_id,
        ),
        op_id=req.dispatch_id,
    )
    ledger.register_task(req.dispatch_id, task)
    ticket.mark_running()
    await asyncio.to_thread(ledger.mark_running, dispatch_id=req.dispatch_id)
    from services.git_integration_worker.cursor_sdk_prompt_expand import (
        giw_prompt_expand_pending,
    )

    resolved_prompt = _resolve_prompt(
        req,
        cfg.source_repo,
        lane_worktree=_preview_lane_worktree_path(req, cfg),
    )
    expand_status = giw_prompt_expand_pending(
        req,
        resolved_prompt,
        handoff_contract=contract,
    )
    if expand_status:
        admission = admission.model_copy(update={"prompt_expand": expand_status})
    from services.git_integration_worker.cursor_sdk_work_registry_admit import (
        registry_next_hint,
    )

    payload = admission.model_dump()
    payload["registry_row_id"] = req.dispatch_id
    payload["_next"] = registry_next_hint(row_id=req.dispatch_id)
    from reasoning_posture_contracts import posture_harness_report

    payload["posture_harness"] = posture_harness_report(
        resolved_prompt, resolved_model=req.model
    )
    return JSONResponse(status_code=200, content=payload)


@router.delete("/dispatch/{dispatch_id}")
async def cancel_cursor_dispatch(
    dispatch_id: str,
    request: Request,
    reason: str | None = Query(None, description="Operator cancel reason."),
    cancelled_by: str | None = Query(None, description="Seat or operator id."),
):
    """Operator cancel for queued/admitted SDK dispatches (ledger authority)."""
    from services.git_integration_worker.cursor_sdk_operator_cancel import (
        operator_cancel_dispatch,
    )

    controller = _controller(request)
    status_code, body = await operator_cancel_dispatch(
        dispatch_id=dispatch_id,
        cancel_reason=reason,
        cancelled_by=cancelled_by,
        controller=controller,
        request=request,
    )
    return JSONResponse(status_code=status_code, content=body)


@router.post(
    "/dispatch/{dispatch_id}/park",
    summary="Park one live dispatch: cancel its run, keep it resumable (steer-restart).",
)
async def park_cursor_dispatch(
    dispatch_id: str, req: ParkDispatchRequest, request: Request
):
    """202 ``park_requested`` / 200 ``already_parked`` / D3 refusal envelope."""
    status_code, body = await park_one_dispatch(
        dispatch_id=dispatch_id,
        intent_id=req.intent_id,
        drain_epoch=req.drain_epoch,
        actor=req.actor,
        reason=req.reason,
        controller=_controller(request),
        mode=req.mode,
        source_repo=_config(request).source_repo,
    )
    return JSONResponse(status_code=status_code, content=body)


@router.post(
    "/dispatch/{dispatch_id}/inject",
    summary="Inject a steer directive on a live dispatch (rung-1, no cancel).",
)
async def inject_cursor_dispatch(
    dispatch_id: str, req: InjectDispatchRequest, request: Request
):
    """202 + pending handle / 404 unknown / 409 not-live / 422 malformed."""
    if not req.directive.strip():
        return JSONResponse(
            status_code=422,
            content=error_envelope(
                code="CURSOR_INJECT_DIRECTIVE_REQUIRED",
                message="directive is required",
                source="git_integration_worker",
                retryable=False,
                data={"dispatch_id": dispatch_id},
            ),
        )
    status_code, body = await inject_one_dispatch(
        dispatch_id=dispatch_id,
        directive=req.directive,
        reason=req.reason,
        actor=req.actor,
        ttl_s=req.ttl_s,
    )
    return JSONResponse(status_code=status_code, content=body)


@router.post(
    "/park-for-restart",
    summary="Park every live dispatch for a manage restart intent (idempotent sweep).",
)
async def park_for_restart_sweep_route(req: ParkForRestartRequest, request: Request):
    """202 ``{requested, refused, already_parked, live_after}`` for the intent."""
    status_code, body = await _park_for_restart(
        intent_id=req.intent_id,
        drain_epoch=req.drain_epoch,
        actor=req.actor,
        reason=req.reason,
        controller=_controller(request),
    )
    return JSONResponse(status_code=status_code, content=body)


@router.get("/dispatch/latest-terminal-conductor")
async def cursor_dispatch_latest_terminal_conductor(
    thread_id: str = Query(..., min_length=1),
) -> dict[str, Any]:
    """Read-only latest terminal conductor row for a worker thread."""
    from services.git_integration_worker.cursor_dispatch_read import (
        latest_terminal_conductor_api_payload,
    )

    payload = latest_terminal_conductor_api_payload(thread_id=thread_id)
    if payload is None:
        raise HTTPException(
            status_code=404,
            detail={"found": False, "thread_id": thread_id},
        )
    return {"found": True, **payload}


@router.get(
    "/dispatch/{dispatch_id}",
    response_model=CursorDispatchResult,
    summary="Read one cursor-sdk dispatch result (ledger + closeout projection).",
)
async def cursor_dispatch_result(
    dispatch_id: str,
    response: Response,
) -> CursorDispatchResult:
    """Read-only ledger projection; emits no new events."""
    from services.git_integration_worker.cursor_dispatch_read import (
        project_dispatch_result,
    )

    ledger = CursorDispatchLedger.instance()
    with ledger._connect() as conn:
        row = conn.execute(
            "SELECT * FROM cursor_sdk_dispatches WHERE dispatch_id=?",
            (dispatch_id,),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="dispatch not found")
    mapped = {k: row[k] for k in row.keys()}
    href = dispatch_result_href(dispatch_id)
    response.headers["Content-Location"] = href
    response.headers["Link"] = f'<{href}>; rel="canonical"'
    return project_dispatch_result(mapped, links_self_href=href)


@router.get("/dispatch-usage-live")
async def cursor_dispatch_usage_live(
    dispatch_id: str = Query(..., min_length=1),
) -> dict[str, Any]:
    """Return the latest stream ``usage_live`` blob for liaison budget backstop."""
    ledger = CursorDispatchLedger.instance()
    with ledger._connect() as conn:
        row = conn.execute(
            "SELECT record_json FROM cursor_sdk_dispatches WHERE dispatch_id=?",
            (dispatch_id,),
        ).fetchone()
    if row is None:
        return {"usage_live": None}
    try:
        data = json.loads(row["record_json"] or "{}")
    except json.JSONDecodeError:
        data = {}
    usage_live = data.get("usage_live") if isinstance(data, dict) else None
    return {"usage_live": usage_live}


@router.get(
    "/concurrency-stats",
    summary=(
        "Rolling-window write-implement overlap + post-floor ambient:* census. "
        "Omitted windows default to CURSOR_SDK_CONCURRENCY_STATS_RETENTION_DAYS "
        "(14) ending at current UTC."
    ),
)
async def cursor_concurrency_stats(
    request: Request,
    window_start: str | None = Query(
        None,
        description=(
            "ISO window start (inclusive). When omitted, defaults to "
            "CURSOR_SDK_CONCURRENCY_STATS_RETENTION_DAYS before window_end "
            "(or current UTC when window_end is also omitted)."
        ),
    ),
    window_end: str | None = Query(
        None,
        description="ISO window end (inclusive). Defaults to current UTC when omitted.",
    ),
) -> dict:
    from services.git_integration_worker.cursor_sdk_concurrency_meter import (
        active_work_lane_fields,
        concurrency_stats,
    )

    cfg = _config(request)
    closeout_root = cfg.source_repo / "tmp" / "reviews" / "closeouts"
    payload = await asyncio.to_thread(
        concurrency_stats,
        closeout_root=closeout_root,
        source_repo=cfg.source_repo,
        window_start=window_start,
        window_end=window_end,
    )
    payload.update(
        await asyncio.to_thread(active_work_lane_fields, source_repo=cfg.source_repo)
    )
    return payload


@router.get(
    "/branch-debt",
    summary="Open Lane-B branch debt: who owes which branch, and for how long.",
)
async def cursor_branch_debt() -> dict:
    from services.git_integration_worker.cursor_sdk_branch_debt import (
        lane_hygiene_snapshot,
    )

    return await asyncio.to_thread(lane_hygiene_snapshot)


@router.post(
    "/branch-discharge",
    summary="Retire a lane branch: landed (content-probed) or discard (reasoned).",
)
async def cursor_branch_discharge(
    req: BranchDischargeRequest, request: Request
) -> dict:
    """One call, both honest exits — the clean path a lane is asked to take."""
    from services.git_integration_worker.cursor_sdk_branch_debt import (
        get_branch_debt,
        resolve_debt_source_repo,
    )
    from services.git_integration_worker.cursor_sdk_branch_discharge import (
        discharge,
        resolve_completing_dispatch_id,
    )

    cfg = _config(request)
    debt = get_branch_debt(branch_name=req.branch)
    discharge_repo = resolve_debt_source_repo(
        debt.source_repo if debt is not None else None,
        hub=cfg.source_repo,
        projects_root=cfg.dispatch_workspace,
    )
    result = await asyncio.to_thread(
        discharge,
        repo=discharge_repo,
        branch_name=req.branch,
        verb=req.verb,
        reason=req.reason,
        completing_dispatch_id=resolve_completing_dispatch_id(
            req.completing_dispatch_id
        ),
    )
    payload = {
        "discharged": result.discharged,
        "branch": result.branch,
        "verb": result.verb,
        "tip_sha": result.tip_sha,
        "archive_tag": result.archive_tag,
        "archive_skipped_reason": result.archive_skipped_reason,
        "refused_reason": result.refused_reason,
    }
    if result.worktree_release:
        payload["worktree_release"] = result.worktree_release
    if result.probe is not None:
        divergence = None
        if result.probe.divergence is not None:
            div = result.probe.divergence
            divergence = {
                "behind_by": div.behind_by,
                "ahead_by": div.ahead_by,
                "files_changed": div.files_changed,
                "insertions": div.insertions,
                "deletions": div.deletions,
                "measured": div.measured,
            }
        payload["probe"] = {
            "landed": result.probe.landed,
            "differing_paths": result.probe.differing_paths,
            "missing_paths": result.probe.missing_paths,
            "divergence": divergence,
            "patch_id_note": result.probe.patch_id_note,
        }
    if not result.discharged:
        return JSONResponse(status_code=409, content=payload)  # type: ignore[return-value]
    return payload


@router.post(
    "/lane-worktree/release",
    summary="Operator release of a terminal lane worktree (explicit lead release).",
)
async def cursor_lane_worktree_release(
    req: LaneWorktreeReleaseRequest, request: Request
) -> dict:
    """Release a lane worktree waiving only the UNHARVESTED gate (AMEND-A)."""
    from services.git_integration_worker.cursor_sdk_worktree_release import (
        release_lane_worktree,
    )

    cfg = _config(request)
    actor = req.actor or "operator"
    result = await asyncio.to_thread(
        release_lane_worktree,
        source_repo=cfg.source_repo,
        thread_id=req.thread_id,
        dispatch_id=req.dispatch_id,
        allow_unharvested=True,
        reason=f"operator_release:{actor}",
        actor=actor,
    )
    return {
        "released": result.released,
        "refusal": result.refusal.value if result.refusal else None,
    }
