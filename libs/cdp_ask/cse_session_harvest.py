"""Bounded CSE harvest — no paste or submit. Opens chat_url when no lane is live."""

from __future__ import annotations

from typing import Any

from chat_harvest.cse_persist import resolve_cse_harvest_limit
from chat_harvest.models import ClassifyRefuse, classify_chat_url
from claude_bundles import cdp_registry
from claude_bundles.cse_identity_drift import evaluate_harvest_identity
from claude_bundles.cse_provenance import resolve as resolve_provenance
from claude_bundles.cse_provenance_resolve import is_row_present
from claude_bundles.skills_ui_panel import connect_cdp

from cdp_ask.cse_session_events import (
    emit,
    mcp_cse_session_acknowledged,
    mcp_cse_session_harvested,
)
from cdp_ask.cse_session_harvest_identity import (
    resolve_execution_provenance,
    resolve_harvest_chat_url,
)
from cdp_ask.cse_session_harvest_open import _LaneHold, harvest_by_opening_url
from cdp_ask.cse_session_harvest_scrape import (
    harvest_with_loading_wait,
    pick_page_for_chat_url,
)
from cdp_ask.cse_session_models import (
    HarvestIdentity,
    HarvestRequest,
    HarvestResponse,
)
from cdp_ask.cse_session_tape_seal import seal_predecessor_cse_to_tape
from cdp_ask.execution_store import ExecutionStore
from cdp_ask.followup_resolve import discover_candidates

_DETACH_SWALLOW = frozenset(
    {
        "attachment.not_attached",
        "seat.open_on_detach",
        "standdown.missing",
        # A custody row whose exit is not verified stays attached and tracked.
        "registration_paused",
    }
)


async def _retire_closed_seat_after_typed_ack(
    registration_id: str | None,
    response: HarvestResponse,
) -> None:
    """Stamp, seal, then detach a closed seat after a typed stand-down ACK."""
    if response.outcome != "harvested" or response.ack_class != "typed_ack":
        return
    rid = (registration_id or "").strip()
    if not rid:
        return
    from claude_bundles import cdp_registry_store as registry_store
    from claude_bundles.cdp_registry.models import seat_open
    from universal_protocol.errors import ProtocolError

    from cdp_ask.cse_session_paste import _append_standdown_token

    row = registry_store.load_active().get(rid)
    if not isinstance(row, dict) or seat_open(row):
        return
    _append_standdown_token(
        registration_id=rid,
        chat_url=str(row.get("chat_url") or response.chat_url or ""),
        envelope="stand_down",
        pasted=True,
        receipt={"ack_class": "typed_ack"},
        error=None,
        detail=None,
    )
    try:
        await seal_predecessor_cse_to_tape(rid)
    except ProtocolError as exc:
        if exc.code != "standdown.tape_seal_failed":
            raise
    try:
        cdp_registry.detach(rid, reason="standdown_ack_harvested")
    except ProtocolError as exc:
        if exc.code in _DETACH_SWALLOW:
            return
        raise


async def _resolve_target(
    req: HarvestRequest,
    store: ExecutionStore,
) -> tuple[str | None, str | None, dict[str, Any] | None, HarvestResponse | None]:
    from cdp_ask.models import FollowupProjectAskRequest

    followup_req = FollowupProjectAskRequest(
        chat_url=req.chat_url,
        registration_id=req.registration_id,
        execution_id=req.execution_id,
    )
    candidates, _path, _exec = await discover_candidates(followup_req, store)
    if len(candidates) > 1:
        return (
            None,
            None,
            None,
            HarvestResponse(
                outcome="conflict",
                reason="ambiguous_identity",
                provenance={
                    "candidates": [c.as_info().model_dump() for c in candidates]
                },
            ),
        )
    if not candidates:
        chat = (req.chat_url or "").strip()
        if chat:
            dormant = cdp_registry.dormant_for_chat_url(chat)
            if dormant is not None:
                prov = resolve_provenance(
                    chat_url=dormant.chat_url,
                    registration_id=dormant.registration_id,
                    host_listable=is_row_present,
                )
                return dormant.registration_id, dormant.chat_url, prov, None
        return (
            None,
            None,
            None,
            HarvestResponse(outcome="not_attached", reason="no_target"),
        )
    chosen = candidates[0]
    return chosen.registration_id, chosen.chat_url, chosen.provenance, None


def _bind_chat_url(response: HarvestResponse, chat_url: str) -> HarvestResponse:
    """Copy the resolved Cowork URL onto the payload so recycle harvests stay quotable."""
    token = (chat_url or "").strip()
    if token and not response.chat_url:
        response.chat_url = token
    return response


def _registration_id_from_provenance(
    provenance: dict[str, Any] | None,
    fallback: str | None,
) -> str | None:
    prov = provenance if isinstance(provenance, dict) else {}
    current = str(prov.get("registration_id") or fallback or "").strip()
    return current or None


def _apply_harvest_identity(
    response: HarvestResponse,
    *,
    requested_registration_id: str | None,
    requested_chat_url: str | None,
    observed_chat_url: str | None,
    current_registration_id: str | None,
) -> HarvestResponse:
    identity_data = evaluate_harvest_identity(
        requested_chat_url=requested_chat_url,
        requested_registration_id=requested_registration_id,
        observed_chat_url=observed_chat_url,
        current_registration_id=current_registration_id,
    )
    response.identity = HarvestIdentity.model_validate(identity_data)
    if response.identity.identity_check == "foreign_transcript":
        return HarvestResponse(
            outcome="conflict",
            reason="foreign_transcript",
            turns=[],
            provenance=response.provenance,
            chat_url=response.chat_url,
            identity=response.identity,
        )
    return response


def _emit(registration_id: str | None, response: HarvestResponse) -> HarvestResponse:
    if response.ack_class == "typed_ack":
        emit(
            mcp_cse_session_acknowledged(
                registration_id=registration_id,
                ack_class=response.ack_class,
            )
        )
    identity_check = (
        response.identity.identity_check if response.identity is not None else None
    )
    emit(
        mcp_cse_session_harvested(
            registration_id=registration_id,
            outcome=response.outcome,
            ack_class=response.ack_class,
            turn_count=response.turn_count or len(response.turns),
            reason=response.reason,
            waited_ms=response.waited_ms,
            identity_check=identity_check,
            archive_uri=response.archive_uri,
            archive_sha256=response.archive_sha256,
            alignment=response.alignment,
            message_count=response.message_count,
        )
    )
    return response


async def harvest_page(
    page: Any,
    req: HarvestRequest,
    provenance: dict[str, Any] | None,
    *,
    requested_registration_id: str | None = None,
    requested_chat_url: str | None = None,
) -> HarvestResponse:
    """Scrape an already-open CSE page (attached lane or just-opened URL)."""
    current_reg = _registration_id_from_provenance(
        provenance, requested_registration_id
    )
    if req.metadata_only and req.source != "output-file":
        response = HarvestResponse(
            outcome="harvested",
            provenance=provenance,
            content_provenance="metadata_only",
        )
        return _apply_harvest_identity(
            response,
            requested_registration_id=requested_registration_id,
            requested_chat_url=requested_chat_url,
            observed_chat_url=None,
            current_registration_id=current_reg,
        )
    limit = resolve_cse_harvest_limit(req.limit)
    page_url = str(getattr(page, "url", None) or "").strip() or None
    response = await harvest_with_loading_wait(
        page,
        req,
        provenance,
        limit=limit,
        chat_url=requested_chat_url,
        page_url=page_url,
    )
    return _apply_harvest_identity(
        response,
        requested_registration_id=requested_registration_id,
        requested_chat_url=requested_chat_url,
        observed_chat_url=page_url,
        current_registration_id=_registration_id_from_provenance(
            response.provenance,
            current_reg,
        ),
    )


async def _open_detached(
    chat_url: str,
    req: HarvestRequest,
    provenance: dict[str, Any] | None,
    registration_id: str | None,
    *,
    requested_registration_id: str | None = None,
    requested_chat_url: str | None = None,
) -> HarvestResponse:
    response = await harvest_by_opening_url(
        chat_url,
        req,
        provenance,
        harvest_page,
        requested_registration_id=requested_registration_id,
        requested_chat_url=requested_chat_url or chat_url,
    )
    return _emit(registration_id, response)


def _refuse_product_chat_url(chat_url: str) -> HarvestResponse | None:
    classified = classify_chat_url(chat_url)
    if isinstance(classified, ClassifyRefuse):
        return None
    token = (chat_url or "").strip()
    if not token or classified.site != "claude" or not classified.conversation_id:
        return None
    if "/chat/" not in token.lower():
        return None
    return HarvestResponse(
        outcome="refused",
        reason="product-chat URLs use chat_session",
        code="use_chat_session",
        chat_url=token,
    )


async def _refuse_unresolved_lineage(
    execution_id: str,
    store: ExecutionStore,
) -> HarvestResponse | None:
    """Refuse harvest when the requested execution's lineage cannot be proven."""
    provenance = await resolve_execution_provenance(execution_id, store)
    if provenance is None:
        return None
    if provenance.get("lineage_state") != "unresolved":
        return None
    return HarvestResponse(
        outcome="refused",
        reason="lineage_unresolved",
        provenance=provenance,
        chat_url=provenance.get("chat_url"),
    )


async def execute_harvest(
    req: HarvestRequest,
    store: ExecutionStore,
) -> HarvestResponse:
    """Harvest turns from a live lane, or open chat_url and scrape it."""
    requested_registration_id = (req.registration_id or "").strip() or None
    execution_id = (req.execution_id or "").strip() or None
    if execution_id:
        if refused := await _refuse_unresolved_lineage(execution_id, store):
            reg = str((refused.provenance or {}).get("registration_id") or "").strip()
            return _emit(reg or None, refused)
    if refused := _refuse_product_chat_url(req.chat_url or ""):
        return _emit(None, refused)
    registration_id, chat_url, provenance, early = await _resolve_target(req, store)
    if refused := _refuse_product_chat_url(chat_url or ""):
        return _emit(registration_id, refused)
    url = (
        (chat_url or req.chat_url or "").strip()
        or (await resolve_harvest_chat_url(req, store))
        or ""
    )
    requested_chat_url = url or None
    identity_kwargs = {
        "requested_registration_id": requested_registration_id,
        "requested_chat_url": requested_chat_url,
    }
    if early is not None:
        if url and early.outcome == "not_attached":
            return _bind_chat_url(
                await _open_detached(
                    url,
                    req,
                    early.provenance or provenance,
                    registration_id,
                    **identity_kwargs,
                ),
                url,
            )
        return _bind_chat_url(_emit(registration_id, early), url)

    lane = next(
        (
            row
            for row in cdp_registry.list_active()
            if row.registration_id == registration_id
        ),
        None,
    )
    if lane is None:
        if url:
            return _bind_chat_url(
                await _open_detached(
                    url,
                    req,
                    provenance,
                    registration_id,
                    **identity_kwargs,
                ),
                url,
            )
        return _bind_chat_url(
            _emit(
                registration_id,
                HarvestResponse(outcome="not_attached", reason="lane_not_attached"),
            ),
            url,
        )

    try:
        async with _LaneHold(registration_id):
            pw, _browser, ctx, page = await connect_cdp(lane.cdp_url)
            if url:
                page = await pick_page_for_chat_url(ctx, url, fallback=page)
            try:
                response = await harvest_page(
                    page,
                    req,
                    provenance,
                    **identity_kwargs,
                )
            finally:
                await pw.stop()
    except Exception as exc:
        return _bind_chat_url(
            HarvestResponse(outcome="unreachable", reason=str(exc)),
            url,
        )
    bound = _bind_chat_url(_emit(registration_id, response), url)
    await _retire_closed_seat_after_typed_ack(registration_id, bound)
    return bound
