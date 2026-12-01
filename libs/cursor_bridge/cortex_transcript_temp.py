"""Shared Cortex temp paths and durable writes for hop transcript JSON."""

from __future__ import annotations

import json
import os
import re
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
DIALOGUE_ROLES = frozenset({"user", "assistant"})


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
    """``…/tmp/cursor-transcripts/current_<session_id>.json`` under files root."""
    sid = normalize_session_id(session_id)
    return cortex_files_root() / _EXPORT_REL / f"current_{sid}.json"


def cortex_uri_for_out_path(out_path: Path) -> str:
    """Map a written path to a ``cortex://`` URI relative to files root."""
    rel = out_path.resolve().relative_to(cortex_files_root())
    return f"cortex://{rel.as_posix()}"


def cortex_uri_for_session(session_id: str) -> str:
    """Default ``cortex://`` URI for a session's current export file."""
    return cortex_uri_for_out_path(default_out_path(session_id))


def write_transcript_json(
    payload: dict[str, Any],
    out_path: Path | None = None,
    *,
    transcript_id: str | None = None,
) -> dict[str, Any]:
    """Durable shell-write under Cortex temp; verify bytes and return metadata."""
    tid = transcript_id or str(payload.get("transcript_id") or "")
    path = out_path if out_path is not None else default_out_path(tid)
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
