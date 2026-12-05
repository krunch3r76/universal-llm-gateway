"""Harness wake-line filtering for Molten transcript export.

The bridge pastes ``BRIDGE_WAKE thread=… turn=… …`` into the composer and Molten
records it as a user turn. It is harness traffic, not dialogue, so the export
drops it. Spoken-only (voice) replies are not extracted: the export is
user/assistant chat turns only.
"""

from __future__ import annotations

import re
from typing import Any

_WAKE_LINE = re.compile(r"^BRIDGE_WAKE\s+thread=\S+\s+turn=\S+(?:\s+\w+=\S+)*$")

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
