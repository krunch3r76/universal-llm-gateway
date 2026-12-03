"""Molten :8 title-resolved steer (sendMessage wake, no Glass paste/select)."""

from __future__ import annotations

from typing import Any

from cursor_bridge.molten_composer_submit_js import send_message_wake_expression
from cursor_bridge.molten_transcript_export import (
    _eval_on_gui,
    dialogue_messages_from_fetch,
    fetch_molten_conversation_rows,
)

from interlocutor.molten_list import probe_molten_sidebar_rows_sync
from interlocutor.molten_read import (
    normalize_molten_title,
    resolve_title_to_session,
)
from interlocutor.targets import DisplayCursorWindowTarget


def _eval_expression_sync(expression: str) -> Any:
    import asyncio

    return asyncio.run(_eval_on_gui(":8", expression, 20.0))


def count_user_text_matches(
    messages: list[dict[str, Any]], text: str
) -> int:
    """Committed user rows whose content exactly equals *text*."""
    want = str(text)
    return sum(
        1
        for m in messages
        if m.get("role") == "user" and str(m.get("content") or "") == want
    )


def _baseline_user_match_count(session_id: str, body: str) -> tuple[int, dict[str, Any] | None]:
    fetched = fetch_molten_conversation_rows(session_id, gui_host=":8")
    if not isinstance(fetched, dict) or fetched.get("ok") is False:
        return 0, {
            "ok": False,
            "code": "fetch_failed",
            "reason": str((fetched or {}).get("reason") or "fetch_failed"),
        }
    dialogue, _source = dialogue_messages_from_fetch(fetched)
    return count_user_text_matches(dialogue, body), None


def steer_molten_cursor_sync(
    target: DisplayCursorWindowTarget,
    *,
    title: str | None,
    body: str,
    voice: str,
    grant: str | None = None,
    authorization_source: str | None = None,
) -> dict[str, Any]:
    """Resolve by title, recheck session, send via link bridges, verify commit."""
    title_s = normalize_molten_title(title or "")
    if not title_s:
        return {
            "ok": False,
            "code": "title_required",
            "reason": "steer on display:8/cursor requires title",
            "delivered": False,
            "pasted": False,
            "adapter": "molten_cursor",
            "display": target.display,
        }

    probe = probe_molten_sidebar_rows_sync(gui_host=":8")
    rows = list(probe.get("rows") or []) if probe.get("ok") else []
    resolved = resolve_title_to_session(rows, title_s)
    if resolved.get("ok") is not True:
        return {
            **resolved,
            "delivered": False,
            "pasted": False,
            "adapter": "molten_cursor",
            "display": target.display,
        }

    session_id = str(resolved["session_id"])
    baseline_count, fetch_err = _baseline_user_match_count(session_id, body)
    if fetch_err is not None:
        return {
            **fetch_err,
            "session_id": session_id,
            "delivered": False,
            "pasted": False,
            "adapter": "molten_cursor",
            "display": target.display,
            "baseline_match_count": baseline_count,
        }

    probe2 = probe_molten_sidebar_rows_sync(gui_host=":8")
    rows2 = list(probe2.get("rows") or []) if probe2.get("ok") else []
    recheck = resolve_title_to_session(rows2, title_s)
    if recheck.get("ok") is not True:
        return {
            **recheck,
            "delivered": False,
            "pasted": False,
            "adapter": "molten_cursor",
            "display": target.display,
        }
    recheck_sid = str(recheck["session_id"])
    if recheck_sid != session_id:
        return {
            "ok": False,
            "code": "target_mismatch",
            "reason": "session_id changed before send",
            "session_id": session_id,
            "expected_session_id": session_id,
            "resolved_session_id": recheck_sid,
            "delivered": False,
            "pasted": False,
            "adapter": "molten_cursor",
            "display": target.display,
            "baseline_match_count": baseline_count,
        }

    try:
        expression = send_message_wake_expression(body, recheck_sid)
        send_res = _eval_expression_sync(expression)
    except Exception as exc:
        return {
            "ok": False,
            "code": "unknown",
            "reason": type(exc).__name__,
            "delivered": False,
            "pasted": False,
            "adapter": "molten_cursor",
            "display": target.display,
            "session_id": recheck_sid,
            "baseline_match_count": baseline_count,
            "steer_text": body,
        }

    if not isinstance(send_res, dict) or send_res.get("ok") is not True:
        return {
            "ok": False,
            "code": str((send_res or {}).get("reason") or "send_rejected"),
            "reason": str((send_res or {}).get("reason") or "send_rejected"),
            "delivered": bool((send_res or {}).get("delivered")),
            "pasted": False,
            "adapter": "molten_cursor",
            "display": target.display,
            "session_id": recheck_sid,
            "baseline_match_count": baseline_count,
            "steer_text": body,
        }

    post_fetched = fetch_molten_conversation_rows(recheck_sid, gui_host=":8")
    commit_verified = False
    post_count = baseline_count
    if isinstance(post_fetched, dict) and post_fetched.get("ok") is not False:
        dialogue, _source = dialogue_messages_from_fetch(post_fetched)
        post_count = count_user_text_matches(dialogue, body)
        commit_verified = post_count > baseline_count

    delivered = bool(send_res.get("delivered"))
    ok = commit_verified
    return {
        "ok": ok,
        "code": "committed" if commit_verified else "delivery_unconfirmed",
        "reason": "committed" if commit_verified else "delivery_unconfirmed",
        "delivered": delivered,
        "pasted": False,
        "adapter": "molten_cursor",
        "display": target.display,
        "session_id": recheck_sid,
        "title": resolved.get("title"),
        "voice": voice,
        "grant": grant,
        "authorization_source": authorization_source,
        "baseline_match_count": baseline_count,
        "post_match_count": post_count,
        "commit_verified": commit_verified,
        "steer_text": body,
        "transport": send_res.get("transport"),
        "message_id": send_res.get("message_id"),
    }


__all__ = [
    "count_user_text_matches",
    "steer_molten_cursor_sync",
]