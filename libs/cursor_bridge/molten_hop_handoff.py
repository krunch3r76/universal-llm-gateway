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
from cursor_bridge.cursor_window_config import normalize_gui_host

_SESSION_ROOT = Path.home() / ".grok" / "agent-host-daemon" / "sessions"

# Molten createAgent hostId by Glass host. Orion's attended ULG checkout is the
# ssh:io remote of the same path; :8 (and other hosts) stay local.
_MOLTEN_HOST_ID_BY_GUI_HOST = {
    "orion-node": "ssh:io",
    ":8": "local",
}


def resolve_molten_host_id(
    gui_host: str | None = None,
    host_id: str | None = None,
) -> str:
    """Resolve ``createAgent`` ``hostId`` for a hop target.

    An explicit ``host_id`` wins. Otherwise ``orion-node`` maps to ``ssh:io``
    (IO remote ULG); ``:8`` and unknown hosts map to ``local``.
    """
    explicit = str(host_id or "").strip()
    if explicit:
        return explicit
    key = normalize_gui_host(gui_host)
    return _MOLTEN_HOST_ID_BY_GUI_HOST.get(key, "local")


# createText stays empty. The handoff string is only the sendMessage text.
# sendMessage often returns false even when the user row lands; ok requires a
# visible conversation user row after setViewed + conversation.open.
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
  const conversation = bridges && bridges.conversation;
  if (!agents || typeof agents.createAgent !== 'function' || typeof agents.sendMessage !== 'function') {
    return {ok: false, reason: 'no_send_message'};
  }
  if (!conversation || typeof conversation.open !== 'function') {
    return {ok: false, reason: 'no_conversation_open'};
  }
  let created;
  try {
    created = await agents.createAgent({
      text: args.createText,
      sessionId: args.sessionId,
      hostId: args.hostId,
      target: {kind: 'folder', path: args.workspace},
    });
  } catch (e) {
    return {ok: false, reason: 'create_rejected', detail: String(e && e.message || e)};
  }
  let renamed = null;
  if (args.title) {
    try { renamed = await agents.renameAgent({sessionId: args.sessionId, title: args.title}); }
    catch (e) { renamed = {threw: String(e && e.message || e)}; }
  }
  // sendMessage before setViewed(attended). Attending first starts the agent on an empty
  // session and sendMessage often returns false with no conversation user row (ec73043d class).
  const messageId = crypto.randomUUID();
  let sent;
  try {
    sent = await agents.sendMessage({
      sessionId: args.sessionId,
      text: args.handoff,
      messageId,
    });
  } catch (e) {
    return {
      ok: false,
      reason: 'send_rejected',
      sessionId: args.sessionId,
      created,
      renamed,
      detail: String(e && e.message || e),
    };
  }
  const viewId = crypto.randomUUID();
  const needle = String(args.needle || args.handoff || '').slice(0, 80);
  let opened = null;
  let visible = false;
  let userTexts = [];
  const pollMs = Math.max(1000, Number(args.pollMs) || 15000);
  const deadline = Date.now() + pollMs;
  while (Date.now() < deadline) {
    try {
      opened = await conversation.open({viewId, sessionId: args.sessionId});
    } catch (e) {
      return {
        ok: false,
        reason: 'conversation_open_rejected',
        sessionId: args.sessionId,
        created,
        sent,
        renamed,
        viewed,
        detail: String(e && e.message || e),
      };
    }
    const rows = (opened && opened.rows) || [];
    userTexts = rows
      .filter((r) => r && r.kind === 'user')
      .map((r) => String(r.text || ''));
    visible = userTexts.some((t) => needle && t.includes(needle));
    if (visible) break;
    await new Promise((r) => setTimeout(r, 500));
  }
  let viewed = null;
  if (visible) {
    try {
      viewed = await agents.setViewed({
        sessionIds: [args.sessionId],
        attended: [args.sessionId],
      });
    } catch (e) {
      viewed = {threw: String(e && e.message || e)};
    }
  }
  let voiceMint = null;
  if (visible && args.mintVoice) {
    const voice = bridges && bridges.voice;
    if (voice && typeof voice.mint === 'function') {
      try {
        const minted = await voice.mint({agentId: args.sessionId});
        voiceMint = {
          kind: minted && minted.kind,
          model: minted && minted.model,
          voiceId: minted && minted.voiceId,
        };
      } catch (e) {
        voiceMint = {threw: String(e && e.message || e)};
      }
    } else {
      voiceMint = {skipped: true, reason: 'no_voice_bridge'};
    }
  }
  return {
    ok: visible,
    reason: visible ? undefined : 'no_visible_user_turn',
    sessionId: args.sessionId,
    messageId,
    viewId,
    created,
    sent,
    renamed,
    viewed,
    voiceMint,
    userTexts: userTexts.map((t) => t.slice(0, 120)),
  };
})()
"""


def hop_handoff_expression(
    session_id: str,
    handoff_text: str,
    *,
    workspace: str,
    title: str = "",
    host_id: str = "local",
    poll_ms: int = 15000,
    mint_voice: bool = True,
) -> str:
    """Build the page expression: empty createAgent text, then sendMessage.

    The handoff string is the sendMessage ``text``. createAgent receives
    ``createText`` ``""`` so a discarded create argument cannot be the turn.
    ``host_id`` is passed through to ``createAgent`` (``local`` or ``ssh:io``).
    Success requires a visible conversation user row matching the handoff
    needle; ``sendMessage`` returning false is not treated as failure.
    ``setViewed`` with attended runs only after visibility. ``voice.mint``
    runs by default so the successor has a minted voice ready when the
    operator activates voice on that tab (one live call at a time).
    """
    needle = handoff_text.strip().splitlines()[0][:80] if handoff_text.strip() else ""
    payload = {
        "sessionId": session_id,
        "handoff": handoff_text,
        "needle": needle,
        "workspace": workspace,
        "createText": "",
        "title": title,
        "hostId": host_id,
        "pollMs": int(poll_ms),
        "mintVoice": bool(mint_voice),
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
    host_id: str | None = None,
    title: str = "",
    timeout_s: float = 45.0,
    dry_run: bool = False,
    mint_voice: bool = True,
    continuity_brief: str | None = None,
    send_continuity: bool = True,
    continuity_thread: str | None = None,
    predecessor_id: str | None = None,
    export_uri: str | None = None,
) -> dict[str, Any]:
    """Allocate a successor, then send the handoff as its first user turn.

    ``dry_run`` returns the expression and does not touch the page. A live
    call evaluates it on the Cursor Glass page for ``gui_host``. ``host_id``
    overrides the gui_host default (``orion-node`` → ``ssh:io``, else ``local``).
    Live ``ok`` is true only when a conversation user row shows the handoff.

    ``mint_voice`` defaults to true: mint on the successor so activating
    voice there picks up the minted session (one live call at a time; the
    operator moves the call). Pass ``mint_voice=False`` / ``--no-mint-voice``
    to skip.

    After a successful hop (title + ``voice.mint``), a CONTINUITY brief is
    delivered via ``wake_tab`` when ``send_continuity`` is true (default).
    Pass ``continuity_brief`` or let a minimal brief build from
    ``export_uri`` / ``predecessor_id``.
    """
    from cursor_bridge.molten_hop_continuity import (
        build_hop_continuity_brief,
        send_hop_continuity_via_wake_tab,
    )

    sid = (session_id or "").strip() or str(uuid.uuid4())
    resolved_host_id = resolve_molten_host_id(gui_host, host_id)
    # Keep CDP await above the in-page visibility poll (default 15s).
    poll_ms = max(5000, int((timeout_s - 5.0) * 1000))
    expression = hop_handoff_expression(
        sid,
        handoff_text,
        workspace=workspace,
        title=title,
        host_id=resolved_host_id,
        poll_ms=poll_ms,
        mint_voice=mint_voice,
    )
    brief = (continuity_brief or "").strip()
    if send_continuity and not brief:
        brief = build_hop_continuity_brief(
            predecessor_id=predecessor_id,
            export_uri=export_uri,
        )
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "session_id": sid,
            "host_id": resolved_host_id,
            "expression": expression,
            "send_continuity": bool(send_continuity),
            "continuity_brief": brief if send_continuity else None,
        }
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
        return {
            "ok": False,
            "reason": "bad_result",
            "result": result,
            "session_id": sid,
            "host_id": resolved_host_id,
        }
    result.setdefault("session_id", sid)
    result.setdefault("host_id", resolved_host_id)
    if result.get("ok") and send_continuity and brief:
        successor = str(result.get("sessionId") or result.get("session_id") or sid)
        result["continuity"] = send_hop_continuity_via_wake_tab(
            gui_host=gui_host,
            agent_id=successor,
            brief=brief,
            thread=continuity_thread,
        )
    return result
