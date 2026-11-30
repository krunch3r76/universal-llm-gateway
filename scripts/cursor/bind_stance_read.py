"""Read folded BIND stance records written at session end."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from scripts.cursor.bind_stance_fold import fold_session_spool
from scripts.cursor.bind_stance_paths import ensure_layout, record_path


def write_stance_record(session_id: str, record: dict[str, Any]) -> Path:
    """Persist a folded stance JSON for ``session_id``; return the file path."""
    ensure_layout()
    path = record_path(session_id)
    path.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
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
