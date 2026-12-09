"""FastAPI satellite for Jupiter CDP project-ask execution and drain surfaces.

The service exposes recorded execution admission separately from the cached
browser-attachment projection used by restart safety.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time

from chat_harvest.dom_observation_request import ChatObserveRequest
from claude_bundles.cdp_registry.custody import RegistrationPaused
from claude_bundles.cdp_registry.dormant import reap_dead_holder_tab_rows
from deploy_identity.code_version import resolve_code_version
from deploy_identity.tree_state import peek_tree_state, refresh_tree_state
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, ValidationError
from universal_protocol.errors import ProtocolError

from cdp_ask.attended_operator import (
    AttendedResolveDormant,
    AttendedResolveSuccess,
    dormant_to_http_body,
    refused_http_status,
    refused_to_http_body,
    resolve_attended_operator,
    success_to_http_body,
)
from cdp_ask.chat_session_harvest import execute_harvest as execute_chat_session_harvest
from cdp_ask.chat_session_harvest import execute_probe as execute_chat_session_probe
from cdp_ask.chat_session_models import ChatHarvestRequest, ChatPasteRequest
from cdp_ask.chat_session_observe import execute_observe
from cdp_ask.chat_session_paste import execute_paste as execute_chat_session_paste
from cdp_ask.code_project_submit import (
    CodeProjectPreflightRequest,
    CodeProjectRecordRequest,
    CodeProjectSubmitRequest,
)
from cdp_ask.code_project_submit import (
    execute_preflight as execute_code_project_preflight,
)
from cdp_ask.code_project_submit import (
    execute_record as execute_code_project_record,
)
from cdp_ask.code_project_submit import (
    execute_submit as execute_code_project_submit,
)
from cdp_ask.cse_session_custody import (
    CustodyListResponse,
    CustodyNotFound,
    CustodyRow,
    custody_list,
    custody_not_found,
    custody_row,
)
from cdp_ask.cse_session_harvest import execute_harvest
from cdp_ask.cse_session_models import (
    DetachRequest,
    HarvestRequest,
    PasteRequest,
    ProvenanceQuery,
    RetireBindingRequest,
)
from cdp_ask.cse_session_paste import execute_paste
from cdp_ask.cse_session_provenance import resolve_public_provenance
from cdp_ask.display_chat_models import DisplayChatPasteRequest
from cdp_ask.display_chat_paste import execute_display_chat_paste
from cdp_ask.execution_ladder import finish_execution, guard_execution
from cdp_ask.execution_resume import hydrate_in_flight, spawn_resume
from cdp_ask.execution_store import ExecutionStore
from cdp_ask.followup import execute_followup
from cdp_ask.followup_events import (
    cdp_ask_attended_refused,
    cdp_ask_attended_resolve,
    cdp_ask_lane_current_resolve,
)
from cdp_ask.followup_events import (
    emit as emit_followup_event,
)
from cdp_ask.grok_routing_read_route import grok_window_routing_http_response
from cdp_ask.models import (
    AbortExecutionResponse,
    ExecutionPollResponse,
    FollowupProjectAskRequest,
    FollowupProjectAskResponse,
    SubmitProjectAskRequest,
    SubmitProjectAskResponse,
)
from cdp_ask.occupancy_projection import CdpOccupancyProjection
from cdp_ask.page_liveness import LadderCallbacks
from cdp_ask.reattach_house import ReattachHouseRequest, resolve_reattach_house
from cdp_ask.registry_hygiene_loop import RegistryHygieneLoop
from cdp_ask.runner import (
    peek_harvest_root_health,
    poll_banner_fields_from_harvest,
    refresh_harvest_root_health,
    run_execution,
    verify_harvest_root,
)
from cdp_ask.standing_pins import (
    peek_health_projections,
    refresh_health_projections,
    resolve_cdp_ask_browser_cdp_url,
)

logger = logging.getLogger(__name__)

_BIND_ADDRESS_BY = "cse_session.bind_address"


class BindAddressRequest(BaseModel):
    """Repair bind: attach a archived seat URL to an existing registration row."""

    registration_id: str = Field(min_length=1)
    chat_url: str = Field(min_length=1)
    parent_thread: str | None = None
    reason: str = Field(min_length=1, default="repair_bind_address")
    dry_run: bool = True
    caller_agent: str | None = None


def execute_bind_address(req: BindAddressRequest) -> dict[str, object]:
    """Bind a unified or Cowork seat URL; optional ``parent_thread`` bus associate."""
    from claude_bundles import cdp_registry_store as store
    from claude_bundles.cdp_registry.execution_state import row_execution_in_flight
    from claude_bundles.cdp_registry.session_address import (
        bind_session_address,
        holder_projection_applies,
    )
    from claude_bundles.cse_url import (
        BINDABLE_SEAT_KINDS,
        claude_seat_identity_key,
        parse_claude_seat_address,
    )

    parsed = parse_claude_seat_address(req.chat_url)
    if parsed is None or parsed.kind not in BINDABLE_SEAT_KINDS:
        raise ProtocolError(
            code="not_session_address",
            message="chat_url is not a Claude session seat address",
            source="rpc",
            retryable=False,
        )

    reg_id = req.registration_id.strip()
    canonical = parsed.canonical_url
    row = store.load_active().get(reg_id)
    if not isinstance(row, dict):
        return {"ok": False, "code": "missing_row", "registration_id": reg_id}

    prior = str(row.get("chat_url") or "").strip()
    prior_key = claude_seat_identity_key(prior)
    exec_id = str(row.get("execution_id") or "").strip() or None

    if prior_key and prior_key != canonical:
        raise ProtocolError(
            code="already_bound",
            message="registration already bound to a different chat_url",
            source="rpc",
            retryable=False,
            data={"registration_id": reg_id, "chat_url": prior},
        )
    if row_execution_in_flight(row):
        raise ProtocolError(
            code="in_flight",
            message="registration has an in-flight execution",
            source="rpc",
            retryable=False,
            data={"registration_id": reg_id},
        )

    preview = {
        "registration_id": reg_id,
        "chat_url": canonical,
        "parent_thread": (req.parent_thread or "").strip() or None,
        "dry_run": req.dry_run,
    }
    if req.dry_run:
        return {"ok": True, **preview, "would_write": True, "stamp": "skipped_dry_run"}

    bound = bind_session_address(
        reg_id,
        chat_url=canonical,
        execution_id=exec_id,
        bound_by=_BIND_ADDRESS_BY,
        attach_proof="repair_harvest_url",
    )
    if not bound:
        return {
            "ok": False,
            "code": "bind_refused",
            **preview,
        }

    parent = (req.parent_thread or "").strip()
    association: dict[str, object] | None = None
    stamp = "skipped_no_parent_thread"
    stamp_error: str | None = None
    if parent:
        from agent_bus_store.db.cse_associations import associate_cse

        association = associate_cse(
            thread_id=parent,
            cse_chat_url=canonical,
            cse_registration_id=reg_id,
            bound_by=_BIND_ADDRESS_BY,
            evidence=(req.reason or "repair_bind_address").strip(),
            holder_projection=holder_projection_applies(row),
        )
        from agent_bus_store.db.turns import insert_turn
        from hop_handoff.body import build_seat_registration_stamp

        stamp_body = build_seat_registration_stamp(
            successor_birth_id=exec_id or reg_id,
            registration_id=reg_id,
            execution_id=exec_id,
            parent_thread=parent,
            chat_url=canonical,
        )
        try:
            insert_turn(
                thread=parent,
                from_agent="cursor-auto",
                to_agent="cursor",
                subject=f"SEAT_REGISTRATION — {reg_id}",
                body=stamp_body,
            )
            stamp = "posted"
        except Exception as exc:  # noqa: BLE001 — bind stands; stamp failure is advisory
            logger.warning(
                "bind_address seat stamp failed registration_id=%s",
                reg_id,
                exc_info=True,
            )
            stamp = "failed"
            stamp_error = type(exc).__name__
    return {
        "ok": True,
        "bound": bound,
        "idempotent": prior_key == canonical,
        "stamp": stamp,
        "stamp_error": stamp_error,
        **preview,
        "association": association,
    }


_CHAT_SESSION_REFUSE_409 = frozenset(
    {"use_cse_session", "grant_required", "relay_lock_fresh"}
)


def _chat_session_refuse_body(code: str, message: str) -> dict[str, object]:
    return {
        "code": code,
        "message": message,
        "source": "gateway",
        "retryable": False,
        "data": {},
    }


class StandingPinHealthModel(BaseModel):
    """Advisory health projection for one standing CDP display pin reported on ``/health``."""

    state: str
    source: str
    observed_at: str


class HealthResponse(BaseModel):
    """Liveness plus the running code version and process identity.

    ``code_version`` exists so the fleet propagation rule
    (``git merge-base --is-ancestor <sha> <running_sha>``) is applicable to
    this satellite. Same field name and same resolution mechanism as
    ``mcp-server`` /health and ``git_integration_worker`` liveness; ``unknown``
    when the process cannot attribute a SHA to its own loaded code.

    ``pid`` is ``os.getpid()`` of the uvicorn process serving ``/health`` —
    same field GIW liveness / MCP ``health_json`` use for
    ``strong_process_identity``.

    ``tree_state`` is checkout porcelain (dirty|clean|unknown). It does not
    upgrade ``code_version`` into proof-of-live on a dirty tree.

    ``displays`` and ``standing_pins`` are advisory projections served from a
    background-refreshed cache — not journal-backed authority.

    ``harvest_root_ok`` reports cached harvest-root reachability; it does not
    gate ``status``. ``status`` is ``ok`` whenever this process serves ``/health``.
    """

    status: str
    harvest_root: str
    harvest_root_ok: bool
    registry_hygiene: str
    code_version: str
    pid: int
    tree_state: str
    displays: dict[str, str] = {}
    standing_pins: dict[str, StandingPinHealthModel] = {}
    browser_cdp_url: str = ""
    browser_cdp_via: str = ""


def create_app(*, store: ExecutionStore | None = None) -> FastAPI:
    """Create the CDP satellite application with execution and occupancy state."""
    app = FastAPI(
        title="CDP Project Ask",
        description="Jupiter satellite for claude.ai CDP sealed asks",
    )

    @app.exception_handler(RegistrationPaused)
    async def _registration_paused_handler(
        _request: Request, exc: RegistrationPaused
    ) -> JSONResponse:
        return JSONResponse(status_code=409, content=exc.to_dict())

    execution_store = store or ExecutionStore()
    occupancy = CdpOccupancyProjection()
    registry_hygiene = RegistryHygieneLoop()

    def _deregister(registration_id: str) -> None:
        from claude_bundles import cdp_registry

        cdp_registry.deregister_lane(registration_id, kill=True)

    execution_store.bind_deregister(_deregister)
    execution_store.bind_occupancy(occupancy)
    _tree_refresh_task: asyncio.Task[None] | None = None
    _health_cache_refresh_task: asyncio.Task[None] | None = None
    _health_code_version = resolve_code_version()

    async def _tree_state_refresh_loop() -> None:
        while True:
            try:
                await asyncio.to_thread(refresh_tree_state)
            except Exception:  # noqa: BLE001 — refresh must not kill the loop
                logger.warning("tree_state background refresh failed", exc_info=True)
            await asyncio.sleep(15)

    async def _health_cache_refresh_loop() -> None:
        while True:
            try:
                await asyncio.to_thread(refresh_harvest_root_health)
            except Exception:  # noqa: BLE001 — refresh must not kill the loop
                logger.warning(
                    "harvest_root health background refresh failed", exc_info=True
                )
            try:
                await asyncio.to_thread(refresh_health_projections)
            except Exception:  # noqa: BLE001 — refresh must not kill the loop
                logger.warning(
                    "standing_pins health background refresh failed", exc_info=True
                )
            await asyncio.sleep(15)

    @app.on_event("startup")
    async def _startup() -> None:
        nonlocal _tree_refresh_task, _health_cache_refresh_task
        os.environ.setdefault("CDP_REGISTRY_SEAT_AUTHORITY", "1")
        await asyncio.to_thread(verify_harvest_root)
        await asyncio.to_thread(refresh_harvest_root_health)
        await asyncio.to_thread(refresh_health_projections)
        # Durable in-flight rows first: boot_reconcile then refuses their hosts
        # as already_live_execution instead of orphaning them (a:36948).
        adopted = await hydrate_in_flight(execution_store)
        if adopted:
            logger.warning(
                "boot adopted in-flight executions: %s",
                [rec.execution_id for rec in adopted],
            )
        await asyncio.to_thread(reap_dead_holder_tab_rows)
        reaped = await execution_store.boot_reconcile()
        if reaped:
            logger.warning("boot reconcile reaped orphaned lanes: %s", reaped)
        await execution_store.start()
        await registry_hygiene.start()
        for rec in adopted:
            await spawn_resume(execution_store, rec, trigger="boot")
        refresh_flag = os.environ.get("CDP_ASK_TREE_STATE_REFRESH", "1").strip().lower()
        if refresh_flag not in ("0", "false", "no"):
            _tree_refresh_task = asyncio.create_task(_tree_state_refresh_loop())
        health_refresh_flag = (
            os.environ.get("CDP_ASK_HEALTH_CACHE_REFRESH", "1").strip().lower()
        )
        if health_refresh_flag not in ("0", "false", "no"):
            _health_cache_refresh_task = asyncio.create_task(
                _health_cache_refresh_loop()
            )

    @app.on_event("shutdown")
    async def _shutdown() -> None:
        nonlocal _tree_refresh_task, _health_cache_refresh_task
        if _tree_refresh_task is not None:
            _tree_refresh_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await _tree_refresh_task
            _tree_refresh_task = None
        if _health_cache_refresh_task is not None:
            _health_cache_refresh_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await _health_cache_refresh_task
            _health_cache_refresh_task = None
        await registry_hygiene.stop()
        await execution_store.stop()

    @app.get("/v1/project-ask/registry")
    async def registry_document() -> dict[str, object]:
        """Fleet registry document — vocabulary-filtered seat rows for hub readers."""
        from claude_bundles.cdp_registry_document import (
            build_registry_document,
            registry_unavailable_document,
        )
        from claude_bundles.cdp_registry_store import load_active

        try:
            active = load_active()
        except Exception:  # noqa: BLE001 — document must not 500 on local I/O
            return registry_unavailable_document()
        return build_registry_document(active)

    @app.get("/v1/project-ask/active-work")
    async def active_work() -> dict[str, object]:
        """Return recorded executions, stream-admission capacity, and listable seats.

        ``busy`` describes pending/running satellite executions only. Lane
        ``soft_limit`` / ``hard_limit`` (``LANE_SOFT_LIMIT`` / ``LANE_HARD_LIMIT``)
        and ``free_slots`` / ``at_hard_limit`` are **advisory** stream-admission
        metrics — they do not refuse submits. Cowork itself is not capped at
        those integers.
        ``x_exhausted`` on the same snapshot are the display-capacity axis. ``rows`` lists
        per-flight ``registration_id`` / ``holder`` / ``purpose``. ``seated_rows``
        is always a list (including ``[]``) from this host's registry
        ``load_active()`` so MCP attach consumes Jupiter seats, not a hub file.
        ``seat_rows`` is always a list (including ``[]``) from the same registry
        read, projecting seat-open rows without ``port`` or ``cdp_url``.
        """
        return await execution_store.active_work_snapshot()

    @app.get("/v1/project-ask/operator-seat/{parent_thread}")
    async def operator_seat(parent_thread: str) -> dict[str, object]:
        """Return the authority seat projection for one lane (source + observed_at)."""
        from cdp_ask.operator_seat_resolve import resolve_operator_seat

        lane = str(parent_thread or "").strip()
        if not lane:
            raise HTTPException(status_code=400, detail="parent_thread required")
        snap = await execution_store.active_work_snapshot()
        return resolve_operator_seat(lane, get_lane_snapshot=lambda: snap)

    @app.get("/v1/project-ask/drain-state")
    async def drain_state() -> dict[str, object]:
        """Return fail-closed restart-drain state from the cached occupancy projection."""
        return await execution_store.drain_state_snapshot()

    @app.get("/v1/project-ask/attended-operator")
    async def attended_operator(parent_thread: str | None = None) -> JSONResponse:
        """Resolve the attended mission-operator CSE — live or dormant (read-only).

        ``parent_thread`` switches to the live lane-current probe. Absent or
        blank keeps the attended-operator triple.
        """
        lane = (parent_thread or "").strip()
        if lane:
            from cdp_ask.lane_current_cse import resolve_lane_current_cse

            snap = await execution_store.active_work_snapshot()
            body = await asyncio.to_thread(resolve_lane_current_cse, lane, snap=snap)
            current = (
                body.get("current") if isinstance(body.get("current"), dict) else None
            )
            emit_followup_event(
                cdp_ask_lane_current_resolve(
                    parent_thread=lane,
                    state=str(body.get("state") or ""),
                    basis=body.get("basis"),
                    chat_url=(current or {}).get("chat_url"),
                    applied=False,
                    reason=body.get("reason"),
                )
            )
            payload = dict(body)
            state = payload.get("state")
            if state == "current":
                return JSONResponse(status_code=200, content=payload)
            if state == "ambiguous":
                payload["code"] = "lane_cse_ambiguous"
                return JSONResponse(status_code=409, content=payload)
            if state == "stored" or payload.get("basis") == "stored_seat_holder":
                payload["code"] = "lane_cse_stored_holder"
                return JSONResponse(status_code=409, content=payload)
            if payload.get("reason") == "probe_error":
                payload["code"] = "lane_cse_probe_error"
                return JSONResponse(status_code=503, content=payload)
            payload["code"] = "lane_cse_none"
            return JSONResponse(status_code=404, content=payload)
        outcome = resolve_attended_operator()
        if isinstance(outcome, AttendedResolveSuccess):
            emit_followup_event(
                cdp_ask_attended_resolve(
                    registration_id=outcome.registration_id,
                    cdp_url=outcome.cdp_url,
                    chat_url=outcome.chat_url,
                    purpose=outcome.purpose,
                    source=outcome.source,
                )
            )
            return JSONResponse(status_code=200, content=success_to_http_body(outcome))
        if isinstance(outcome, AttendedResolveDormant):
            emit_followup_event(
                cdp_ask_attended_resolve(
                    registration_id=outcome.registration_id,
                    cdp_url=None,
                    chat_url=outcome.chat_url,
                    purpose=outcome.purpose,
                    source=outcome.source,
                )
            )
            return JSONResponse(status_code=200, content=dormant_to_http_body(outcome))
        emit_followup_event(
            cdp_ask_attended_refused(
                code=outcome.code,
                candidates_considered=outcome.candidates_considered or None,
                candidate_count=len(outcome.candidates) if outcome.candidates else None,
            )
        )
        return JSONResponse(
            status_code=refused_http_status(outcome.code),
            content=refused_to_http_body(outcome),
        )

    @app.post(
        "/v1/project-ask/followups",
        response_model=FollowupProjectAskResponse,
    )
    async def followup(req: FollowupProjectAskRequest) -> FollowupProjectAskResponse:
        """Warm paste into a live retained Cowork CSE (attached lane only).

        Synchronous paste-proof — no ``execution_store.create``, no reply harvest.
        """
        await asyncio.to_thread(verify_harvest_root)
        return await execute_followup(req, execution_store)

    @app.get("/v1/cse-session/provenance")
    async def cse_session_provenance(
        chat_url: str | None = None,
        registration_id: str | None = None,
        execution_id: str | None = None,
        predecessor_registration_id: str | None = None,
        successor_registration_id: str | None = None,
    ) -> dict[str, object]:
        """Public provenance read — claim vs proven without collapsing registry parent."""
        await asyncio.to_thread(verify_harvest_root)
        query = ProvenanceQuery(
            chat_url=chat_url,
            registration_id=registration_id,
            execution_id=execution_id,
            predecessor_registration_id=predecessor_registration_id,
            successor_registration_id=successor_registration_id,
        )
        result = await resolve_public_provenance(query, store=execution_store)
        if isinstance(result, dict) and "candidates" in result:
            return result
        return result.model_dump(exclude_none=True)

    @app.post("/v1/cse-session/harvest")
    async def cse_session_harvest(req: HarvestRequest) -> dict[str, object]:
        """Bounded read-only harvest — no submit or followup.

        The Cowork session is the URL. Harvest opens that URL in a borrowed tab
        when no live tab is attached; it binds no row and wakes no dormant seat,
        and a host minted for the read is released after it.
        """
        await asyncio.to_thread(verify_harvest_root)
        result = await execute_harvest(req, execution_store)
        return result.model_dump(exclude_none=True)

    @app.post("/v1/cse-session/retire-binding")
    async def cse_session_retire_binding(req: RetireBindingRequest) -> JSONResponse:
        """Sanctioned dormant CSE URL binding retire — journal close, no Cowork open."""
        from claude_bundles import cdp_registry

        await asyncio.to_thread(verify_harvest_root)
        try:
            body = await asyncio.to_thread(
                cdp_registry.retire_dormant_binding,
                registration_id=req.registration_id,
                chat_url=req.chat_url,
                reason=req.reason,
                dry_run=req.dry_run,
                caller_agent=req.caller_agent,
            )
        except ProtocolError as exc:
            return JSONResponse(status_code=422, content=exc.to_dict())
        return JSONResponse(status_code=200, content=body)

    @app.post("/v1/cse-session/bind-address")
    async def cse_session_bind_address(req: BindAddressRequest) -> JSONResponse:
        """Repair bind: attach archived unified or Cowork URL to a registration row."""
        await asyncio.to_thread(verify_harvest_root)
        try:
            body = await asyncio.to_thread(execute_bind_address, req)
        except ProtocolError as exc:
            status = 409 if exc.code in {"already_bound", "in_flight"} else 422
            return JSONResponse(status_code=status, content=exc.to_dict())
        return JSONResponse(status_code=200, content=body)

    @app.post("/v1/cse-session/detach")
    async def cse_session_detach(req: DetachRequest) -> JSONResponse:
        """Authority-side detach relay — seal the predecessor tape, then pop the row."""
        from typing import Any

        from claude_bundles import cdp_registry

        from cdp_ask.cse_session_harvest import seal_predecessor_cse_to_tape

        def _tape_seal_fields(
            seal_result: dict[str, Any] | None,
            seal_error: ProtocolError | None,
        ) -> dict[str, str]:
            if seal_error is not None:
                return {
                    "tape_seal": "failed",
                    "tape_seal_detail": seal_error.message,
                }
            if isinstance(seal_result, dict) and seal_result.get("degraded"):
                reason = seal_result.get("reason")
                if reason == "listener_down":
                    return {"tape_seal": "skipped_listener_down"}
                if reason == "tab_absent":
                    return {"tape_seal": "skipped_tab_absent"}
                return {"tape_seal": "degraded"}
            if isinstance(seal_result, dict) and seal_result.get("transcript_path"):
                return {"tape_seal": "ok"}
            return {"tape_seal": "degraded"}

        seal_result: dict[str, Any] | None = None
        seal_error: ProtocolError | None = None
        try:
            seal_result = await seal_predecessor_cse_to_tape(
                req.registration_id, store=execution_store
            )
        except ProtocolError as exc:
            if exc.code != "standdown.tape_seal_failed":
                body = {
                    **exc.to_dict(),
                    **_tape_seal_fields(None, exc),
                }
                return JSONResponse(status_code=409, content=body)
            seal_error = exc
        try:
            result = cdp_registry.detach(req.registration_id, reason=req.reason)
        except ProtocolError as exc:
            body = {
                **exc.to_dict(),
                **_tape_seal_fields(seal_result, seal_error),
            }
            return JSONResponse(status_code=409, content=body)
        result = {**result, **_tape_seal_fields(seal_result, seal_error)}
        return JSONResponse(status_code=200, content=result)

    @app.post("/v1/cse-session/paste")
    async def cse_session_paste(req: PasteRequest) -> JSONResponse:
        """Authorized paste with idempotent replay — receipt never implies ACK."""
        await asyncio.to_thread(verify_harvest_root)
        result = await execute_paste(req, execution_store)
        if isinstance(result, dict):
            return JSONResponse(status_code=200, content=result)
        if not result.ok and result.code == "paste_unauthorized":
            return JSONResponse(
                status_code=403,
                content={
                    "code": result.code,
                    "message": result.detail or result.code,
                    "source": "gateway",
                    "retryable": False,
                    "data": {},
                },
            )
        return JSONResponse(
            status_code=200, content=result.model_dump(exclude_none=True)
        )

    @app.post("/v1/chat-session/harvest")
    async def chat_session_harvest(req: ChatHarvestRequest) -> JSONResponse:
        """Product-chat harvest — pointer-first sidecar, no CSE lane identity."""
        await asyncio.to_thread(verify_harvest_root)
        result = await execute_chat_session_harvest(req)
        if result.code in _CHAT_SESSION_REFUSE_409:
            return JSONResponse(
                status_code=409,
                content=_chat_session_refuse_body(
                    result.code,
                    result.reason or result.code,
                ),
            )
        return JSONResponse(
            status_code=200, content=result.model_dump(exclude_none=True)
        )

    @app.post("/v1/chat-session/probe")
    async def chat_session_probe(req: ChatHarvestRequest) -> JSONResponse:
        """Metadata-only probe — no sidecar write and no Event Service emit."""
        await asyncio.to_thread(verify_harvest_root)
        result = await execute_chat_session_probe(req)
        if result.code in _CHAT_SESSION_REFUSE_409:
            return JSONResponse(
                status_code=409,
                content=_chat_session_refuse_body(
                    result.code,
                    result.reason or result.code,
                ),
            )
        return JSONResponse(
            status_code=200, content=result.model_dump(exclude_none=True)
        )

    @app.post("/v1/chat-session/observe")
    async def chat_session_observe(req: ChatObserveRequest) -> JSONResponse:
        """Read-only DOM observation outside message nodes."""
        await asyncio.to_thread(verify_harvest_root)
        result, refuse = await execute_observe(req)
        if refuse is not None:
            return JSONResponse(status_code=409, content=refuse)
        assert result is not None
        return JSONResponse(
            status_code=200,
            content={k: v for k, v in result.items() if v is not None},
        )

    @app.post("/v1/chat-session/paste")
    async def chat_session_paste(request: Request) -> JSONResponse:
        """Grant-gated product-chat paste — live URL + harvest pointer on success."""
        await asyncio.to_thread(verify_harvest_root)
        body = await request.json()
        grant = body.get("grant")
        if grant not in ("explicit", "operator"):
            return JSONResponse(
                status_code=409,
                content=_chat_session_refuse_body(
                    "grant_required",
                    "grant must be explicit or operator",
                ),
            )
        req = ChatPasteRequest.model_validate(body)
        result = await execute_chat_session_paste(req)
        if result.code in _CHAT_SESSION_REFUSE_409:
            return JSONResponse(
                status_code=409,
                content=_chat_session_refuse_body(
                    result.code,
                    result.reason or result.code,
                ),
            )
        return JSONResponse(
            status_code=200, content=result.model_dump(exclude_none=True)
        )

    @app.post("/v1/chat-session/code-project/preflight")
    async def chat_session_code_project_preflight(request: Request) -> JSONResponse:
        await asyncio.to_thread(verify_harvest_root)
        body = await request.json()
        grant = body.get("grant")
        if grant not in ("explicit", "operator"):
            return JSONResponse(
                status_code=409,
                content=_chat_session_refuse_body(
                    "grant_required",
                    "grant must be explicit or operator",
                ),
            )
        req = CodeProjectPreflightRequest.model_validate(body)
        result = await execute_code_project_preflight(req)
        if result.get("code") == "grant_required":
            return JSONResponse(
                status_code=409,
                content=_chat_session_refuse_body(
                    "grant_required",
                    str(result.get("reason") or "grant_required"),
                ),
            )
        return JSONResponse(status_code=200, content=result)

    @app.post("/v1/chat-session/code-project/submit")
    async def chat_session_code_project_submit(request: Request) -> JSONResponse:
        await asyncio.to_thread(verify_harvest_root)
        body = await request.json()
        grant = body.get("grant")
        if grant not in ("explicit", "operator"):
            return JSONResponse(
                status_code=409,
                content=_chat_session_refuse_body(
                    "grant_required",
                    "grant must be explicit or operator",
                ),
            )
        req = CodeProjectSubmitRequest.model_validate(body)
        result = await execute_code_project_submit(req)
        if result.get("code") == "grant_required":
            return JSONResponse(
                status_code=409,
                content=_chat_session_refuse_body(
                    "grant_required",
                    str(result.get("reason") or "grant_required"),
                ),
            )
        return JSONResponse(status_code=200, content=result)

    @app.post("/v1/chat-session/code-project/record")
    async def chat_session_code_project_record(
        req: CodeProjectRecordRequest,
    ) -> JSONResponse:
        await asyncio.to_thread(verify_harvest_root)
        return JSONResponse(status_code=200, content=execute_code_project_record(req))

    @app.post("/v1/display-chat/paste")
    async def display_chat_paste(request: Request) -> JSONResponse:
        """Grant-gated operator relay into a Grok Bot sidebar agent."""
        await asyncio.to_thread(verify_harvest_root)
        body = await request.json()
        grant = body.get("grant")
        auth_src = str(body.get("authorization_source") or "").strip()
        if grant not in ("explicit", "operator") or not auth_src:
            return JSONResponse(
                status_code=409,
                content=_chat_session_refuse_body(
                    "grant_or_source_required",
                    "grant (operator|explicit) and authorization_source are required",
                ),
            )
        app_name = str(body.get("app") or "").strip().lower().replace("_", "-")
        if app_name in {"cursor", "cursor-ide", "cursor-agents"}:
            from cdp_ask.display_chat_paste import execute_cursor_glass_paste

            glass = await execute_cursor_glass_paste(
                display=str(body.get("display") or "").strip().lstrip(":"),
                agent_id=str(body.get("agent_id") or "").strip(),
                text=str(body.get("text") or ""),
            )
            return JSONResponse(
                status_code=200 if glass.get("ok") else 409,
                content=glass,
            )
        try:
            req = DisplayChatPasteRequest.model_validate(body)
        except ValidationError:
            return JSONResponse(
                status_code=409,
                content=_chat_session_refuse_body(
                    "invalid_paste_request",
                    "display-chat paste request was rejected",
                ),
            )
        result = await execute_display_chat_paste(req)
        if not result.ok:
            if result.status == "operator_busy":
                return JSONResponse(
                    status_code=409,
                    content=result.model_dump(exclude_none=True),
                )
            return JSONResponse(
                status_code=409,
                content=_chat_session_refuse_body(
                    str(result.code or result.reason or "refused"),
                    str(result.reason or result.code or "refused"),
                ),
            )
        return JSONResponse(
            status_code=200, content=result.model_dump(exclude_none=True)
        )

    @app.get("/v1/grok/window-routing")
    async def grok_window_routing() -> JSONResponse:
        """Read-only grok window routing snapshot (one ``load_routing()`` epoch)."""
        status_code, payload = await asyncio.to_thread(
            grok_window_routing_http_response
        )
        return JSONResponse(status_code=status_code, content=payload)

    @app.get("/v1/cse-session/custody", response_model=CustodyListResponse)
    def cse_session_custody_list() -> CustodyListResponse:
        """List every registry row with its custody decision (read-only)."""
        return custody_list()

    @app.get(
        "/v1/cse-session/custody/{registration_id}",
        response_model=CustodyRow,
        responses={404: {"model": CustodyNotFound}},
    )
    def cse_session_custody_get(registration_id: str) -> CustodyRow | JSONResponse:
        """Show one registry row with its custody decision (read-only)."""
        row = custody_row(registration_id)
        if row is None:
            return JSONResponse(
                status_code=404, content=custody_not_found(registration_id)
            )
        return row

    @app.post("/v1/project-ask/reattach-house")
    async def reattach_house(req: ReattachHouseRequest) -> JSONResponse:
        """Recover the named seat, or wake or mint one, before a pre-paste retry."""
        try:
            body = await asyncio.to_thread(resolve_reattach_house, req)
            return JSONResponse(status_code=200, content=body)
        except RegistrationPaused:
            # Rendered by the app's handler as the top-level 409 pause body.
            raise
        except Exception as exc:
            from claude_bundles.cdp_registry.models import RegistryError

            if not isinstance(exc, RegistryError):
                return JSONResponse(
                    status_code=503,
                    content=_chat_session_refuse_body(
                        "reattach_failed",
                        str(exc)[:400],
                    ),
                )
            return JSONResponse(
                status_code=409,
                content=_chat_session_refuse_body("reattach_refused", str(exc)[:400]),
            )

    @app.get("/health", response_model=HealthResponse)
    async def health() -> HealthResponse:
        harvest = peek_harvest_root_health()
        hygiene_status = "running" if registry_hygiene.running else "stopped"
        displays, standing_pins = peek_health_projections()
        browser_cdp_url, browser_cdp_via = resolve_cdp_ask_browser_cdp_url()
        status = "ok"
        return HealthResponse(
            status=status,
            harvest_root=harvest.harvest_root,
            harvest_root_ok=harvest.harvest_root_ok,
            registry_hygiene=hygiene_status,
            code_version=_health_code_version,
            pid=os.getpid(),
            tree_state=peek_tree_state(),
            browser_cdp_url=browser_cdp_url,
            browser_cdp_via=browser_cdp_via,
            displays=displays,
            standing_pins={
                name: StandingPinHealthModel(
                    state=h.state,
                    source=h.source,
                    observed_at=h.observed_at,
                )
                for name, h in standing_pins.items()
            },
        )

    @app.post(
        "/v1/project-ask/executions",
        response_model=SubmitProjectAskResponse,
        status_code=202,
    )
    async def submit_execution(
        req: SubmitProjectAskRequest,
    ) -> SubmitProjectAskResponse:
        await asyncio.to_thread(verify_harvest_root)
        snap = await execution_store.active_work_snapshot()
        from cdp_ask.lane_admission import purpose_lane_refusal

        refuse, label, envelope = purpose_lane_refusal(
            snap,
            purpose=req.purpose,
            unattended=True,
            hop_succession=(str(req.mission_kind or "").strip().lower() == "hop"),
            parent_thread=req.parent_thread,
            mission_kind=req.mission_kind,
        )
        if refuse:
            if envelope and label in {
                "operator_seat_held",
                "seat_holder_mismatch",
                "seat_unavailable",
            }:
                from cdp_ask import followup_events as _fe

                with contextlib.suppress(Exception):
                    _fe.emit(
                        _fe.cdp_ask_admission_refused_seat_held(
                            lane=str(req.parent_thread or ""),
                            holder_registration_id=str(
                                (envelope.get("data") or {}).get(
                                    "holder_registration_id"
                                )
                                or ""
                            ),
                            purpose=req.purpose,
                            mission_kind=req.mission_kind,
                            execution_id=None,
                        )
                    )
                status = 503 if label == "seat_unavailable" else 409
                return JSONResponse(status_code=status, content=envelope)
            detail = f"cdp lane admission refused ({label or 'hard'})"
            raise HTTPException(status_code=429, detail=detail)
        record = await execution_store.create(
            holder=req.holder,
            purpose=req.purpose,
            parent_thread=req.parent_thread,
            mission_kind=req.mission_kind,
            stargate_execution_id=req.stargate_execution_id,
        )

        async def _abort_check() -> bool:
            current = await execution_store.get(record.execution_id)
            return bool(current and current.abort_requested)

        async def _on_registered(registration_id: str) -> None:
            await execution_store.set_registration_id(
                record.execution_id, registration_id
            )

        def _sync_registered(registration_id: str) -> None:
            asyncio.create_task(_on_registered(registration_id))

        async def _on_turn_idle() -> None:
            # Liveness is deliberately retained past turn_idle: it is the only
            # per-sample progress signal a poller can use to tell post-idle
            # harvest work apart from a hang (friction a:26175).
            await execution_store.update_ladder(
                record.execution_id,
                completion_phase="turn_idle",
                turn_idle_at=time.time(),
            )

        async def _on_content_proof(uri: str, sha: str) -> None:
            await execution_store.update_ladder(
                record.execution_id,
                completion_phase="content_proof",
                content_proof_uri=uri,
                content_proof_sha256=sha,
            )

        async def _on_archiving() -> None:
            await execution_store.update_ladder(
                record.execution_id,
                completion_phase="archiving",
            )

        async def _on_liveness(
            streaming: bool,
            stop: bool,
            tool_pause: bool,
            observed_at: float,
        ) -> None:
            await execution_store.update_liveness(
                record.execution_id,
                streaming=streaming,
                stop=stop,
                tool_pause=tool_pause,
                liveness_observed_at=observed_at,
            )

        ladder = LadderCallbacks(
            on_turn_idle=_on_turn_idle,
            on_content_proof=_on_content_proof,
            on_archiving=_on_archiving,
            on_liveness=_on_liveness,
            abort_check=_abort_check,
        )

        async def _on_poll_harvest(state: dict[str, object]) -> None:
            fields = poll_banner_fields_from_harvest(state)  # type: ignore[arg-type]
            if not fields:
                return
            await execution_store.merge_poll_result_fields(
                record.execution_id,
                error_banner_match=fields.get("error_banner_match"),
                error_banner_text=fields.get("error_banner_text"),
            )

        async def _run() -> None:
            payload = await run_execution(
                req,
                execution_id=record.execution_id,
                abort_check=_abort_check,
                on_registered=_sync_registered,
                ladder=ladder,
                teardown_check=lambda: execution_store.shutting_down,
                on_poll_harvest=_on_poll_harvest,
            )
            await finish_execution(execution_store, record.execution_id, payload)

        task = asyncio.create_task(
            guard_execution(execution_store, record.execution_id, _run)
        )
        await execution_store.attach_task(record.execution_id, task)

        return SubmitProjectAskResponse(
            execution_id=record.execution_id,
            status="running",
            registration_id=None,
            terminal=False,
            phase="admitted",
            handoff_status="awaiting_first_reply",
        )

    @app.get("/v1/project-ask/executions/{execution_id}/state")
    async def execution_state(
        execution_id: str,
        satellite_execution_id: str | None = None,
    ) -> dict[str, object]:
        from cdp_ask.execution_authority import read_execution_authority

        return await read_execution_authority(
            execution_id=execution_id,
            satellite_execution_id=satellite_execution_id,
            execution_store=execution_store,
        )

    @app.get(
        "/v1/project-ask/executions/{execution_id}",
        response_model=ExecutionPollResponse,
    )
    async def poll_execution(
        execution_id: str, chat_url: str | None = None
    ) -> ExecutionPollResponse:
        record = await execution_store.get(execution_id)
        if record is None:
            from cdp_ask.poll_recovery import recover_poll_snapshot

            recovered = await recover_poll_snapshot(
                execution_id, execution_store, chat_url_hint=chat_url
            )
            if recovered is not None:
                return ExecutionPollResponse(**recovered)
            raise HTTPException(404, f"unknown execution_id: {execution_id}")
        payload = record.result or {}
        live = record.status == "running"
        from claude_bundles import cdp_registry

        url = payload.get("url") or cdp_registry.chat_url_for_registration(
            record.registration_id
        )
        return ExecutionPollResponse(
            execution_id=record.execution_id,
            status=record.status,
            registration_id=record.registration_id,
            ok=payload.get("ok"),
            archive_uri=payload.get("archive_uri"),
            body=payload.get("body"),
            body_len=payload.get("body_len"),
            url=url,
            project_uuid=payload.get("project_uuid"),
            project_url=payload.get("project_url"),
            model=payload.get("model"),
            attested_model=payload.get("attested_model"),
            error=record.error or payload.get("error"),
            delete_after=payload.get("delete_after"),
            results=payload.get("results"),
            harvest_provenance=payload.get("harvest_provenance"),
            completion_phase=record.completion_phase,
            content_proof_uri=record.content_proof_uri,
            content_proof_sha256=record.content_proof_sha256,
            turn_idle_at=record.turn_idle_at,
            stall_stage=record.stall_stage,
            streaming=record.streaming if live else None,
            stop=record.stop if live else None,
            tool_pause=record.tool_pause if live else None,
            liveness_observed_at=record.liveness_observed_at if live else None,
            artifact_cards=payload.get("artifact_cards"),
            artifact_cards_unresolved=payload.get("artifact_cards_unresolved"),
            error_banner_match=payload.get("error_banner_match"),
            error_banner_text=payload.get("error_banner_text"),
            project_uuid_ignored_for_code_surface=payload.get(
                "project_uuid_ignored_for_code_surface"
            ),
            archive_verdict=payload.get("archive_verdict"),
            verdict_source=payload.get("verdict_source"),
            skill_receipt_warning=payload.get("skill_receipt_warning"),
            warnings=payload.get("warnings"),
        )

    @app.post(
        "/v1/project-ask/executions/{execution_id}/abort",
        response_model=AbortExecutionResponse,
    )
    async def abort_execution(execution_id: str) -> AbortExecutionResponse:
        from claude_bundles.project_ask_abort import (
            AbortCleanupOutcome,
            abort_cleanup,
            lookup_active_registration,
        )

        record = await execution_store.request_abort(execution_id)
        if record is None:
            raise HTTPException(404, f"unknown execution_id: {execution_id}")

        outcome: AbortCleanupOutcome
        retain_idle = not bool(record.streaming) and not bool(record.tool_pause)
        if record.registration_id:
            reg = lookup_active_registration(record.registration_id)
            if reg is not None:
                outcome = abort_cleanup(
                    reg,
                    purpose=record.purpose,
                    retain_idle=retain_idle,
                )
            else:
                outcome = "no_registration"
        else:
            outcome = "no_registration"

        terminal = outcome == "attested_stopped_and_deregistered"
        attested = outcome in {
            "attested_stopped_and_deregistered",
            "stopped_deregister_failed",
        }
        still_attached: bool | None
        if outcome == "still_attached":
            still_attached = True
        elif attested:
            still_attached = False
        else:
            still_attached = None

        # M3: cleanup before task.cancel so still_attached keeps a live driver for
        # retry; non-terminal failed-attest rows stay running + abort_requested until
        # the caller retries abort or execution_store TTL reaper marks them failed.
        if terminal and record.task and not record.task.done():
            record.task.cancel()
        if terminal:
            await execution_store.mark_terminal(
                execution_id,
                status="aborted",
                error="aborted",
            )
            return AbortExecutionResponse(
                execution_id=execution_id,
                status="aborted",
                aborted=True,
                attested=True,
                still_attached=False,
                abort_outcome=outcome,
            )

        refreshed = await execution_store.get(execution_id)
        status = refreshed.status if refreshed else record.status
        return AbortExecutionResponse(
            execution_id=execution_id,
            status=status,
            aborted=False,
            attested=attested,
            still_attached=still_attached,
            abort_outcome=outcome,
        )

    app.state.execution_store = execution_store
    app.state.occupancy = occupancy
    app.state.registry_hygiene = registry_hygiene
    return app
