"""Grant-gated preflight and submit for claude.ai/code/project tabs."""

from __future__ import annotations

from typing import Any, Literal

from chat_harvest.models import ClassifyOk, claude_code_project_key
from pydantic import BaseModel

from cdp_ask.code_project_page import (
    attach_page,
    await_committed_turn,
    classify_project,
    find_existing_turn,
    normalize_project_text,
    payload_sha256,
    permission_refused,
    read_live,
    resolve_cdp,
    tab_resolution,
)

Grant = Literal["explicit", "operator"]
_VALID_GRANTS = frozenset({"explicit", "operator"})

_delivery_receipts: dict[str, dict[str, Any]] = {}


def grant_refuse() -> dict[str, Any]:
    return {
        "outcome": "refused",
        "code": "grant_required",
        "reason": "grant must be explicit or operator",
    }


class CodeProjectPreflightRequest(BaseModel):
    url: str
    grant: Grant | None = None
    cdp_url: str | None = None


class CodeProjectSubmitRequest(BaseModel):
    url: str
    grant: Grant | None = None
    cdp_url: str | None = None
    target_id: str
    model_aria: str
    draft_sha256: str
    payload: str
    payload_sha256: str
    operation_id: str | None = None


class CodeProjectRecordRequest(BaseModel):
    turn_key: str
    consumption: str | None = None
    disposition: str | None = None
    action: str | None = None


async def execute_preflight(req: CodeProjectPreflightRequest) -> dict[str, Any]:
    if req.grant not in _VALID_GRANTS:
        return grant_refuse()
    classified = classify_project(req.url)
    if not isinstance(classified, ClassifyOk):
        return classified
    cdp = resolve_cdp(req.cdp_url)
    if not isinstance(cdp, str):
        return cdp
    resolved = tab_resolution(cdp, classified.url)
    if resolved.get("outcome") != "ok":
        return {k: v for k, v in resolved.items() if k != "match"}
    match = resolved["match"]
    pw = None
    try:
        page, pw = await attach_page(cdp, match["target_id"])
        live = await read_live(page)
        if permission_refused(live["approval_chip"], live["dialog_visible"]):
            return {
                "outcome": "refused",
                "code": "permission_refused",
                "reason": "permission chip or dialog blocks submit",
                "permission": live["permission"],
            }
        return {
            "outcome": "ready",
            "url": live["url"],
            "target_id": match["target_id"],
            "model_aria": live["model_aria"],
            "generation": live["generation"],
            "permission": live["permission"],
            "draft_len": live["draft_len"],
            "draft_sha256": live["draft_sha256"],
        }
    finally:
        if pw is not None:
            await pw.stop()


async def execute_submit(req: CodeProjectSubmitRequest) -> dict[str, Any]:
    if req.grant not in _VALID_GRANTS:
        return grant_refuse()
    if req.payload_sha256 != payload_sha256(req.payload):
        return {
            "outcome": "refused",
            "code": "conflict",
            "reason": "payload_sha256 mismatch",
        }
    classified = classify_project(req.url)
    if not isinstance(classified, ClassifyOk):
        return classified
    cdp = resolve_cdp(req.cdp_url)
    if not isinstance(cdp, str):
        return cdp
    resolved = tab_resolution(cdp, classified.url, want_target_id=req.target_id)
    if resolved.get("outcome") != "ok":
        return {k: v for k, v in resolved.items() if k != "match"}
    pw = None
    try:
        page, pw = await attach_page(cdp, req.target_id)
        live = await read_live(page)
        if permission_refused(live["approval_chip"], live["dialog_visible"]):
            return {
                "outcome": "refused",
                "code": "permission_refused",
                "reason": "permission chip or dialog blocks submit",
            }
        if live["stop_visible"]:
            return {
                "outcome": "refused",
                "code": "conflict",
                "reason": "generation stop visible",
            }
        if (
            live["model_aria"] != req.model_aria
            or live["draft_sha256"] != req.draft_sha256
        ):
            return {
                "outcome": "refused",
                "code": "conflict",
                "reason": "live page drift",
            }
        page_key = claude_code_project_key(live["url"])
        want_key = claude_code_project_key(classified.url)
        if page_key != want_key:
            return {"outcome": "refused", "code": "conflict", "reason": "url mismatch"}

        existing = find_existing_turn(live["turns"], req.payload)
        if existing:
            return store_delivery(existing, req)

        norm_payload = normalize_project_text(req.payload)
        if live["draft_text"] != norm_payload:
            composer = page.locator('[data-testid="code-prompt-input"]')
            await composer.click()
            await composer.evaluate(
                "(el, text) => { el.innerText = text; el.textContent = text; }",
                norm_payload,
            )
        live_after = await read_live(page)
        if live_after["draft_text"] != norm_payload:
            return {
                "outcome": "refused",
                "code": "conflict",
                "reason": "composer does not match payload before send",
            }
        send = page.locator('[data-testid="code-prompt-send"]')
        if not await send.count():
            return {
                "outcome": "refused",
                "code": "conflict",
                "reason": "send control missing",
            }
        if await send.is_disabled():
            return {"outcome": "refused", "code": "conflict", "reason": "send disabled"}
        await send.click()

        turn_key = await await_committed_turn(
            page, norm_payload, prev_turns=live["turns"]
        )
        if not turn_key:
            return {
                "outcome": "refused",
                "code": "submit_unverified",
                "reason": "no committed user turn after send",
            }
        return store_delivery(turn_key, req)
    finally:
        if pw is not None:
            await pw.stop()


def store_delivery(turn_key: str, req: CodeProjectSubmitRequest) -> dict[str, Any]:
    receipt = {
        "outcome": "delivered",
        "delivery": {
            "turn_key": turn_key,
            "payload_sha256": req.payload_sha256,
            "target_id": req.target_id,
            "url": req.url,
            "operation_id": req.operation_id,
            "model_aria": req.model_aria,
        },
        "consumption": None,
        "disposition": None,
        "action": None,
    }
    _delivery_receipts[turn_key] = dict(receipt)
    return receipt


def execute_record(req: CodeProjectRecordRequest) -> dict[str, Any]:
    base = _delivery_receipts.get(req.turn_key)
    if base is None:
        return {
            "outcome": "refused",
            "code": "receipt_not_found",
            "reason": "no delivery receipt for turn_key",
        }
    updated = dict(base)
    if req.consumption is not None:
        updated["consumption"] = req.consumption
    if req.disposition is not None:
        updated["disposition"] = req.disposition
    if req.action is not None:
        updated["action"] = req.action
    _delivery_receipts[req.turn_key] = updated
    return updated


def clear_delivery_receipts_for_tests() -> None:
    _delivery_receipts.clear()
