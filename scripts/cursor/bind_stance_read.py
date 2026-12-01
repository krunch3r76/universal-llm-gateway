"""Read / write folded BIND stance records (every-turn fold + sessionEnd backup)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from scripts.cursor.bind_stance_fold import fold_session_spool
from scripts.cursor.bind_stance_paths import ensure_layout, record_path


def _comparable(record: dict[str, Any]) -> dict[str, Any]:
    """Record body for idempotent writes (ignore ``written_at`` churn)."""
    return {k: v for k, v in record.items() if k != "written_at"}


def write_stance_record(session_id: str, record: dict[str, Any]) -> Path:
    """Atomically persist a folded stance JSON; skip when only ``written_at`` differs."""
    ensure_layout()
    path = record_path(session_id)
    if path.is_file():
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            existing = None
        if isinstance(existing, dict) and _comparable(existing) == _comparable(record):
            return path
    payload = json.dumps(record, indent=2, sort_keys=True) + "\n"
    # Same-dir tmp + replace so readers never see a truncated JSON body.
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
    return path


def read_stance(session_id: str) -> dict[str, Any] | None:
    """Return the on-disk stance record, folding spool first when no record exists."""
    path = record_path(session_id)
    if path.is_file():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return None
    folded = fold_session_spool(session_id)
    if folded is None:
        return None
    return folded


def fold_and_persist(session_id: str) -> dict[str, Any] | None:
    """Fold spool to a stance record and write it; return the record or None."""
    record = fold_session_spool(session_id)
    if record is None:
        return None
    write_stance_record(session_id, record)
    return record
