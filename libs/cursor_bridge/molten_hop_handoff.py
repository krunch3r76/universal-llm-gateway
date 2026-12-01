"""Submit a hop handoff as the successor's first user turn.

``bridges.agents.createAgent`` allocates a Molten session and discards its
``text`` argument. Session ec73043d was seeded with zero turns and zero
prompts (daemon: ``0 piece(s) copied``, no user message). The handoff text
is delivered only by the following ``bridges.agents.sendMessage``.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import uuid
from pathlib import Path
from typing import Any

from cursor_bridge.cursor_agents_hop import (
    _eval_await,
    cursor_debug_url_for_gui_host,
    list_pages,
    pick_chat_page,
)

_SESSION_ROOT = Path.home() / ".grok" / "agent-host-daemon" / "sessions"

# createText stays empty. The handoff string is only the sendMessage text.
_HANDOFF_JS = r"""
(async () => {
  const args = %s;
  const hrefs = Array.from(document.querySelectorAll('link[rel=modulepreload]'))
    .map((el) => String(el.getAttribute('href') || '').trim())
    .filter((href) => /startup-shared-[^/]+\.js$/.test(href));
  if (hrefs.length !== 1) return {ok: false, reason: 'startup_shared', hrefs};
  const ns = await import(hrefs[0]);
  const bridgePat = /^function \w+\(\)\{return \w+\(\)\.link\.bridges\}$/;
  let accessor = null;
  let matches = 0;
  for (const key of Object.keys(ns)) {
    const exp = ns[key];
    if (typeof exp !== 'function') continue;
    if (bridgePat.test(Function.prototype.toString.call(exp))) {
      matches += 1;
      accessor = exp;
    }
  }
  if (matches !== 1 || !accessor) return {ok: false, reason: 'no_link_bridges'};
  let bridges;
  try { bridges = accessor(); } catch (e) {
    return {ok: false, reason: 'no_link_bridges'};
  }
  const agents = bridges && bridges.agents;
  if (!agents || typeof agents.createAgent !== 'function' || typeof agents.sendMessage !== 'function') {
    return {ok: false, reason: 'no_send_message'};
  }
  let created;
  try {
    created = await agents.createAgent({
      text: args.createText,
      sessionId: args.sessionId,
      hostId: 'local',
      target: {kind: 'folder', path: args.workspace},
    });
  } catch (e) {
    return {ok: false, reason: 'create_rejected', detail: String(e && e.message || e)};
  }
  const messageId = crypto.randomUUID();
  let sent;
  try {
    sent = await agents.sendMessage({
      sessionId: args.sessionId,
      text: args.handoff,
      messageId,
    });
  } catch (e) {
    return {ok: false, reason: 'send_rejected', sessionId: args.sessionId, created, detail: String(e && e.message || e)};
  }
  let renamed = null;
  if (args.title) {
    try { renamed = await agents.renameAgent({sessionId: args.sessionId, title: args.title}); }
    catch (e) { renamed = {threw: String(e && e.message || e)}; }
  }
  return {ok: true, sessionId: args.sessionId, messageId, created, sent, renamed};
})()
"""


def hop_handoff_expression(
    session_id: str,
    handoff_text: str,
    *,
    workspace: str,
    title: str = "",
) -> str:
    """Build the page expression: empty createAgent text, then sendMessage.

    The handoff string is the sendMessage ``text``. createAgent receives
    ``createText`` ``""`` so a discarded create argument cannot be the turn.
    """
    payload = {
        "sessionId": session_id,
        "handoff": handoff_text,
        "workspace": workspace,
        "createText": "",
        "title": title,
    }
    return _HANDOFF_JS % json.dumps(payload)


def read_host_turn_heads(session_id: str) -> dict[str, Any]:
    """Read the host session manifest turn and prompt heads.

    Returns ``turns`` and ``prompts`` from ``listHeads``. Missing session
    files return ``present`` false.
    """
    path = _SESSION_ROOT / session_id / "session.sqlite"
    if not path.is_file():
        return {"present": False, "session_id": session_id, "turns": None, "prompts": None}
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        row = con.execute(
            "SELECT value FROM ItemTable WHERE key = ?",
            ("agentHost:sessionManifest",),
        ).fetchone()
    finally:
        con.close()
    if row is None:
        return {"present": True, "session_id": session_id, "turns": None, "prompts": None}
    raw = row[0]
    if isinstance(raw, bytes):
        raw = raw.decode()
    manifest = json.loads(raw)
    heads = manifest.get("listHeads") or {}
    return {
        "present": True,
        "session_id": session_id,
        "turns": heads.get("turns"),
        "prompts": heads.get("prompt"),
    }


def store_contains(session_id: str, needle: str) -> bool:
    """True when any host blob or manifest value contains ``needle``."""
    root = _SESSION_ROOT / session_id
    if not root.is_dir():
        return False
    for path in root.iterdir():
        if not path.is_file():
            continue
        try:
            data = path.read_bytes()
        except OSError:
            continue
        if needle.encode() in data:
            return True
    return False


def submit_hop_handoff(
    handoff_text: str,
    *,
    session_id: str | None = None,
    workspace: str,
    gui_host: str | None = ":8",
    title: str = "",
    timeout_s: float = 20.0,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Allocate a successor, then send the handoff as its first user turn.

    ``dry_run`` returns the expression and does not touch the page. A live
    call evaluates it on the Cursor Glass page for ``gui_host``.
    """
    sid = (session_id or "").strip() or str(uuid.uuid4())
    expression = hop_handoff_expression(
        sid, handoff_text, workspace=workspace, title=title
    )
    if dry_run:
        return {"ok": True, "dry_run": True, "session_id": sid, "expression": expression}
    origin = cursor_debug_url_for_gui_host(gui_host)
    try:
        pages = list_pages(origin, timeout_s=min(timeout_s, 5.0))
    except OSError as exc:
        return {"ok": False, "reason": "debug_unreachable", "detail": type(exc).__name__}
    page = pick_chat_page(pages)
    if page is None:
        return {"ok": False, "reason": "no_page", "pages": len(pages)}
    ws_url = page["web_socket_debugger_url"]

    async def _run() -> Any:
        import websockets

        async with websockets.connect(ws_url, max_size=2_000_000) as ws:
            return await _eval_await(ws, 1, expression, timeout_s)

    result = asyncio.run(_run())
    if not isinstance(result, dict):
        return {"ok": False, "reason": "bad_result", "result": result, "session_id": sid}
    result.setdefault("session_id", sid)
    return result
