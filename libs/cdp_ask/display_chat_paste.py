"""Execute grant-gated display-chat operator paste."""

from __future__ import annotations

from cursor_bridge.operator_paste import deliver_operator_paste

from cdp_ask.display_chat_events import display_chat_pasted, emit
from cdp_ask.display_chat_models import (
    DisplayChatPasteRequest,
    DisplayChatPasteResponse,
    DisplayChatPasteStatus,
)


def _paste_status(
    raw: dict[str, object], *, ok: bool, reason: str
) -> DisplayChatPasteStatus:
    if reason == "operator_busy":
        return "operator_busy"
    if ok and reason == "delivered":
        return "delivered"
    if reason == "submit_unverified":
        return "submit_unverified"
    if reason == "readback_failed":
        return "readback_failed"
    return "refused"


def _to_response(
    raw: dict[str, object], *, req: DisplayChatPasteRequest
) -> DisplayChatPasteResponse:
    ok = bool(raw.get("ok"))
    reason = str(raw.get("reason") or "")
    code = None if ok else (reason or "refused")
    status = _paste_status(raw, ok=ok, reason=reason)
    return DisplayChatPasteResponse(
        ok=ok,
        status=status,
        code=code,
        reason=reason or None,
        display=str(raw.get("display") or req.display),
        app=str(raw.get("app") or req.app),
        agent_id=str(raw.get("agent_id") or req.agent_id),
        delivered=bool(raw.get("delivered")),
        readback_ok=bool(raw.get("readback_ok")),
        sha256_dom=str(raw.get("sha256_dom") or "") or None,
        sha256_png=str(raw.get("sha256_png") or "") or None,
        composer_empty_after=raw.get("composer_empty_after"),  # type: ignore[arg-type]
        assistant_began=raw.get("assistant_began"),  # type: ignore[arg-type]
        watermark_visible=raw.get("watermark_visible"),  # type: ignore[arg-type]
        locate_method=str(raw.get("locate_method") or "") or None,
        target_verified=raw.get("target_verified"),  # type: ignore[arg-type]
        submitted=raw.get("submitted"),  # type: ignore[arg-type]
        screenshot_path=str(raw.get("screenshot_path") or "") or None,
        verify_method=raw.get("verify_method"),  # type: ignore[arg-type]
    )


async def execute_display_chat_paste(
    req: DisplayChatPasteRequest,
) -> DisplayChatPasteResponse:
    from cdp_ask.grok_operator_actuation import relay_grok_operator_paste_if_needed

    relayed = await relay_grok_operator_paste_if_needed(req)
    if relayed is not None:
        return relayed
    raw = await deliver_operator_paste(
        display=req.display,
        app=req.app,
        agent_id=req.agent_id,
        text=req.text,
        grant=req.grant,
        authorization_source=req.authorization_source,
        scope=req.scope,
        select=req.select,
    )
    response = _to_response(raw, req=req)
    emit(
        display_chat_pasted(
            display=req.display,
            app=req.app,
            agent_id=req.agent_id,
            ok=response.ok,
            grant=req.grant,
            authorization_source=req.authorization_source,
            sha256_dom=response.sha256_dom,
            sha256_png=response.sha256_png,
            code=response.code,
        )
    )
    return response


async def execute_cursor_glass_paste(
    *,
    display: str,
    agent_id: str,
    text: str,
) -> dict[str, object]:
    """Paste into the resolved Glass page through the composer service map.

    The grok display-chat model rejects ``app=cursor``, and that rejection
    was an uncaught validation error (HTTP 500) after the wake had already
    picked the page. This path evaluates the same wake expression as display
    8: ``submitChatMaybeAbortCurrent(agentId, text)`` once the service map is
    mounted. A missing map refuses. It does not call the pane onSubmit.
    """
    from cursor_bridge.cdp_pages import list_pages
    from cursor_bridge.wake_delivery import (
        _paste_cursor_services,
        _pick_page,
        normalize_target,
    )

    target = normalize_target(display, "cursor")
    if not target.get("ok"):
        return {
            "ok": False,
            "reason": "unknown_target",
            "pasted": False,
            "delivered": False,
            "submitted": False,
            "display": str(display or ""),
            "app": "cursor",
            "agent_id": agent_id,
        }
    try:
        pages = list_pages(str(target["origin"]))
    except OSError as exc:
        return {
            "ok": False,
            "reason": "debug_unreachable",
            "detail": type(exc).__name__,
            "pasted": False,
            "delivered": False,
            "submitted": False,
            "display": str(target.get("display") or display),
            "app": "cursor",
            "agent_id": agent_id,
        }
    page = _pick_page(pages, "cursor")
    if page is None:
        return {
            "ok": False,
            "reason": "no_page",
            "pasted": False,
            "delivered": False,
            "submitted": False,
            "display": str(target.get("display") or display),
            "app": "cursor",
            "agent_id": agent_id,
            "pages": len(pages),
        }
    try:
        paste = await _paste_cursor_services(
            str(page["web_socket_debugger_url"]),
            text,
            agent_id=agent_id,
        )
    except (TimeoutError, RuntimeError, OSError) as exc:
        return {
            "ok": False,
            "reason": "paste_failed",
            "detail": type(exc).__name__,
            "pasted": False,
            "delivered": False,
            "submitted": False,
            "display": str(target.get("display") or display),
            "app": "cursor",
            "agent_id": agent_id,
        }
    reason = str(paste.get("reason") or "")
    submitted = bool(paste.get("ok")) and reason != "agent_running"
    return {
        "ok": bool(paste.get("ok")),
        "reason": reason or ("delivered" if paste.get("ok") else "refused"),
        "pasted": bool(paste.get("pasted") or paste.get("ok")),
        "delivered": bool(paste.get("delivered") or paste.get("ok")),
        "submitted": submitted,
        "display": str(target.get("display") or display),
        "app": "cursor",
        "agent_id": str(paste.get("agent_id") or agent_id),
    }
