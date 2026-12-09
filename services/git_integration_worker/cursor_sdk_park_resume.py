"""Auto-resume parked cursor-sdk dispatches after a GIW restart (spec D5).

Recovery for park state belongs to the authority that holds the rows: GIW's
own ``startup_ledger_reconcile`` (and the periodic ``reconcile_stale_leases``
tick for rows refused on the first pass) walks ``open_park_rows`` oldest-first
and re-admits each as an ordinary ``resume_of`` child through the same
admission path the POST route uses — lane binding (S1 re-pin), write lease,
work-key identity, resume eligibility all apply; N parked rows re-enter under
the existing concurrency cap, no herd.

The child inherits the parent's identity surface (``thread_id``,
``execution_id``, ``caller_agent``, model + knobs, packet/message, contract,
skills, lane/worktree, ``work_key``) and carries a versioned PARK-RESUME
preamble ahead of the unchanged packet so the agent continues rather than
restarts. Expiry (``CURSOR_SDK_PARK_AUTO_RESUME_TTL_S``) only stops automatic
re-admission; manual ``team_dispatch(resume_of=…)`` stays possible until the
resume-retain TTL.

Auto-resume requires ``worker_started_at > parked_at``. A mid-life
``recycle_giw`` cancel that clears ``_draining`` is not a restart
(specimen 2026-09-20 ``auto-a479e8e67316-r1`` on PID 1072566).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from universal_logging import get_logger

from services.git_integration_worker.config import WorkerConfig, load_config
from services.git_integration_worker.cursor_bus import CursorBusClient
from services.git_integration_worker.cursor_dispatch_ledger import (
    CursorDispatchLedger,
)
from services.git_integration_worker.cursor_sdk_ledger_hop import merge_hop_patch
from services.git_integration_worker.cursor_sdk_packet import _IMPLEMENT_PREAMBLE
from services.git_integration_worker.cursor_sdk_park_events import (
    emit_sdk_park_expired,
    emit_sdk_park_resume_admitted,
    emit_sdk_park_resume_refused,
)
from services.git_integration_worker.cursor_sdk_park_ledger import (
    ParkRow,
    bump_resume_attempt,
    mark_park_expired,
    mark_park_resumed,
    open_park_rows,
    park_auto_resume_ttl_s,
    record_resume_refusal,
)
from services.git_integration_worker.cursor_sdk_resume import (
    resume_eligibility_reason,
)
from services.git_integration_worker.cursor_sdk_satellite_workspace import (
    recorded_workspace,
)
from services.git_integration_worker.models.cursor_api import CursorDispatchRequest

logger = get_logger(__name__)

PARK_RESUME_PREAMBLE_VERSION = 1
ADMITTED_VIA_PARK_RESUME = "giw_park_resume"
RESUME_REFUSAL_SAME_PROCESS = "same_process"
# Boot stamps this reason when rewiring unparked running orphans; same-process
# refuse must not apply — park and worker start share this boot (cdp-ask parity).
BOOT_REWIRE_REASON = "giw_boot_rewire"
# Density ignored-steer on conductor rows is not a restart. Refusing until the
# next GIW boot strands the conductor (and any CDP reply still unread) until
# the worktree is gone (a:37450). Tier-B investigate/confer rows close out
# instead of PARK-RESUME (wrap-up steer was the terminal instruction).
DENSITY_HARNESS_IGNORED_STEER_REASON = "density-harness-ignored-steer"
_TIER_B_DENSITY_STEER_CONTRACTS = frozenset({"investigate", "confer"})
_SAME_PROCESS_RESUME_EXEMPT = frozenset(
    {BOOT_REWIRE_REASON, DENSITY_HARNESS_IGNORED_STEER_REASON}
)
_SAME_PROCESS_SKIPPED: set[str] = set()

_PREAMBLE_TEMPLATE = (
    "PARK-RESUME v{version} — substrate notice, not operator prose.\n"
    "You are the same agent as dispatch {parent} on agent-bus:{thread_id}. GIW parked "
    "you at {parked_at} for restart intent {intent_id} ({reason}); the substrate is "
    "back at code_version {code_version}.\n"
    "Your run was cancelled after {tool_call_count} tool calls; last tool calls: "
    "{last_tool_calls}.\n"
    "Treat the last one as NOT completed unless you verify its effect. Partial "
    "harvest: {sidecar_uri}.\n"
    "Continue from your own CHECKPOINT/journal; do not redo completed writes; do "
    "not restart the task.\n"
    "The packet below is unchanged from your original brief."
)


def render_park_resume_preamble(row: ParkRow, *, code_version: str) -> str:
    """Versioned PARK-RESUME notice prepended to the child's prompt."""
    park = row.park
    last_calls = park.get("last_tool_calls") or []
    rendered_calls = (
        ", ".join(
            f"{c.get('tool_name', '?')}[{c.get('status', '?')}]"
            for c in last_calls
            if isinstance(c, dict)
        )
        or "none observed"
    )
    return _PREAMBLE_TEMPLATE.format(
        version=PARK_RESUME_PREAMBLE_VERSION,
        parent=row.dispatch_id,
        thread_id=row.thread_id,
        parked_at=row.parked_at or park.get("parked_at") or "unknown",
        intent_id=row.park_intent_id or park.get("intent_id") or "none",
        reason=park.get("reason") or "restart",
        code_version=code_version,
        tool_call_count=park.get("tool_call_count", 0),
        last_tool_calls=rendered_calls,
        sidecar_uri=park.get("sidecar_uri") or "none",
    )


def _parse_iso(raw: str | None) -> datetime | None:
    text = (raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def process_started_after_park(
    worker_started_at: str | None, parked_at: str | None
) -> bool:
    """True only when this GIW boot is strictly after the row was parked."""
    started = _parse_iso(worker_started_at)
    parked = _parse_iso(parked_at)
    if started is None or parked is None:
        return False
    return started > parked


def child_dispatch_id(row: ParkRow, *, attempt: int) -> str:
    """Deterministic per-attempt child id so a retried admit hits ledger idempotency."""
    return f"{row.dispatch_id}-r{attempt}"


def build_park_resume_request(
    row: ParkRow,
    *,
    attempt: int,
    code_version: str,
    hub: Path | None = None,
) -> CursorDispatchRequest:
    """Mint the ``resume_of`` child request from the parent's durable record.

    Same builder shape as ``CursorDispatchLedger.load_promoted_request``: the
    wire fields come back out of ``record_json``; identity columns
    (``execution_id``, ``work_key``, ``source_ref``) are inherited so the
    caller's ``poll_hint`` and the work-identity gate see one lineage.
    """
    record = row.record
    contract = str(record.get("handoff_contract") or row.contract or "").lower() or None
    original_preamble = str(record.get("prompt_preamble") or "").strip()
    if not original_preamble and contract == "implement":
        original_preamble = _IMPLEMENT_PREAMBLE
    notice = render_park_resume_preamble(row, code_version=code_version)
    preamble = (
        f"{notice}\n\n{original_preamble}".strip() if original_preamble else notice
    )
    lane = record.get("lane")
    worktree_path = record.get("worktree_path")
    worktree_isolated = bool(record.get("worktree_isolated", False))
    if lane == "A":
        # Explicit A is refused at admit (CURSOR_LANE_A_REFUSED). Legacy park
        # rows still store it; omit so select_lane can assign after the gate.
        worktree_path = None
        worktree_isolated = False
        lane = None
    req = CursorDispatchRequest(
        thread_id=row.thread_id,
        model=str(record.get("model") or row.resolved_model),
        dispatch_id=child_dispatch_id(row, attempt=attempt),
        execution_id=row.execution_id or row.dispatch_id,
        request_id=record.get("request_id"),
        caller_agent=row.caller_agent,
        packet_path=record.get("packet_path") or row.packet_path,
        message=record.get("message"),
        handoff_contract=contract,
        prompt_preamble=preamble,
        skills=record.get("skills"),
        model_knobs=record.get("model_knobs"),
        read_only=CursorDispatchLedger.instance().read_read_only(
            dispatch_id=row.dispatch_id
        ),
        lane=lane if lane in ("A", "B") else None,
        workspace=recorded_workspace(
            record=record,
            source_repo=row.source_repo,
            hub=hub if hub is not None else load_config().source_repo,
        ),
        worktree_isolated=worktree_isolated,
        worktree_path=worktree_path,
        admitted_via=ADMITTED_VIA_PARK_RESUME,
        work_key=row.work_key,
        source_ref=row.source_ref,
        resume_of=row.dispatch_id,
    )
    if record.get("ban_override") is True:
        req = req.model_copy(
            update={
                "ban_override": True,
                "ban_override_reason": record.get("ban_override_reason"),
                "model_ban_override_event_id": record.get(
                    "model_ban_override_event_id"
                ),
            }
        )
    req.stamp_inherited_workspace(row.dispatch_id)
    return req


@dataclass(slots=True)
class ParkResumeSummary:
    admitted: list[tuple[str, str]] = field(default_factory=list)
    refused: list[tuple[str, str]] = field(default_factory=list)
    expired: list[str] = field(default_factory=list)
    reconciled: list[tuple[str, str]] = field(default_factory=list)
    closed: list[str] = field(default_factory=list)


def _existing_child(parent_id: str) -> str | None:
    """A child already admitted for this parent (crash between admit and stamp)."""
    ledger = CursorDispatchLedger.instance()
    with ledger._connect() as conn:
        row = conn.execute(
            "SELECT dispatch_id FROM cursor_sdk_dispatches "
            "WHERE resume_of=? AND record_json LIKE ? "
            "ORDER BY rowid DESC LIMIT 1",
            (parent_id, f'%"admitted_via":"{ADMITTED_VIA_PARK_RESUME}"%'),
        ).fetchone()
    return str(row["dispatch_id"]) if row is not None else None


def _is_conductor(row: ParkRow) -> bool:
    from services.git_integration_worker.cursor_sdk_conductor_identity import (
        is_conductor_dispatch_row,
    )

    return is_conductor_dispatch_row({"contract": row.contract})


def _stamp_hop_successor(parent_id: str, child_id: str) -> None:
    ledger = CursorDispatchLedger.instance()
    with ledger._connect() as conn:
        row = conn.execute(
            "SELECT record_json FROM cursor_sdk_dispatches WHERE dispatch_id=?",
            (parent_id,),
        ).fetchone()
        if row is None:
            return
        merged = merge_hop_patch(
            str(row["record_json"] or "{}"), {"hop_successor": child_id}
        )
        conn.execute(
            "UPDATE cursor_sdk_dispatches SET record_json=? WHERE dispatch_id=?",
            (merged, parent_id),
        )


def _response_code(response: Any) -> str:
    try:
        body = json.loads(bytes(response.body).decode() or "{}")
    except (ValueError, TypeError, AttributeError):
        return f"http_{getattr(response, 'status_code', '?')}"
    if isinstance(body, dict):
        code = body.get("code") or body.get("status")
        if code:
            return str(code)
    return f"http_{getattr(response, 'status_code', '?')}"


async def _post_resumed_turn(
    bus: CursorBusClient, *, row: ParkRow, child_id: str, attempt: int
) -> None:
    payload = {
        "status": "resumed",
        "resume_of": row.dispatch_id,
        "dispatch_id": child_id,
        "execution_id": row.execution_id or row.dispatch_id,
        "intent_id": row.park_intent_id,
        "attempt": attempt,
        "admitted_via": ADMITTED_VIA_PARK_RESUME,
    }
    result = await bus.reply(
        thread_id=row.thread_id,
        to_agent=row.caller_agent or "dispatch",
        from_agent="cursor-sdk",
        subject=(
            f"cursor-sdk dispatch {child_id} RESUMED "
            f"(resume_of {row.dispatch_id}, restart {row.park_intent_id or 'none'})"
        ),
        body=f"```json\n{json.dumps(payload, indent=2, sort_keys=True)}\n```",
    )
    if result.status_code >= 400:
        logger.error(
            "cursor-sdk RESUMED turn post failed child=%s status=%s body=%s",
            child_id,
            result.status_code,
            result.body,
        )


async def _close_tier_b_ignored_density_park(
    row: ParkRow, bus: CursorBusClient
) -> bool:
    """Terminal close for Tier-B ignored wrap-up steer — no ``resume_of`` child."""
    from services.git_integration_worker.routes.cursor_sdk import _terminate_link

    if not mark_park_expired(parent_id=row.dispatch_id):
        return False
    emit_sdk_park_expired(
        parent_dispatch_id=row.dispatch_id,
        parked_at=row.parked_at,
        ttl_s=0,
    )
    await _terminate_link(
        bus,
        thread_id=row.thread_id,
        terminal_status="cancelled",
        execution_id=row.execution_id or row.dispatch_id,
    )
    await bus.reply(
        thread_id=row.thread_id,
        to_agent=row.caller_agent or "dispatch",
        from_agent="cursor-sdk",
        subject=(
            f"cursor-sdk dispatch {row.dispatch_id} CLOSED "
            "(density harness Tier-B wrap-up; no auto-resume)"
        ),
        body=(
            f"Park reason {DENSITY_HARNESS_IGNORED_STEER_REASON} on contract "
            f"{row.contract or 'unknown'}: substrate closes the row without a "
            "PARK-RESUME child. Relay harvests the partial sidecar if present."
        ),
    )
    return True


async def _expire(row: ParkRow, bus: CursorBusClient) -> bool:
    """Stamp expiry once; emit, close the link, post the awareness turn. False if already done."""
    from services.git_integration_worker.routes.cursor_sdk import _terminate_link

    if not mark_park_expired(parent_id=row.dispatch_id):
        return False
    emit_sdk_park_expired(
        parent_dispatch_id=row.dispatch_id,
        parked_at=row.parked_at,
        ttl_s=park_auto_resume_ttl_s(),
    )
    # The link stayed open through the park for the child that never came;
    # close it now so the caller's poll_hint terminates honestly.
    await _terminate_link(
        bus,
        thread_id=row.thread_id,
        terminal_status="cancelled",
        execution_id=row.execution_id or row.dispatch_id,
    )
    await bus.reply(
        thread_id=row.thread_id,
        to_agent=row.caller_agent or "dispatch",
        from_agent="cursor-sdk",
        subject=f"cursor-sdk dispatch {row.dispatch_id} PARK EXPIRED (no auto-resume)",
        body=(
            f"Auto-resume TTL ({park_auto_resume_ttl_s()}s) elapsed for parked dispatch "
            f"{row.dispatch_id} (restart {row.park_intent_id or 'none'}). Manual "
            f"team_dispatch(resume_of={row.dispatch_id}, reuse_thread={row.thread_id}) "
            "remains possible until the resume-retain TTL."
        ),
    )
    return True


async def resume_parked_dispatches(
    *,
    cfg: WorkerConfig,
    controller: Any,
    code_version: str,
    bus: CursorBusClient | None = None,
) -> ParkResumeSummary:
    """Re-admit every open park row (oldest first); idempotent on ``park_resumed_by``."""
    from services.git_integration_worker.routes.cursor_sdk import admit_cursor_dispatch

    summary = ParkResumeSummary()
    bus = bus or CursorBusClient()
    ledger = CursorDispatchLedger.instance()
    for row in open_park_rows():
        if controller.is_draining():
            break
        if row.expired:
            if await _expire(row, bus):
                summary.expired.append(row.dispatch_id)
            continue
        park_reason = str(row.park.get("reason") or "")
        if (
            park_reason == DENSITY_HARNESS_IGNORED_STEER_REASON
            and str(row.contract or "").lower() in _TIER_B_DENSITY_STEER_CONTRACTS
        ):
            if await _close_tier_b_ignored_density_park(row, bus):
                summary.closed.append(row.dispatch_id)
            continue
        if not process_started_after_park(controller.worker_started_at, row.parked_at):
            # Boot-rewire parks share this boot. Conductor density ignored-steer
            # parks are not restarts — same-process refuse strands them (a:37450).
            if park_reason not in _SAME_PROCESS_RESUME_EXEMPT:
                if row.dispatch_id not in _SAME_PROCESS_SKIPPED:
                    _SAME_PROCESS_SKIPPED.add(row.dispatch_id)
                    logger.info(
                        "cursor-sdk park resume skipped same-process parent=%s "
                        "worker_started_at=%s parked_at=%s",
                        row.dispatch_id,
                        controller.worker_started_at,
                        row.parked_at,
                    )
                summary.refused.append((row.dispatch_id, RESUME_REFUSAL_SAME_PROCESS))
                continue
        existing = _existing_child(row.dispatch_id)
        if existing is not None:
            mark_park_resumed(parent_id=row.dispatch_id, child_id=existing)
            summary.reconciled.append((row.dispatch_id, existing))
            continue
        reason = resume_eligibility_reason(ledger, parent_id=row.dispatch_id)
        if reason is not None:
            attempt = bump_resume_attempt(parent_id=row.dispatch_id)
            record_resume_refusal(parent_id=row.dispatch_id, reason=reason)
            emit_sdk_park_resume_refused(
                parent_dispatch_id=row.dispatch_id, reason=reason, attempt=attempt
            )
            summary.refused.append((row.dispatch_id, reason))
            continue
        attempt = bump_resume_attempt(parent_id=row.dispatch_id)
        req = build_park_resume_request(
            row, attempt=attempt, code_version=code_version, hub=cfg.source_repo
        )
        response = await admit_cursor_dispatch(req, cfg=cfg, controller=controller)
        if response.status_code not in (200, 202):
            code = _response_code(response)
            record_resume_refusal(parent_id=row.dispatch_id, reason=code)
            emit_sdk_park_resume_refused(
                parent_dispatch_id=row.dispatch_id, reason=code, attempt=attempt
            )
            summary.refused.append((row.dispatch_id, code))
            logger.warning(
                "cursor-sdk park resume refused parent=%s child=%s attempt=%s code=%s",
                row.dispatch_id,
                req.dispatch_id,
                attempt,
                code,
            )
            continue
        mark_park_resumed(parent_id=row.dispatch_id, child_id=req.dispatch_id)
        if _is_conductor(row):
            _stamp_hop_successor(row.dispatch_id, req.dispatch_id)
        emit_sdk_park_resume_admitted(
            parent_dispatch_id=row.dispatch_id,
            child_dispatch_id=req.dispatch_id,
            thread_id=row.thread_id,
            intent_id=row.park_intent_id,
            code_version=code_version,
            attempt=attempt,
            workspace_inherited_from=req.workspace_inherited_from,
        )
        await _post_resumed_turn(
            bus, row=row, child_id=req.dispatch_id, attempt=attempt
        )
        summary.admitted.append((row.dispatch_id, req.dispatch_id))
        logger.info(
            "cursor-sdk park resumed parent=%s child=%s intent=%s code_version=%s",
            row.dispatch_id,
            req.dispatch_id,
            row.park_intent_id,
            code_version,
        )
    return summary


__all__ = [
    "ADMITTED_VIA_PARK_RESUME",
    "BOOT_REWIRE_REASON",
    "DENSITY_HARNESS_IGNORED_STEER_REASON",
    "PARK_RESUME_PREAMBLE_VERSION",
    "RESUME_REFUSAL_SAME_PROCESS",
    "ParkResumeSummary",
    "build_park_resume_request",
    "child_dispatch_id",
    "process_started_after_park",
    "render_park_resume_preamble",
    "resume_parked_dispatches",
]
