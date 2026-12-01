"""Filesystem layout for BIND stance spool and folded records under DATA_DIR.

Cursor ``afterAgentResponse`` appends per-session spool lines and folds them
into one stance JSON per session (primary path). ``stop`` / ``sessionEnd``
are catch-up / backup folds. Paths stay outside the seat-write ledger DB.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

# Consult guess (Kaywan 2026-11-30 bind consult): cap active bind slots.
MAX_ACTIVE_KEYS = 24
# Consult guess: max characters stored per bind text or reason field.
MAX_ENTRY_CHARS = 300

_DATA_DIR_ENV = "DATA_DIR"
_SPOOL_DIRNAME = "bind-stance-spool"
_RECORDS_DIRNAME = "bind-stance-records"
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


def data_dir() -> Path:
    """Return the gateway data root (``DATA_DIR`` or ``~/.gateway``)."""
    raw = os.environ.get(_DATA_DIR_ENV, "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".gateway"


def spool_dir() -> Path:
    """Directory holding one JSONL spool file per Cursor session id."""
    return data_dir() / _SPOOL_DIRNAME


def records_dir() -> Path:
    """Directory holding one folded stance JSON per session id."""
    return data_dir() / _RECORDS_DIRNAME


def spool_path(session_id: str) -> Path:
    """Resolve the spool file path for ``session_id``; raises on unsafe ids."""
    if not _SESSION_ID_RE.fullmatch(session_id):
        raise ValueError(f"invalid session_id for spool: {session_id!r}")
    return spool_dir() / f"{session_id}.jsonl"


def record_path(session_id: str) -> Path:
    """Resolve the folded stance record path for ``session_id``."""
    if not _SESSION_ID_RE.fullmatch(session_id):
        raise ValueError(f"invalid session_id for record: {session_id!r}")
    return records_dir() / f"{session_id}.json"


def ensure_layout() -> None:
    """Create spool and record directories if missing (idempotent)."""
    spool_dir().mkdir(parents=True, exist_ok=True)
    records_dir().mkdir(parents=True, exist_ok=True)
