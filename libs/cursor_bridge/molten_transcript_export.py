"""Export a Molten Agents session transcript to Cortex temp JSON.

Default path is a shell write under ``cortex://tmp/cursor-transcripts/``
(``CORTEX_FILES_ROOT`` / torus mcp-data bind). The GUI ``pickChatExport`` /
Save As explorer route is retained only as an explicit fallback and must not
block the hop/desk export default.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from continuity_tape.messages import seal_messages_sha256

from cursor_bridge.cortex_transcript_temp import (
    cortex_files_root,
    filter_dialogue_role_messages,
    messages_from_molten_transcript_markdown,
    normalize_mailbox_id,
    normalize_session_id,
    write_transcript_json,
)
from cursor_bridge.cursor_agents_hop import (
    _eval_await,
    cursor_debug_url_for_gui_host,
    list_pages,
    pick_chat_page,
)
from cursor_bridge.molten_voice_wake import (
    VOICE_SUMMARY_JS,
    drop_harness_wake_lines,
    voice_only_turns_missing,
)

# Bound full-session exports so hop chains cannot grow without limit.
# Keep the newest dialogue messages; drop the oldest when over cap.
DEFAULT_MAX_DIALOGUE_MESSAGES = 80


def _row_to_message(row: dict[str, Any]) -> dict[str, Any] | None:
    kind = str(row.get("kind") or "").strip().lower()
    text = str(row.get("text") or "")
    mid = row.get("messageId") or row.get("message_id") or row.get("id")
    if kind == "user":
        msg: dict[str, Any] = {"role": "user", "content": text}
        if mid is not None:
            msg["message_id"] = str(mid)
        return msg
    if kind == "assistant":
        msg = {"role": "assistant", "content": text}
        if mid is not None:
            msg["message_id"] = str(mid)
        return msg
    return None


def messages_from_conversation_rows(rows: list[Any]) -> list[dict[str, Any]]:
    """Keep user/assistant rows only (dialogue-shaped Molten export)."""
    out: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        msg = _row_to_message(row)
        if msg is not None:
            out.append(msg)
    return filter_dialogue_role_messages(out)


def kind_counts_from_rows(rows: list[Any]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        kind = str(row.get("kind") or "unknown").strip().lower() or "unknown"
        counts[kind] = counts.get(kind, 0) + 1
    return counts


def redact_conversation_fetch_payload(payload: Any) -> dict[str, Any]:
    """Strip row bodies / full transcript text from CDP payloads for CLI/errors."""
    if not isinstance(payload, dict):
        return {}
    out: dict[str, Any] = {}
    for key, value in payload.items():
        if key in ("rows", "transcript"):
            continue
        if key in ("detail", "fallback_of") and isinstance(value, dict):
            out[key] = redact_conversation_fetch_payload(value)
        else:
            out[key] = value
    rows = payload.get("rows")
    if isinstance(rows, list):
        out["row_count"] = int(payload.get("rowCount") or len(rows))
        out["kind_counts"] = kind_counts_from_rows(rows)
    elif "rowCount" in payload and "row_count" not in out:
        out["row_count"] = payload["rowCount"]
    transcript = payload.get("transcript")
    if isinstance(transcript, str) and transcript:
        out["transcript_chars"] = len(transcript)
    return out


def dialogue_export_from_fetch(
    fetched: dict[str, Any],
) -> tuple[list[dict[str, Any]], str, dict[str, int]]:
    """Prefer full-session transcript markdown over the recent open-row window.

    Harness ``BRIDGE_WAKE`` lines are dropped from user turns on both sources
    before they are compared. Returns ``(messages, source, wake_stats)`` where
    source is ``molten.conversation.transcript`` or ``molten.conversation.open``.
    """
    from_transcript, transcript_wake = drop_harness_wake_lines(
        messages_from_molten_transcript_markdown(
            fetched.get("transcript")
            if isinstance(fetched.get("transcript"), str)
            else ""
        )
    )
    from_rows, rows_wake = drop_harness_wake_lines(
        messages_from_conversation_rows(list(fetched.get("rows") or []))
    )
    # Full markdown includes prior turns scrolled out of the open window.
    if len(from_transcript) >= len(from_rows) and from_transcript:
        return from_transcript, "molten.conversation.transcript", transcript_wake
    if from_rows:
        return from_rows, "molten.conversation.open", rows_wake
    return from_transcript, "molten.conversation.transcript", transcript_wake


def dialogue_messages_from_fetch(fetched: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
    """``dialogue_export_from_fetch`` without the wake stats (read/steer callers)."""
    messages, source, _wake = dialogue_export_from_fetch(fetched)
    return messages, source


def cap_dialogue_messages(
    messages: list[dict[str, Any]],
    max_messages: int | None = DEFAULT_MAX_DIALOGUE_MESSAGES,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Keep the newest ``max_messages`` dialogue turns; drop older ones.

    ``max_messages is None`` or ``<= 0`` means uncapped. Returns
    ``(capped_messages, cap_meta)``.
    """
    total = len(messages)
    meta: dict[str, Any] = {
        "dialogue_total": total,
        "max_dialogue_messages": max_messages,
        "capped": False,
        "dropped_oldest": 0,
    }
    if max_messages is None or int(max_messages) <= 0 or total <= int(max_messages):
        return list(messages), meta
    limit = int(max_messages)
    dropped = total - limit
    meta["capped"] = True
    meta["dropped_oldest"] = dropped
    return list(messages[-limit:]), meta


def redact_export_result_for_cli(result: dict[str, Any]) -> dict[str, Any]:
    """Remove non-dialogue row text from export CLI / error surfaces."""
    if not isinstance(result, dict):
        return {}
    out = dict(result)
    for key in ("detail", "fallback_of"):
        if key in out:
            nested = out[key]
            if isinstance(nested, dict):
                out[key] = redact_conversation_fetch_payload(nested)
    return out


def build_export_payload(
    session_id: str,
    messages: list[dict[str, Any]],
    *,
    source: str,
    gui_host: str | None = None,
    voice_only_turns_missing: int | None = None,
) -> dict[str, Any]:
    """Build the continuity-style wrapper written to Cortex temp.

    ``voice_only_turns_missing`` is the top-level count of spoken-only assistant
    replies known to be absent from ``messages`` (``None`` = voice store unread).
    """
    observed = datetime.now(UTC).isoformat()
    return {
        "transcript_id": session_id,
        "jsonl_path": None,
        "voice_only_turns_missing": voice_only_turns_missing,
        "meta": {
            "surface": "molten",
            "tools": "none",
            "tools_available": False,
            "extras": False,
            "turn_count": sum(1 for m in messages if m.get("role") == "user"),
            "message_count": len(messages),
            "truncated": False,
            "messages_sha256": seal_messages_sha256(messages),
            "transcript_id": session_id,
            "session_id": session_id,
            "chat_url": None,
            "observed_at": observed,
            "source": source,
            "gui_host": gui_host,
            "path_kind": "shell_write",
        },
        "messages": messages,
    }


def write_export_json(
    payload: dict[str, Any],
    out_path: Path | None = None,
    *,
    mailbox: str | None = None,
    written_at: int | None = None,
) -> dict[str, Any]:
    """Shell-write payload under Cortex temp; return path and ``cortex://`` URI.

    Hop writes pass ``mailbox`` so the basename is
    ``{mailbox}-{unix_ts}-current_<session_id>.json``.
    """
    written = write_transcript_json(
        payload,
        out_path=out_path,
        transcript_id=str(payload.get("transcript_id") or ""),
        mailbox=mailbox,
        written_at=written_at,
    )
    written["written_sha256"] = written.get("file_sha256")
    written["cortex_files_root"] = str(cortex_files_root())
    return written


_FETCH_ROWS_JS = r"""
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
  if (!bridges.conversation || typeof bridges.conversation.open !== 'function') {
    return {ok: false, reason: 'no_conversation_open'};
  }
  const viewId = crypto.randomUUID();
  let opened;
  try {
    opened = await bridges.conversation.open({
      viewId,
      sessionId: args.sessionId,
    });
  } catch (e) {
    return {ok: false, reason: 'conversation_open_rejected', detail: String(e && e.message || e)};
  }
  const rows = (opened && opened.rows) || [];
  /*VOICE*/
  // open() rows are a recent window (hasOlder=true hides prior turns).
  // conversation.transcript returns the full session markdown (house-visible history).
  let transcript = '';
  let transcriptError = null;
  if (typeof bridges.conversation.transcript === 'function') {
    try {
      const tr = await bridges.conversation.transcript({sessionId: args.sessionId});
      transcript = (typeof tr === 'string') ? tr : String((tr && tr.text) || '');
    } catch (e) {
      transcriptError = String(e && e.message || e);
    }
  }
  return {
    ok: true,
    rowCount: rows.length,
    hasOlder: !!(opened && opened.hasOlder),
    hasNewer: !!(opened && opened.hasNewer),
    parentId: (opened && opened.parentId) || null,
    transcript,
    transcriptChars: transcript.length,
    transcriptError,
    voice,
    rows: rows.map((r) => {
      const base = {
        kind: r && r.kind,
        text: String((r && r.text) || ''),
        status: r && r.status,
      };
      const mid = (r && (r.messageId != null ? r.messageId : r.id));
      if (mid != null) base.id = mid;
      return base;
    }),
  };
})()
""".replace("/*VOICE*/", VOICE_SUMMARY_JS)


_EXPLORER_FALLBACK_JS = r"""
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
  const bridges = accessor();
  if (!bridges.transfer || typeof bridges.transfer.pickChatExport !== 'function') {
    return {ok: false, reason: 'no_pick_chat_export'};
  }
  // Opens the Save As explorer — last-resort only; do not await exportChat.
  try {
    const picked = await bridges.transfer.pickChatExport({sessionId: args.sessionId});
    return {ok: true, path_kind: 'explorer_fallback', picked};
  } catch (e) {
    return {ok: false, reason: 'pick_chat_export_rejected', detail: String(e && e.message || e)};
  }
})()
"""


async def _eval_on_gui(gui_host: str | None, expression: str, timeout_s: float) -> Any:
    origin = cursor_debug_url_for_gui_host(gui_host)
    pages = list_pages(origin, timeout_s=min(timeout_s, 5.0))
    page = pick_chat_page(pages)
    if page is None:
        return {"ok": False, "reason": "no_page", "pages": len(pages)}
    ws_url = page["web_socket_debugger_url"]
    import websockets

    async with websockets.connect(ws_url, max_size=4_000_000) as ws:
        return await _eval_await(ws, 1, expression, timeout_s)


def fetch_molten_conversation_rows(
    session_id: str,
    *,
    gui_host: str | None = "orion-node",
    timeout_s: float = 20.0,
) -> dict[str, Any]:
    """Pull ``conversation.open`` rows for ``session_id`` via Molten CDP."""
    expr = _FETCH_ROWS_JS % json.dumps({"sessionId": session_id})
    return asyncio.run(_eval_on_gui(gui_host, expr, timeout_s))


def explorer_export_fallback(
    session_id: str,
    *,
    gui_host: str | None = "orion-node",
    timeout_s: float = 8.0,
) -> dict[str, Any]:
    """Last resort: open Molten Save As via ``pickChatExport`` (may hang on UI)."""
    expr = _EXPLORER_FALLBACK_JS % json.dumps({"sessionId": session_id})
    return asyncio.run(_eval_on_gui(gui_host, expr, timeout_s))


def export_molten_transcript(
    session_id: str,
    *,
    gui_host: str | None = "orion-node",
    out_path: Path | None = None,
    allow_explorer_fallback: bool = False,
    timeout_s: float = 20.0,
    max_messages: int | None = DEFAULT_MAX_DIALOGUE_MESSAGES,
    mailbox: str | None = None,
    written_at: int | None = None,
) -> dict[str, Any]:
    """Export Molten dialogue to Cortex temp JSON (shell-write default).

    ``allow_explorer_fallback`` opens the GUI Save As picker only when the
    CDP row fetch fails. Prefer leaving it false for hop/desk automation.

    ``max_messages`` caps dialogue turns (newest kept). Default
    ``DEFAULT_MAX_DIALOGUE_MESSAGES``; pass ``None``/``0`` for uncapped.

    Hop write path: pass ``mailbox`` (house/mailbox thread id). Basename becomes
    ``{mailbox}-{unix_ts}-current_<session_id>.json``. Omit mailbox
    only for non-hop callers that still want the legacy unprefixed name.
    """
    raw = str(session_id or "").strip()
    try:
        sid = normalize_session_id(raw)
    except ValueError:
        return {
            "ok": False,
            "session_id": raw,
            "reason": "session_id_invalid",
            "path_kind": "shell_write",
        }
    mb: str | None = None
    if mailbox is not None and str(mailbox).strip():
        try:
            mb = normalize_mailbox_id(str(mailbox).strip())
        except ValueError:
            return {
                "ok": False,
                "session_id": sid,
                "reason": "mailbox_invalid",
                "path_kind": "shell_write",
            }
    fetched = fetch_molten_conversation_rows(
        sid, gui_host=gui_host, timeout_s=timeout_s
    )
    if not isinstance(fetched, dict) or not fetched.get("ok"):
        if allow_explorer_fallback:
            fb = explorer_export_fallback(sid, gui_host=gui_host, timeout_s=min(timeout_s, 8.0))
            fb.setdefault("session_id", sid)
            fb["fallback_of"] = redact_conversation_fetch_payload(fetched)
            return fb
        return {
            "ok": False,
            "session_id": sid,
            "reason": (fetched or {}).get("reason") if isinstance(fetched, dict) else "bad_fetch",
            "detail": redact_conversation_fetch_payload(fetched),
            "path_kind": "shell_write",
        }

    messages, source, wake_stats = dialogue_export_from_fetch(fetched)
    if not messages:
        rows = list(fetched.get("rows") or [])
        return {
            "ok": False,
            "session_id": sid,
            "reason": "no_dialogue_messages",
            "row_count": fetched.get("rowCount"),
            "path_kind": "shell_write",
            "detail": redact_conversation_fetch_payload(fetched),
            "kind_counts": kind_counts_from_rows(rows),
        }
    messages, cap_meta = cap_dialogue_messages(messages, max_messages=max_messages)
    payload = build_export_payload(
        sid,
        messages,
        source=source,
        gui_host=gui_host,
        voice_only_turns_missing=voice_only_turns_missing(fetched),
    )
    meta = payload.setdefault("meta", {})
    if isinstance(meta, dict):
        meta["window_row_count"] = fetched.get("rowCount")
        meta["has_older"] = bool(fetched.get("hasOlder"))
        meta["message_source"] = source
        meta.update(cap_meta)
        meta.update(wake_stats)
        voice = fetched.get("voice")
        meta["voice_source"] = voice if isinstance(voice, dict) else None
        if mb:
            meta["mailbox"] = mb
    written = write_export_json(
        payload,
        out_path=out_path,
        mailbox=mb,
        written_at=written_at,
    )
    if not written.get("ok"):
        written.setdefault("session_id", sid)
        written.setdefault("path_kind", "shell_write")
        return written
    written["session_id"] = sid
    written["row_count"] = fetched.get("rowCount")
    written["message_count"] = len(messages)
    written["message_source"] = source
    written["capped"] = bool(cap_meta.get("capped"))
    written["dialogue_total"] = cap_meta.get("dialogue_total")
    written.update(wake_stats)
    written["voice_only_turns_missing"] = payload["voice_only_turns_missing"]
    written["gui_host"] = gui_host
    if mb:
        written["mailbox"] = mb
    return written
