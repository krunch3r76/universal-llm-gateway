"""Molten :8 title-resolved read (transcript fetch, no sidebar select)."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any, Literal

from cursor_bridge.molten_transcript_export import (
    cap_dialogue_messages,
    dialogue_messages_from_fetch,
    fetch_molten_conversation_rows,
)

from interlocutor import idempotency
from interlocutor.molten_list import probe_molten_sidebar_rows_sync
from interlocutor.targets import DisplayCursorWindowTarget, DisplayEightTarget

Coverage = Literal["latest", "from_turn", "full", "meta"]

_WS_COLLAPSE = re.compile(r"\s+")


def normalize_molten_title(title: str) -> str:
    return _WS_COLLAPSE.sub(" ", (title or "").strip())


def resolve_title_to_session(
    rows: list[dict[str, Any]], title: str
) -> dict[str, Any]:
    """Exact title match after whitespace collapse; no DOM interaction."""
    want = normalize_molten_title(title)
    if not want:
        return {"ok": False, "code": "title_required", "reason": "title is required"}
    matches: list[dict[str, str]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        got = normalize_molten_title(str(row.get("title") or ""))
        if got != want:
            continue
        session_id = str(row.get("session_id") or "").strip()
        if session_id:
            matches.append({"title": got, "session_id": session_id})
    if not matches:
        return {"ok": False, "code": "not_found", "reason": f"no tab titled {want!r}"}
    if len(matches) >= 2:
        return {
            "ok": False,
            "code": "ambiguous",
            "reason": f"multiple tabs titled {want!r}",
            "candidates": matches,
        }
    return {"ok": True, "session_id": matches[0]["session_id"], "title": matches[0]["title"]}


def _stamp_messages(
    messages: list[dict[str, Any]], *, source: str, observed_at: str
) -> list[dict[str, Any]]:
    return [
        {
            "role": str(m.get("role") or ""),
            "content": str(m.get("content") or ""),
            "source": source,
            "observed_at": observed_at,
        }
        for m in messages
        if m.get("role") in {"user", "assistant"}
    ]


def _gap_fields(fetched: dict[str, Any], cap_meta: dict[str, Any]) -> dict[str, Any]:
    has_older = bool(fetched.get("hasOlder"))
    capped = bool(cap_meta.get("capped"))
    dropped = int(cap_meta.get("dropped_oldest") or 0)
    transcript_error = fetched.get("transcriptError")
    gap = bool(has_older or capped or dropped > 0 or transcript_error)
    out: dict[str, Any] = {
        "coverage_gap": gap,
        "has_older": has_older,
        "capped": capped,
        "dropped_oldest": dropped,
    }
    if transcript_error:
        out["transcriptError"] = transcript_error
    return out


def _molten_read_from_fetched(
    *,
    session_id: str,
    display: str,
    title: str | None,
    fetched: dict[str, Any],
    coverage: Coverage,
    after_turn: int | None,
    limit: int,
) -> dict[str, Any]:
    dialogue, source = dialogue_messages_from_fetch(fetched)
    dialogue, cap_meta = cap_dialogue_messages(dialogue, max_messages=None)
    gaps = _gap_fields(fetched, cap_meta)
    idempotency.reconcile_after_read(
        session_id=session_id,
        messages=dialogue,
        read_complete=not gaps["coverage_gap"],
    )
    observed_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")

    first_idx = -1
    last_idx = -1
    if coverage == "latest":
        last_user_i = last_asst_i = -1
        for i, msg in enumerate(dialogue):
            if msg.get("role") == "user":
                last_user_i = i
            elif msg.get("role") == "assistant":
                last_asst_i = i
        indices = sorted(i for i in (last_user_i, last_asst_i) if i >= 0)
        slice_msgs = [dialogue[i] for i in indices]
        if indices:
            first_idx, last_idx = indices[0], indices[-1]
        reported_coverage = "latest"
    elif after_turn is not None:
        start = max(0, int(after_turn) + 1)
        end = start + max(1, int(limit))
        slice_msgs = dialogue[start:end]
        if slice_msgs:
            first_idx, last_idx = start, end - 1
        reported_coverage = "from_turn" if coverage == "from_turn" else coverage
    else:
        if coverage == "from_turn":
            slice_msgs = dialogue[: max(1, int(limit))]
            if slice_msgs:
                first_idx, last_idx = 0, len(slice_msgs) - 1
        else:
            slice_msgs = list(dialogue)
            if slice_msgs:
                first_idx, last_idx = 0, len(dialogue) - 1
        reported_coverage = coverage

    if gaps["coverage_gap"] and reported_coverage == "full":
        reported_coverage = "partial"

    total = len(dialogue)

    out: dict[str, Any] = {
        "ok": True,
        "adapter": "molten_cursor",
        "display": display,
        "session_id": session_id,
        "coverage": reported_coverage,
        "source": source,
        "observed_at": observed_at,
        "messages": _stamp_messages(slice_msgs, source=source, observed_at=observed_at),
        "covered_range": {
            "from_index": first_idx,
            "to_index": last_idx,
            "dialogue_total": total,
        },
        "dialogue_total": total,
        **gaps,
    }
    if title:
        out["title"] = title
    return out


def read_molten_cursor_by_agent_id_sync(
    target: DisplayEightTarget,
    *,
    coverage: Coverage = "latest",
    after_turn: int | None = None,
    limit: int = 10,
) -> dict[str, Any]:
    """Read Molten transcript for ``display:8/<session_id>/cursor`` (no sidebar select)."""
    agent_id = str(target.agent_id or "").strip()
    if coverage == "meta":
        return {
            "ok": False,
            "code": "capability_unsupported",
            "reason": "molten cursor read does not support coverage=meta",
            "display": target.display,
            "adapter": "molten_cursor",
        }

    probe = probe_molten_sidebar_rows_sync(gui_host=":8")
    if probe.get("ok") is not True:
        code = str(probe.get("code") or probe.get("reason") or "probe_failed")
        return {
            "ok": False,
            "code": code,
            "reason": str(probe.get("reason") or code),
            "display": target.display,
            "adapter": "molten_cursor",
        }

    rows = list(probe.get("rows") or [])
    present = any(
        isinstance(row, dict)
        and str(row.get("session_id") or "").strip() == agent_id
        for row in rows
    )
    if not present:
        return {
            "ok": False,
            "code": "target_absent",
            "reason": f"session_id {agent_id!r} not in Molten sidebar",
            "display": target.display,
            "adapter": "molten_cursor",
        }

    fetched = fetch_molten_conversation_rows(agent_id, gui_host=":8")
    if not isinstance(fetched, dict) or fetched.get("ok") is False:
        return {
            "ok": False,
            "code": "fetch_failed",
            "reason": str((fetched or {}).get("reason") or "fetch_failed"),
            "session_id": agent_id,
            "display": target.display,
            "adapter": "molten_cursor",
        }

    return _molten_read_from_fetched(
        session_id=agent_id,
        display=target.display,
        title=None,
        fetched=fetched,
        coverage=coverage,
        after_turn=after_turn,
        limit=limit,
    )


def read_molten_cursor_sync(
    target: DisplayCursorWindowTarget,
    *,
    title: str | None,
    coverage: Coverage = "latest",
    after_turn: int | None = None,
    limit: int = 10,
) -> dict[str, Any]:
    title_s = normalize_molten_title(title or "")
    if not title_s:
        return {
            "ok": False,
            "code": "title_required",
            "reason": "read on display:8/cursor requires title",
            "display": target.display,
        }
    if coverage == "meta":
        return {
            "ok": False,
            "code": "capability_unsupported",
            "reason": "molten cursor read does not support coverage=meta",
            "display": target.display,
        }

    probe = probe_molten_sidebar_rows_sync(gui_host=":8")
    rows = list(probe.get("rows") or []) if probe.get("ok") else []
    resolved = resolve_title_to_session(rows, title_s)
    if resolved.get("ok") is not True:
        return {**resolved, "display": target.display, "adapter": "molten_cursor"}

    session_id = str(resolved["session_id"])
    fetched = fetch_molten_conversation_rows(session_id, gui_host=":8")
    if not isinstance(fetched, dict) or fetched.get("ok") is False:
        return {
            "ok": False,
            "code": "fetch_failed",
            "reason": str((fetched or {}).get("reason") or "fetch_failed"),
            "session_id": session_id,
            "display": target.display,
            "adapter": "molten_cursor",
        }

    shaped = _molten_read_from_fetched(
        session_id=session_id,
        display=target.display,
        title=str(resolved.get("title") or ""),
        fetched=fetched,
        coverage=coverage,
        after_turn=after_turn,
        limit=limit,
    )
    return shaped


__all__ = [
    "normalize_molten_title",
    "read_molten_cursor_by_agent_id_sync",
    "read_molten_cursor_sync",
    "resolve_title_to_session",
]
