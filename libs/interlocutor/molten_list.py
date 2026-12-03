"""Molten :8 Cursor desk sidebar list (title + session_id, no select/click)."""

from __future__ import annotations

import asyncio
from typing import Any

from cursor_bridge.glass_services_js import GLASS_SIDEBAR_ROW_ID_FN
from cursor_bridge.grok_agent_subscriptions import _rows as _subscription_rows
from cursor_bridge.molten_transcript_export import _eval_on_gui

from interlocutor.targets import DisplayCursorWindowTarget

_LIST_JS = (
    GLASS_SIDEBAR_ROW_ID_FN
    + r"""
(() => {
  const rowTitle = (el) => {
    const titled = el.querySelector('[class*="agent-item__title"]');
    if (titled) {
      const text = (titled.textContent || '').replace(/\s+/g, ' ').trim();
      if (text) return text;
    }
    const aria = el.getAttribute && el.getAttribute('aria-label');
    if (aria) return String(aria).split(',')[0].trim();
    return (el.innerText || '').trim().split('\n')[0].trim();
  };
  const out = [];
  const seen = new Set();
  const selectors = [
    '[data-perf-id="glass-sidebar-agent-row"]',
    'li[data-sidebar-item-key]',
    '[data-sidebar-item-key]',
  ];
  for (const sel of selectors) {
    for (const el of document.querySelectorAll(sel)) {
      const session_id = glassSidebarAgentId(el);
      if (!session_id || seen.has(session_id)) continue;
      const title = rowTitle(el);
      if (!title) continue;
      seen.add(session_id);
      out.push({title, session_id, sidebar_index: out.length});
    }
  }
  return {ok: true, rows: out};
})()
"""
)


def _mailbox_by_session_id() -> dict[str, str]:
    """Map Molten session_id to mailbox agent name from live subscriptions."""
    try:
        from transport_utils import DEFAULT_AGENT_BUS_URL, make_sync_client

        with make_sync_client(DEFAULT_AGENT_BUS_URL) as client:
            resp = client.get("/endpoint-subscriptions")
    except Exception:
        return {}
    if resp.status_code >= 400:
        return {}
    try:
        payload = resp.json()
    except ValueError:
        return {}
    out: dict[str, str] = {}
    for row in _subscription_rows(payload):
        if row.get("state") not in (None, "subscribed"):
            continue
        session_id = str(row.get("agent_id") or "").strip()
        mailbox = str(row.get("agent") or "").strip()
        if session_id and mailbox:
            out[session_id] = mailbox
    return out


def probe_molten_sidebar_rows_sync(*, gui_host: str = ":8") -> dict[str, Any]:
    """CDP probe of every Molten sidebar row (no filter regex, no click)."""
    raw = asyncio.run(_eval_on_gui(gui_host, _LIST_JS, 20.0))
    if not isinstance(raw, dict):
        return {"ok": False, "code": "probe_failed", "reason": "bad_probe_payload"}
    if raw.get("ok") is False:
        return {
            "ok": False,
            "code": str(raw.get("reason") or "probe_failed"),
            "reason": str(raw.get("reason") or "probe_failed"),
        }
    rows = list(raw.get("rows") or [])
    return {"ok": True, "rows": rows}


def list_molten_cursor_sync(_target: DisplayCursorWindowTarget) -> dict[str, Any]:
    probe = probe_molten_sidebar_rows_sync(gui_host=":8")
    if probe.get("ok") is not True:
        return {
            **probe,
            "adapter": "molten_cursor",
            "op": "list",
            "display": _target.display,
            "agents": [],
        }
    mailboxes = _mailbox_by_session_id()
    agents: list[dict[str, Any]] = []
    for row in probe.get("rows") or []:
        if not isinstance(row, dict):
            continue
        session_id = str(row.get("session_id") or "").strip()
        title = str(row.get("title") or "").strip()
        if not session_id or not title:
            continue
        mailbox = mailboxes.get(session_id)
        agents.append(
            {
                "title": title,
                "session_id": session_id,
                "mailbox": mailbox,
                "mailbox_basis": "agent_bus.subscriptions"
                if mailbox
                else "not_resolved",
                "mailbox_authority": "agent_bus.subscriptions",
            }
        )
    return {
        "ok": True,
        "adapter": "molten_cursor",
        "op": "list",
        "display": _target.display,
        "agents": agents,
    }


__all__ = [
    "list_molten_cursor_sync",
    "probe_molten_sidebar_rows_sync",
]
