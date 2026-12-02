"""Hop post-successor steps: mailbox rebind, then CONTINUITY wake_tab."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

_HOP_REBIND_BOUND_BY = "desk-hop"
_HOP_REBIND_AGENT = "cursor"
_HOP_REBIND_SURFACE = "cursor"


def build_hop_continuity_brief(
    *,
    predecessor_id: str | None = None,
    export_uri: str | None = None,
    completed: Sequence[str] | None = None,
    verified: Sequence[str] | None = None,
    open_items: Sequence[str] | None = None,
    mailbox: str | None = None,
) -> str:
    """Format the CONTINUITY user turn; mailbox id is context text only."""
    lines: list[str] = ["CONTINUITY from hop predecessor."]
    if predecessor_id:
        lines[0] = f"CONTINUITY from predecessor {predecessor_id}."
    if mailbox:
        lines.append(f"Mailbox: {mailbox}.")
    lines.append("")
    lines.append("Where we left off:")
    done = [str(x).strip() for x in (completed or ()) if str(x).strip()]
    if done:
        lines.append("Completed:")
        lines.extend(f"- {item}" for item in done)
    else:
        lines.append("Completed: (see export / handoff pointer).")
    verified_items = [str(x).strip() for x in (verified or ()) if str(x).strip()]
    if export_uri and not any(export_uri in v for v in verified_items):
        verified_items = [f"export {export_uri}", *verified_items]
    if verified_items:
        lines.append("Verified:")
        lines.extend(f"- {item}" for item in verified_items)
    opens = [str(x).strip() for x in (open_items or ()) if str(x).strip()]
    if opens:
        lines.append("Open / size-gate:")
        lines.extend(f"- {item}" for item in opens)
    if export_uri:
        lines.append("")
        lines.append(f"Export: {export_uri}")
    lines.append("")
    lines.append(
        "Confirm you received this continuity and are ready to continue from here. "
        "Do not re-read a compaction segment."
    )
    return "\n".join(lines)


def rebind_hop_mailbox_subscription(
    *,
    mailbox: str,
    successor_id: str,
    gui_host: str | None,
    title: str = "",
    predecessor_id: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Rebind mailbox thread_scope to successor via agent-bus subscribe (UDS).

    Same endpoint as MCP ``agent_bus`` ``subscribe``. Does not set
    ``AGENT_BUS_DB_PATH``. Specimen: 22842 replaced 22840 on mailbox 25759.
    """
    scope = str(mailbox or "").strip()
    succ = str(successor_id or "").strip()
    host = str(gui_host or "orion-node").strip() or "orion-node"
    if not scope or not succ:
        return {"ok": False, "reason": "rebind_missing_mailbox_or_successor"}
    payload = {
        "agent": _HOP_REBIND_AGENT,
        "thread_scope": scope,
        "surface": _HOP_REBIND_SURFACE,
        "display": host,
        "title": (title or f"{scope} hop").strip(),
        "agent_id": succ,
        "bound_by": _HOP_REBIND_BOUND_BY,
    }
    if predecessor_id:
        payload["evidence"] = f"hop_rebind predecessor={predecessor_id}"
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "op": "subscribe",
            "path": "/endpoint-subscriptions",
            "payload": payload,
        }
    from bus_watch.digest_budget import agent_bus_bearer_headers
    from transport_utils.client_factory import DEFAULT_AGENT_BUS_URL, make_sync_client

    headers = agent_bus_bearer_headers()
    if not headers:
        return {"ok": False, "reason": "rebind_auth_missing", "payload": payload}
    try:
        with make_sync_client(DEFAULT_AGENT_BUS_URL, timeout=15.0) as client:
            resp = client.post(
                "/endpoint-subscriptions", json=payload, headers=headers
            )
    except Exception as exc:  # noqa: BLE001 — endpoint refuse must not crash hop
        return {
            "ok": False,
            "reason": "rebind_unreachable",
            "detail": f"{type(exc).__name__}: {exc}"[:200],
            "payload": payload,
        }
    try:
        body = resp.json()
    except ValueError:
        body = {"raw": resp.text[:300]}
    if resp.status_code >= 400:
        return {
            "ok": False,
            "reason": f"rebind_http_{resp.status_code}",
            "body": body,
            "payload": payload,
        }
    row = body.get("row") if isinstance(body, dict) else None
    prior = body.get("prior") if isinstance(body, dict) else None
    return {
        "ok": True,
        "op": "subscribe",
        "appended": bool(body.get("appended")) if isinstance(body, dict) else None,
        "subscription_id": (row or {}).get("id") if isinstance(row, dict) else None,
        "agent_id": (row or {}).get("agent_id") if isinstance(row, dict) else succ,
        "prior_subscription_id": (
            (prior or {}).get("id") if isinstance(prior, dict) else None
        ),
        "prior_agent_id": (
            (prior or {}).get("agent_id") if isinstance(prior, dict) else None
        ),
        "payload": payload,
        "body": body,
    }


def continuity_brief_delivery_needle(brief: str) -> dict[str, str | None]:
    """Parse predecessor id and mailbox from a formatted CONTINUITY brief."""
    predecessor_id: str | None = None
    mailbox: str | None = None
    for line in str(brief or "").splitlines():
        if line.startswith("CONTINUITY from predecessor "):
            predecessor_id = line.removeprefix("CONTINUITY from predecessor ").rstrip(
                "."
            ).strip() or None
        elif line.startswith("Mailbox: "):
            mailbox = line.removeprefix("Mailbox: ").rstrip(".").strip() or None
    return {"predecessor_id": predecessor_id, "mailbox": mailbox}


def user_turn_matches_continuity_brief(
    text: str,
    *,
    predecessor_id: str | None,
    mailbox: str | None,
) -> bool:
    """True when a conversation user row looks like this hop's CONTINUITY brief."""
    body = str(text or "").strip()
    if not body.startswith("CONTINUITY from predecessor "):
        return False
    pred = str(predecessor_id or "").strip()
    if pred and pred not in body:
        return False
    mb = str(mailbox or "").strip()
    if mb and f"Mailbox: {mb}." not in body and f"Mailbox: {mb}\n" not in body:
        return False
    return True


def successor_already_has_continuity_brief(
    *,
    session_id: str,
    predecessor_id: str | None,
    mailbox: str | None,
    gui_host: str | None,
    timeout_s: float = 12.0,
) -> dict[str, Any]:
    """Probe Molten ``conversation.open`` / transcript for a delivered CONTINUITY row."""
    from cursor_bridge.molten_transcript_export import (
        dialogue_messages_from_fetch,
        fetch_molten_conversation_rows,
    )

    sid = str(session_id or "").strip()
    if not sid:
        return {"present": False, "check_ok": False, "reason": "missing_session_id"}
    try:
        fetched = fetch_molten_conversation_rows(
            sid, gui_host=gui_host, timeout_s=timeout_s
        )
    except (TimeoutError, RuntimeError, OSError) as exc:
        return {
            "present": False,
            "check_ok": False,
            "reason": "fetch_exception",
            "detail": type(exc).__name__,
        }
    if not isinstance(fetched, dict) or not fetched.get("ok"):
        return {
            "present": False,
            "check_ok": False,
            "reason": str(fetched.get("reason") or "fetch_failed"),
        }
    messages, source = dialogue_messages_from_fetch(fetched)
    user_texts = [
        str(m.get("content") or "")
        for m in messages
        if str(m.get("role") or "") == "user"
    ]
    for row in fetched.get("rows") or []:
        if isinstance(row, dict) and str(row.get("kind") or "").lower() == "user":
            user_texts.append(str(row.get("text") or ""))
    seen: set[str] = set()
    for text in user_texts:
        key = text.strip()
        if not key or key in seen:
            continue
        seen.add(key)
        if user_turn_matches_continuity_brief(
            text, predecessor_id=predecessor_id, mailbox=mailbox
        ):
            return {
                "present": True,
                "check_ok": True,
                "source": source,
                "matched_prefix": key[:120],
            }
    return {"present": False, "check_ok": True, "source": source}


def send_hop_continuity_via_wake_tab(
    *,
    gui_host: str | None,
    agent_id: str,
    brief: str,
    thread: str | None = None,
) -> dict[str, Any]:
    """Deliver CONTINUITY via wake_tab (successor agent_id after mailbox rebind)."""
    from cursor_bridge.bridge_glass_relay import relay_wake_tab

    aid = str(agent_id or "").strip()
    body = str(brief or "").strip()
    if not aid or not body:
        return {"ok": False, "reason": "continuity_missing_agent_or_brief"}
    host = str(gui_host or ":8").strip() or ":8"
    needles = continuity_brief_delivery_needle(body)
    dedupe = successor_already_has_continuity_brief(
        session_id=aid,
        predecessor_id=needles.get("predecessor_id"),
        mailbox=needles.get("mailbox"),
        gui_host=host,
    )
    if dedupe.get("present"):
        return {
            "ok": True,
            "op": "wake_tab",
            "continuity": True,
            "skipped": True,
            "reason": "continuity_already_present",
            "dedupe": dedupe,
        }
    out = relay_wake_tab(
        gui_host=host,
        agent_id=aid,
        body=body,
        thread=thread,
    )
    out.setdefault("op", "wake_tab")
    out.setdefault("continuity", True)
    if dedupe.get("check_ok"):
        out["dedupe_probe"] = dedupe
    return out


def after_hop_successor(
    *,
    successor_id: str,
    gui_host: str | None,
    continuity_brief: str | None = None,
    send_continuity: bool = True,
    mailbox: str | None = None,
    title: str = "",
    predecessor_id: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Rebind mailbox to successor (when set), then CONTINUITY by agent id."""
    out: dict[str, Any] = {"ok": True, "successor_id": successor_id}
    mb = str(mailbox or "").strip() or None
    if mb:
        out["mailbox_rebind"] = rebind_hop_mailbox_subscription(
            mailbox=mb,
            successor_id=successor_id,
            gui_host=gui_host,
            title=title,
            predecessor_id=predecessor_id,
            dry_run=dry_run,
        )
        if not out["mailbox_rebind"].get("ok"):
            out["ok"] = False
    if send_continuity:
        brief = str(continuity_brief or "").strip()
        if not brief:
            brief = build_hop_continuity_brief(
                predecessor_id=predecessor_id,
                mailbox=mb,
            )
        if dry_run:
            out["continuity"] = {
                "ok": True,
                "dry_run": True,
                "agent_id": successor_id,
                "thread": None,
                "brief": brief,
            }
        else:
            out["continuity"] = send_hop_continuity_via_wake_tab(
                gui_host=gui_host,
                agent_id=successor_id,
                brief=brief,
                thread=None,
            )
            if not out["continuity"].get("ok"):
                out["ok"] = False
    return out
