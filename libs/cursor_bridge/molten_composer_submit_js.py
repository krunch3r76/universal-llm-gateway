"""Molten Glass wake fallthrough via the page startup-shared link bridges.

When ``glassServiceMap`` returns null, Molten shells still preload a single
``startup-shared-*.js`` module that exposes ``link.bridges``. The wake imports
that module, resolves the bridges accessor, and calls
``bridges.agents.sendMessage`` once for the target session.
"""

from __future__ import annotations

import json


def send_message_wake_expression(line: str, agent_id: str) -> str:
    """CDP expression: ``sendMessage`` wake with no tab switch or DOM composer."""
    text = json.dumps(line)
    aid = json.dumps(str(agent_id or "").strip())
    return (
        "(async () => {\n"
        f"{MOLTEN_COMPOSER_SERVICE_MAP_FN}\n"
        f"  return await submitViaMountedComposerServiceMap({text}, {aid});\n"
        "})()"
    )


MOLTEN_COMPOSER_SERVICE_MAP_FN = r"""
async function submitViaMountedComposerServiceMap(text, agentId) {
  const want = String(agentId || '').trim();
  if (!want) return {ok: false, reason: 'no_agent_id'};
  const hrefs = Array.from(document.querySelectorAll('link[rel=modulepreload]'))
    .map((el) => String(el.getAttribute('href') || '').trim())
    .filter((href) => /startup-shared-[^/]+\.js$/.test(href));
  if (hrefs.length === 0) return {ok: false, reason: 'no_startup_shared'};
  if (hrefs.length > 1) return {ok: false, reason: 'ambiguous_startup_shared'};
  const ns = await import(hrefs[0]);
  const bridgePat = /^function \w+\(\)\{return \w+\(\)\.link\.bridges\}$/;
  let accessor = null;
  let matches = 0;
  for (const key of Object.keys(ns)) {
    const exp = ns[key];
    if (typeof exp !== 'function') continue;
    const src = Function.prototype.toString.call(exp);
    if (bridgePat.test(src)) {
      matches += 1;
      accessor = exp;
    }
  }
  if (matches !== 1 || !accessor) return {ok: false, reason: 'no_link_bridges'};
  let bridges;
  try {
    bridges = accessor();
  } catch (_) {
    return {ok: false, reason: 'no_link_bridges'};
  }
  if (!bridges || !bridges.agents || typeof bridges.agents.sendMessage !== 'function') {
    return {ok: false, reason: 'no_send_message'};
  }
  const messageId = crypto.randomUUID();
  try {
    await bridges.agents.sendMessage({sessionId: want, text, messageId});
    return {
      ok: true,
      delivered: true,
      agent_id: want,
      transport: 'link_bridges',
      message_id: messageId,
    };
  } catch (_) {
    return {ok: false, reason: 'send_rejected', agent_id: want};
  }
}
"""
