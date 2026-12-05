"""Shared Cortex temp paths and durable writes for hop transcript JSON."""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

from durable_io.atomic import durable_write_text
from implement_admission.closeout_helpers import (
    cortex_files_root as _closeout_cortex_root,
)

_EXPORT_REL = Path("tmp/cursor-transcripts")
_TORUS_FILES = Path("/mnt/torus/mcp-data/files")
_SESSION_ID_SAFE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_MAILBOX_ID_SAFE = re.compile(r"^[0-9]{1,18}$")
DIALOGUE_ROLES = frozenset({"user", "assistant"})
_MOLTEN_TRANSCRIPT_HEADER = re.compile(r"(?m)^(## (?:User|Assistant))\s*$")
# Cursor's chat-to-markdown writer (workbench.glass.main.js, ``tHk``) emits a tool
# bubble as ``### Tool <Title>`` and, when the call has arguments, a blank line,
# an N-backtick fence (N = longest backtick run in the args + 1, min 3), the raw
# args, the same fence. Thinking bubbles are not written at all. Any other
# ``###`` line belongs to the message body.
_TOOL_SECTION_HEADER = re.compile(r"^### Tool(?: .*)?$")
_FENCE_OPEN = re.compile(r"^(`{3,})$")


def _strip_tool_sections(body: str) -> str:
    """Remove ``### Tool …`` sections from one turn body; keep every other line.

    A header without the blank-line + fence shape drops only the header line, and
    an unterminated fence is treated the same way: dialogue is never swallowed
    to the end of the turn on a malformed tool dump.
    """
    lines = body.split("\n")
    kept: list[str] = []
    idx = 0
    while idx < len(lines):
        if not _TOOL_SECTION_HEADER.match(lines[idx]):
            kept.append(lines[idx])
            idx += 1
            continue
        fence = (
            _FENCE_OPEN.match(lines[idx + 2])
            if idx + 2 < len(lines) and lines[idx + 1] == ""
            else None
        )
        close = idx + 3
        if fence:
            while close < len(lines) and lines[close] != fence.group(1):
                close += 1
        idx = close + 1 if fence and close < len(lines) else idx + 1
    return "\n".join(kept).strip("\n")


def filter_dialogue_role_messages(
    messages: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Keep only messages whose ``role`` is ``user`` or ``assistant``."""
    out: list[dict[str, Any]] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "").strip().lower()
        if role in DIALOGUE_ROLES:
            out.append(msg)
    return out


def messages_from_molten_transcript_markdown(
    transcript: str | None,
) -> list[dict[str, Any]]:
    """Parse Molten ``conversation.transcript`` markdown into dialogue messages.

    Full-session export: ``conversation.open`` rows are a recent window only
    (``hasOlder``). The markdown transcript includes prior turns. Keep only
    ``## User`` / ``## Assistant`` bodies; drop ``### Tool`` sections (see
    ``_strip_tool_sections``) and keep every other body line, including ``###``
    headings, fences, tables and ``---`` rules, then apply the shared role gate.
    """
    text = str(transcript or "")
    if not text.strip():
        return []
    parts = _MOLTEN_TRANSCRIPT_HEADER.split(text)
    out: list[dict[str, Any]] = []
    # parts[0] = preamble; then (header, body) pairs
    idx = 1
    while idx + 1 < len(parts):
        header = parts[idx]
        body = parts[idx + 1]
        idx += 2
        body = _strip_tool_sections(body)
        if not body.strip():
            continue
        role = "user" if "User" in header else "assistant"
        out.append({"role": role, "content": body})
    return filter_dialogue_role_messages(out)


def hop_export_rel() -> Path:
    """Files-root-relative directory that holds hop and legacy transcript exports."""
    return _EXPORT_REL


def cortex_files_root() -> Path:
    """Resolve the Cortex files bind (``cortex://`` MCP reads).

    Honors ``CORTEX_FILES_ROOT``, then the shared torus mount when present,
    then ``implement_admission.closeout_helpers`` defaults.
    """
    raw = os.environ.get("CORTEX_FILES_ROOT", "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    if _TORUS_FILES.is_dir():
        return _TORUS_FILES.resolve()
    return _closeout_cortex_root()


def normalize_session_id(session_id: str) -> str:
    """Return a lowercase UUID string or raise ``ValueError``."""
    sid = str(session_id or "").strip()
    if not _SESSION_ID_SAFE.match(sid):
        raise ValueError(f"invalid_session_id: {session_id!r}")
    return sid.lower()


def normalize_transcript_uuid(raw: str, *, field: str = "transcript_id") -> str:
    """Validate a tab/session UUID for export paths (raises on bad input)."""
    try:
        return normalize_session_id(raw)
    except ValueError as exc:
        raise ValueError(f"{field}_invalid: {raw!r}") from exc


def default_current_transcript_path(session_id: str) -> Path:
    """Alias used by molten and jsonl export scripts."""
    return default_out_path(session_id)


def cortex_uri_for_path(out_path: Path) -> str:
    """Alias used by molten and jsonl export scripts."""
    return cortex_uri_for_out_path(out_path)


def durable_write_transcript_json(text: str, path: Path) -> str:
    """Atomic UTF-8 write under the Cortex bind; return bare sha256 hex."""
    path.parent.mkdir(parents=True, exist_ok=True)
    return durable_write_text(
        path,
        text,
        retain_store_root=cortex_files_root(),
    )


def default_out_path(session_id: str) -> Path:
    """Legacy unprefixed ``…/tmp/cursor-transcripts/current_<session_id>.json``.

    Kept for reading older exports. New hop writes use
    ``default_hop_out_path`` (mailbox-dash-unixtime-dash-suffix).
    """
    sid = normalize_session_id(session_id)
    return cortex_files_root() / _EXPORT_REL / legacy_transcript_basename(sid)


def legacy_transcript_basename(session_id: str) -> str:
    """Existing suffix/filename: ``current_<session_id>.json``."""
    sid = normalize_session_id(session_id)
    return f"current_{sid}.json"


def normalize_mailbox_id(mailbox: str) -> str:
    """Return a digit-only mailbox/house thread id (1–18 digits)."""
    mb = str(mailbox or "").strip()
    if not mb:
        raise ValueError("mailbox_required")
    if not _MAILBOX_ID_SAFE.match(mb):
        raise ValueError(f"mailbox_invalid: {mailbox!r}")
    return mb


def hop_written_at_unix(written_at: int | None = None) -> int:
    """Unix epoch seconds for hop filename ordering (one tab per mailbox)."""
    if written_at is not None:
        return int(written_at)
    return int(time.time())


def hop_transcript_basename(
    mailbox: str,
    session_id: str,
    *,
    written_at: int | None = None,
) -> str:
    """``{mailbox}-{unix_ts}-current_<session_id>.json`` (hop write naming)."""
    mb = normalize_mailbox_id(mailbox)
    suffix = legacy_transcript_basename(session_id)
    ts = hop_written_at_unix(written_at)
    return f"{mb}-{ts}-{suffix}"


def default_hop_out_path(
    mailbox: str,
    session_id: str,
    *,
    written_at: int | None = None,
) -> Path:
    """Hop write path under Cortex temp with mailbox + unix-seconds prefix."""
    return (
        cortex_files_root()
        / _EXPORT_REL
        / hop_transcript_basename(mailbox, session_id, written_at=written_at)
    )


def cortex_uri_for_out_path(out_path: Path) -> str:
    """Map a written path to a ``cortex://`` URI relative to files root."""
    rel = out_path.resolve().relative_to(cortex_files_root())
    return f"cortex://{rel.as_posix()}"


def cortex_uri_for_session(session_id: str) -> str:
    """Default ``cortex://`` URI for a session's *legacy* export file."""
    return cortex_uri_for_out_path(default_out_path(session_id))


def write_transcript_json(
    payload: dict[str, Any],
    out_path: Path | None = None,
    *,
    transcript_id: str | None = None,
    mailbox: str | None = None,
    written_at: int | None = None,
) -> dict[str, Any]:
    """Durable shell-write under Cortex temp; verify bytes and return metadata.

    When ``mailbox`` is set and ``out_path`` is omitted, write
    ``{mailbox}-{unix_ts}-current_<id>.json`` (hop convention; unix seconds).
    Hop paths are created exclusively (no overwrite). Legacy unprefixed
    ``current_<id>.json`` remains the default without mailbox.
    Does not rename existing unprefixed files.
    """
    tid = transcript_id or str(payload.get("transcript_id") or "")
    hop_mailbox: str | None = None
    hop_ts: int | None = None
    if out_path is not None:
        path = out_path
    elif mailbox is not None and str(mailbox).strip():
        hop_mailbox = normalize_mailbox_id(mailbox)
        hop_ts = hop_written_at_unix(written_at)
        path = default_hop_out_path(hop_mailbox, tid, written_at=hop_ts)
    else:
        path = default_out_path(tid)
    if hop_mailbox is not None and path.is_file():
        return {
            "ok": False,
            "reason": "path_exists",
            "path": str(path.resolve()),
            "basename": path.name,
            "path_kind": "shell_write",
        }
    if hop_mailbox is not None:
        meta = payload.setdefault("meta", {})
        if isinstance(meta, dict):
            meta["mailbox"] = hop_mailbox
            meta["written_at_unix"] = hop_ts
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    file_sha256 = durable_write_transcript_json(text, path)
    try:
        uri = cortex_uri_for_out_path(path.resolve())
    except ValueError:
        uri = None
    return {
        "ok": True,
        "path": str(path.resolve()),
        "uri": uri,
        "file_sha256": file_sha256,
        "message_count": int((payload.get("meta") or {}).get("message_count") or 0),
        "path_kind": "shell_write",
        "basename": path.name,
    }


def read_transcript_export(
    session_id: str,
    *,
    out_path: Path | None = None,
) -> dict[str, Any]:
    """Load a previously written export and check meta seal consistency."""
    path = out_path if out_path is not None else default_out_path(session_id)
    if not path.is_file():
        return {"ok": False, "reason": "missing", "path": str(path)}
    raw = path.read_text(encoding="utf-8")
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        return {"ok": False, "reason": "invalid_json", "detail": str(exc)}
    if not isinstance(payload, dict):
        return {"ok": False, "reason": "not_object"}
    messages = payload.get("messages")
    meta = payload.get("meta") or {}
    from continuity_tape.messages import seal_messages_sha256

    if isinstance(messages, list):
        expected = str(meta.get("messages_sha256") or "")
        actual = seal_messages_sha256(messages)
        if expected and expected != actual:
            return {
                "ok": False,
                "reason": "messages_sha256_mismatch",
                "expected": expected,
                "actual": actual,
            }
    try:
        uri = cortex_uri_for_out_path(path.resolve())
    except ValueError:
        uri = None
    return {
        "ok": True,
        "path": str(path.resolve()),
        "uri": uri,
        "message_count": meta.get("message_count"),
        "payload": payload,
    }


def durable_write_transcript_text(text: str, out_path: Path) -> str:
    """Atomically write pre-serialized export JSON; return content sha256."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    return durable_write_text(
        out_path.resolve(),
        text,
        retain_store_root=cortex_files_root(),
    )
