"""Fold a per-session BIND spool into one stance record (schema 1)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from scripts.cursor.bind_stance_parse import BindMarker
from scripts.cursor.bind_stance_paths import MAX_ACTIVE_KEYS, MAX_ENTRY_CHARS
from scripts.cursor.bind_stance_spool import read_spool_markers


@dataclass
class _ActiveSlot:
    key: str
    text: str
    as_of_firing: int
    as_of: str
    rev: int


@dataclass
class FoldState:
    """Mutable ledger while replaying spool firings."""

    next_text: str | None = None
    next_in_last_firing: bool = False
    active: dict[str, _ActiveSlot] = field(default_factory=dict)
    retracted: list[dict[str, Any]] = field(default_factory=list)
    superseded_count: int = 0
    truncated: bool = False
    firings_seen: int = 0
    last_firing: int = 0


def _clip(text: str) -> tuple[str, bool]:
    if len(text) <= MAX_ENTRY_CHARS:
        return text, False
    return text[:MAX_ENTRY_CHARS], True


def _evict_oldest_active(state: FoldState) -> None:
    if not state.active:
        return
    victim = min(state.active.values(), key=lambda s: s.as_of_firing)
    del state.active[victim.key]
    state.truncated = True


def apply_marker(
    state: FoldState,
    marker: BindMarker,
    *,
    firing: int,
    at_iso: str,
) -> None:
    """Apply one BIND marker to fold state."""
    if marker.kind == "next":
        text, clipped = _clip(marker.text)
        if clipped:
            state.truncated = True
        state.next_text = text
        return
    if marker.kind == "retract":
        key = marker.key or ""
        reason, clipped = _clip(marker.text)
        if clipped:
            state.truncated = True
        state.active.pop(key, None)
        state.retracted.append(
            {"key": key, "reason": reason, "as_of_firing": firing},
        )
        return
    if marker.kind in {"set", "legacy"}:
        key = marker.key or "_closing"
        text, clipped = _clip(marker.text)
        if clipped:
            state.truncated = True
        prev = state.active.get(key)
        if prev is not None and prev.text != text:
            state.superseded_count += 1
        rev = (prev.rev + 1) if prev else 1
        if key not in state.active and len(state.active) >= MAX_ACTIVE_KEYS:
            _evict_oldest_active(state)
        state.active[key] = _ActiveSlot(
            key=key,
            text=text,
            as_of_firing=firing,
            as_of=at_iso or datetime.now(tz=UTC).isoformat(),
            rev=rev,
        )


def fold_session_spool(session_id: str) -> dict[str, Any] | None:
    """Replay spool firings into one stance dict, or None when spool is empty."""
    entries = read_spool_markers(session_id)
    if not entries:
        return None
    state = FoldState(firings_seen=len(entries))
    state.last_firing = max(f for f, _, _ in entries)
    for firing, at_iso, markers in entries:
        for marker in markers:
            apply_marker(state, marker, firing=firing, at_iso=at_iso)
        if firing == state.last_firing:
            state.next_in_last_firing = any(m.kind == "next" for m in markers)
    binds = sorted(
        state.active.values(),
        key=lambda s: s.as_of_firing,
        reverse=True,
    )
    closed_by = "marker" if state.next_in_last_firing else "hook_only"
    return {
        "kind": "stance",
        "schema": 1,
        "session_id": session_id,
        "written_at": datetime.now(tz=UTC).isoformat(),
        "closed_by": closed_by,
        "firings_seen": state.firings_seen,
        "next": state.next_text,
        "binds": [
            {
                "key": s.key,
                "text": s.text,
                "as_of_firing": s.as_of_firing,
                "as_of": s.as_of,
                "rev": s.rev,
            }
            for s in binds
        ],
        "retracted": list(state.retracted),
        "superseded_count": state.superseded_count,
        "truncated": state.truncated,
    }
