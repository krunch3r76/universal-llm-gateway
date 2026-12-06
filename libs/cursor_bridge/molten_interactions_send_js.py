"""CDP expressions for ``bridges.interactions.send`` on Molten Glass pages."""

from __future__ import annotations

import json
from typing import Any

MOLTEN_LINK_BRIDGES_FN = r"""
async function moltenLinkBridges() {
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
  try {
    return {ok: true, bridges: accessor()};
  } catch (e) {
    return {ok: false, reason: 'no_link_bridges', detail: String(e && e.message || e)};
  }
}
"""


def interactions_send_expression(
    session_id: str,
    text: str,
    *,
    model: dict[str, Any],
    mode: str = "agent",
    message_id: str | None = None,
    poll_ms: int = 15000,
    handoff_needle: str = "",
) -> str:
    """Build an async IIFE: ``interactions.send`` and poll for a visible user row."""
    payload = {
        "sessionId": session_id,
        "text": text,
        "mode": mode,
        "model": model,
        "images": [],
        "messageId": message_id,
        "pollMs": poll_ms,
        "needle": handoff_needle,
    }
    return _INTERACTIONS_SEND_JS % json.dumps(payload)


_INTERACTIONS_SEND_JS = (
    r"""
(async () => {
"""
    + MOLTEN_LINK_BRIDGES_FN
    + r"""
  const args = %s;
  const resolved = await moltenLinkBridges();
  if (!resolved.ok) return resolved;
  const bridges = resolved.bridges;
  const interactions = bridges && bridges.interactions;
  const conversation = bridges && bridges.conversation;
  if (!interactions || typeof interactions.send !== 'function') {
    return {ok: false, reason: 'no_interactions_send'};
  }
  if (!conversation || typeof conversation.open !== 'function') {
    return {ok: false, reason: 'no_conversation_open'};
  }
  const messageId = args.messageId || crypto.randomUUID();
  let sent;
  try {
    sent = await interactions.send({
      sessionId: args.sessionId,
      text: args.text,
      mode: args.mode,
      model: args.model,
      images: args.images || [],
      messageId,
    });
  } catch (e) {
    return {
      ok: false,
      reason: 'interactions_send_rejected',
      detail: String(e && e.message || e),
      sessionId: args.sessionId,
    };
  }
  const viewId = crypto.randomUUID();
  const needle = String(args.needle || args.text || '').slice(0, 80);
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
        sent,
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
  return {
    ok: visible,
    reason: visible ? undefined : 'no_visible_user_turn',
    sessionId: args.sessionId,
    messageId,
    sent,
    transport: 'interactions.send',
    userTexts: userTexts.map((t) => t.slice(0, 120)),
  };
})()
"""
)
