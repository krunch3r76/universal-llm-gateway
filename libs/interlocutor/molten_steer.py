"""Molten :8 title-resolved steer (sendMessage wake, no Glass paste/select)."""

from __future__ import annotations

import time
from typing import Any, Callable

_CONFIRM_POLL_ATTEMPTS = 4
_CONFIRM_POLL_SLEEP_S = 0.5
_confirm_sleeper: Callable[[float], None] = time.sleep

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
from interlocutor.targets import DisplayCursorWindowTarget, DisplayEightTarget


def _eval_expression_sync(expression: str) -> Any:
    import asyncio

    return asyncio.run(_eval_on_gui(":8", expression, 20.0))


def fetch_commit_proof_incomplete(
    fetched: dict[str, Any],
    dialogue: list[dict[str, Any]],
    source: str,
) -> bool:
    """True when this fetch cannot decisively prove or disprove commit."""
    if not isinstance(fetched, dict) or fetched.get("ok") is False:
        return True
    if fetched.get("transcriptError"):
        return True
    if (
        bool(fetched.get("hasOlder"))
        and source == "molten.conversation.open"
        and not dialogue
    ):
        return True
    return False


def commit_proven_in_dialogue(
    dialogue: list[dict[str, Any]],
    *,
    body: str,
    baseline_count: int,
    receipt_message_id: Any,
) -> tuple[bool, int]:
    post_count = count_user_text_matches(dialogue, body)
    if post_count > baseline_count:
        return True, post_count
    if receipt_message_id is not None:
        want = str(receipt_message_id)
        for msg in dialogue:
            if str(msg.get("message_id") or "") == want:
                return True, post_count
    return False, post_count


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


def _session_present_on_molten_sidebar(session_id: str) -> dict[str, Any]:
    """Refuse when *session_id* is absent from the latest :8 sidebar probe."""
    sid = str(session_id or "").strip()
    if not sid:
        return {
            "ok": False,
            "code": "agent_id_required",
            "reason": "display:8 steer requires session_id",
        }
    probe = probe_molten_sidebar_rows_sync(gui_host=":8")
    if probe.get("ok") is not True:
        code = str(probe.get("code") or probe.get("reason") or "probe_failed")
        return {
            "ok": False,
            "code": code,
            "reason": str(probe.get("reason") or code),
        }
    rows = list(probe.get("rows") or [])
    present = any(
        isinstance(row, dict) and str(row.get("session_id") or "").strip() == sid
        for row in rows
    )
    if not present:
        return {
            "ok": False,
            "code": "target_absent",
            "reason": f"session_id {sid!r} not in Molten sidebar",
        }
    return {"ok": True, "session_id": sid}


def _molten_send_and_confirm_commit(
    session_id: str,
    *,
    body: str,
    voice: str,
    display: str,
    baseline_count: int,
    grant: str | None = None,
    authorization_source: str | None = None,
    title: str | None = None,
) -> dict[str, Any]:
    """Shared sendMessage path with bounded transcript confirmation."""
    recheck_sid = session_id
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
            "display": display,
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
            "display": display,
            "session_id": recheck_sid,
            "baseline_match_count": baseline_count,
            "steer_text": body,
        }

    receipt_message_id = send_res.get("message_id")
    commit_verified = False
    post_count = baseline_count
    for attempt in range(_CONFIRM_POLL_ATTEMPTS):
        post_fetched = fetch_molten_conversation_rows(recheck_sid, gui_host=":8")
        if isinstance(post_fetched, dict) and post_fetched.get("ok") is not False:
            dialogue, source = dialogue_messages_from_fetch(post_fetched)
            if not fetch_commit_proof_incomplete(post_fetched, dialogue, source):
                proven, post_count = commit_proven_in_dialogue(
                    dialogue,
                    body=body,
                    baseline_count=baseline_count,
                    receipt_message_id=receipt_message_id,
                )
                if proven:
                    commit_verified = True
                    break
        if attempt < _CONFIRM_POLL_ATTEMPTS - 1:
            _confirm_sleeper(_CONFIRM_POLL_SLEEP_S)

    delivered = bool(send_res.get("delivered"))
    ok = commit_verified
    out: dict[str, Any] = {
        "ok": ok,
        "code": "committed" if commit_verified else "delivery_unconfirmed",
        "reason": "committed" if commit_verified else "delivery_unconfirmed",
        "delivered": delivered,
        "pasted": False,
        "adapter": "molten_cursor",
        "display": display,
        "session_id": recheck_sid,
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
    if title is not None:
        out["title"] = title
    return out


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

    return _molten_send_and_confirm_commit(
        recheck_sid,
        body=body,
        voice=voice,
        display=target.display,
        baseline_count=baseline_count,
        grant=grant,
        authorization_source=authorization_source,
        title=str(resolved.get("title") or title_s),
    )


def steer_molten_cursor_by_session_id_sync(
    target: DisplayEightTarget,
    *,
    body: str,
    voice: str,
    grant: str | None = None,
    authorization_source: str | None = None,
) -> dict[str, Any]:
    """Steer ``display:8/<session_id>/cursor`` without Glass paste/select."""
    session_id = str(target.agent_id or "").strip()
    if not session_id:
        return {
            "ok": False,
            "code": "agent_id_required",
            "reason": "display:8 steer requires session_id",
            "delivered": False,
            "pasted": False,
            "adapter": "molten_cursor",
            "display": target.display,
        }

    present = _session_present_on_molten_sidebar(session_id)
    if present.get("ok") is not True:
        return {
            **present,
            "delivered": False,
            "pasted": False,
            "adapter": "molten_cursor",
            "display": target.display,
        }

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

    recheck = _session_present_on_molten_sidebar(session_id)
    if recheck.get("ok") is not True:
        return {
            **recheck,
            "delivered": False,
            "pasted": False,
            "adapter": "molten_cursor",
            "display": target.display,
            "baseline_match_count": baseline_count,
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

    return _molten_send_and_confirm_commit(
        recheck_sid,
        body=body,
        voice=voice,
        display=target.display,
        baseline_count=baseline_count,
        grant=grant,
        authorization_source=authorization_source,
    )


__all__ = [
    "commit_proven_in_dialogue",
    "count_user_text_matches",
    "fetch_commit_proof_incomplete",
    "steer_molten_cursor_by_session_id_sync",
    "steer_molten_cursor_sync",
]