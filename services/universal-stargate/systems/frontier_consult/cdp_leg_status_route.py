"""Read-only CDP in-flight leg status for bus-side producer witness."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter
from pydantic import BaseModel

from .cdp_generate_inflight_ledger import read_inflight_leg
from .skill_suggest_durable_state import query_event_service

cdp_leg_status_router = APIRouter(prefix="/api/v1/frontier", tags=["frontier-cdp-leg"])


class CdpLegStatusResponse(BaseModel):
    found: bool
    open: bool | None = None
    terminal: Literal["completed", "failed"] | None = None
    delivered: bool | None = None
    stall_stage: str | None = None
    error: str | None = None


def terminal_status_for_execution(
    execution_id: str,
) -> Literal["completed", "failed"] | None:
    """Map proof / stalled events to bus terminal_status (same evidence as finalize)."""
    for signal, status in (
        ("cdp.generate.proof", "completed"),
        ("cdp.generate.stalled", "failed"),
    ):
        result = query_event_service(
            "signal-events",
            {"signal": signal, "execution_id": execution_id, "limit": 5},
        )
        for row in result.get("rows") or []:
            if not isinstance(row, dict):
                continue
            payload = row.get("payload")
            if isinstance(payload, str):
                continue
            if (
                isinstance(payload, dict)
                and payload.get("execution_id") == execution_id
            ) or row.get("execution_id") == execution_id:
                return status  # type: ignore[return-value]
    return None


def delivery_failed_detail_for_execution(
    execution_id: str,
) -> tuple[str | None, str | None]:
    """``stall_stage`` and ``error`` from ``cdp.generate.delivery_failed``."""
    result = query_event_service(
        "signal-events",
        {
            "signal": "cdp.generate.delivery_failed",
            "execution_id": execution_id,
            "limit": 5,
        },
    )
    for row in result.get("rows") or []:
        if not isinstance(row, dict):
            continue
        payload = row.get("payload")
        if isinstance(payload, str) or not isinstance(payload, dict):
            continue
        if (
            payload.get("execution_id") != execution_id
            and row.get("execution_id") != execution_id
        ):
            continue
        stall = payload.get("stall_stage")
        err = payload.get("error") or payload.get("detail_preview")
        return (
            str(stall) if stall is not None else None,
            str(err) if err is not None else None,
        )
    return None, None


def stalled_detail_for_execution(
    execution_id: str,
) -> tuple[str | None, str | None]:
    """``stall_stage`` and ``error`` from the latest ``cdp.generate.stalled`` row."""
    result = query_event_service(
        "signal-events",
        {"signal": "cdp.generate.stalled", "execution_id": execution_id, "limit": 5},
    )
    for row in result.get("rows") or []:
        if not isinstance(row, dict):
            continue
        payload = row.get("payload")
        if isinstance(payload, str):
            continue
        if not isinstance(payload, dict):
            continue
        if (
            payload.get("execution_id") != execution_id
            and row.get("execution_id") != execution_id
        ):
            continue
        stall = payload.get("stall_stage")
        err = payload.get("error")
        return (
            str(stall) if stall is not None else None,
            str(err) if err is not None else None,
        )
    return None, None


def build_leg_status_payload(execution_id: str) -> dict[str, Any]:
    """Pure leg read + event lookup for GET handler and offline tests."""
    leg = read_inflight_leg(execution_id)
    if leg is None:
        return {"found": False}
    is_open = not leg.proof_emitted and not leg.abandoned
    terminal = None if is_open else terminal_status_for_execution(execution_id)
    stall_stage: str | None = None
    error: str | None = None
    if not is_open:
        if leg.proof_emitted and not leg.delivered:
            stall_stage, error = delivery_failed_detail_for_execution(execution_id)
            if stall_stage or error:
                terminal = "failed"
        if stall_stage is None and error is None:
            stall_stage, error = stalled_detail_for_execution(execution_id)
    return {
        "found": True,
        "open": is_open,
        "terminal": terminal,
        "delivered": leg.delivered,
        "stall_stage": stall_stage,
        "error": error,
    }


@cdp_leg_status_router.get("/cdp-legs/{execution_id}")
def get_cdp_leg_status(execution_id: str) -> CdpLegStatusResponse:
    """Return 200 with ``found:false`` when the ledger has no row (never HTTP 404)."""
    payload = build_leg_status_payload(execution_id)
    return CdpLegStatusResponse(**payload)
