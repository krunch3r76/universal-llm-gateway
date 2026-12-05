"""Harness-line filtering and voice-call accounting for Molten transcript export.

Two things the chat transcript gets wrong for a dialogue-only export:

* The bridge pastes ``BRIDGE_WAKE thread=… turn=… …`` into the composer. Molten
  records it as a user turn; it is harness traffic, not dialogue.
* Spoken-only replies have no ``conversation.transcript`` row. The only record is
  the realtime voice store behind ``bridges.voice.calls()`` (keys
  ``glass.realtimeVoice.calls/<session>/<call>`` and
  ``glass.realtimeVoice.callTurns/<session>/<call>/<n>``). Its ``assistant``
  lines are what the voice front end said; it carries no per-line timestamp or
  chat anchor (only one anchor per call), and it does not mark which lines were
  agent-authored ``SendToCall`` payloads. They cannot be placed in conversation
  order or attributed without guessing, so the export only counts them.
"""

from __future__ import annotations

import re
from typing import Any

_WAKE_LINE = re.compile(r"^BRIDGE_WAKE\s+thread=\S+\s+turn=\S+(?:\s+\w+=\S+)*$")

# Spliced into the CDP fetch expression (``bridges`` and ``args`` are in scope).
# Must not contain a percent sign: the host expression is %-formatted.
VOICE_SUMMARY_JS = r"""
  let voice = {ok: false, reason: 'no_voice_bridge'};
  if (bridges.voice && typeof bridges.voice.calls === 'function') {
    try {
      const store = (await bridges.voice.calls()) || {};
      const headPrefix = 'glass.realtimeVoice.calls/' + args.sessionId + '/';
      const turnPrefix = 'glass.realtimeVoice.callTurns/' + args.sessionId + '/';
      const callIds = new Set();
      let assistant = 0, user = 0, unparsed = 0;
      for (const key of Object.keys(store)) {
        if (key.startsWith(headPrefix)) callIds.add(key.slice(headPrefix.length));
        if (!key.startsWith(turnPrefix)) continue;
        let chunk;
        try { chunk = JSON.parse(store[key]); } catch (e) { unparsed += 1; continue; }
        if (!Array.isArray(chunk)) { unparsed += 1; continue; }
        for (const turn of chunk) {
          if (turn && turn.speaker === 'assistant') assistant += 1;
          else if (turn && turn.speaker === 'user') user += 1;
        }
      }
      voice = {ok: true, calls: callIds.size, assistant_utterances: assistant,
               user_utterances: user, unparsed_chunks: unparsed};
    } catch (e) {
      voice = {ok: false, reason: 'voice_calls_rejected', detail: String(e && e.message || e)};
    }
  }
"""


def drop_harness_wake_lines(
    messages: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Remove ``BRIDGE_WAKE`` lines from user turns; drop turns left empty.

    Only whole lines that match the wake shape are removed; any other text in the
    same user turn is kept unchanged. Assistant turns are never touched.
    Returns ``(messages, {"wake_lines_dropped", "wake_messages_dropped"})``.
    """
    kept: list[dict[str, Any]] = []
    lines_dropped = 0
    messages_dropped = 0
    for msg in messages:
        if msg.get("role") != "user":
            kept.append(msg)
            continue
        original = str(msg.get("content") or "").split("\n")
        remaining = [ln for ln in original if not _WAKE_LINE.match(ln.strip())]
        removed = len(original) - len(remaining)
        if removed == 0:
            kept.append(msg)
            continue
        lines_dropped += removed
        content = "\n".join(remaining).strip("\n")
        if not content.strip():
            messages_dropped += 1
            continue
        kept.append({**msg, "content": content})
    return kept, {
        "wake_lines_dropped": lines_dropped,
        "wake_messages_dropped": messages_dropped,
    }


def voice_only_turns_missing(fetched: dict[str, Any]) -> int | None:
    """Spoken assistant utterances recorded for the session but absent from the export.

    ``None`` means the voice store could not be read (unknown, not zero). The count
    is an upper bound on voice-only replies: some spoken lines paraphrase a chat row
    that is already exported.
    """
    voice = fetched.get("voice")
    if not isinstance(voice, dict) or not voice.get("ok"):
        return None
    return int(voice.get("assistant_utterances") or 0)
