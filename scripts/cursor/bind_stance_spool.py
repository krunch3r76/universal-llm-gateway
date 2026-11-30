"""Append-after-response spool I/O for BIND stance capture (Shape C delivery i)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from scripts.cursor.bind_stance_parse import BindMarker
from scripts.cursor.bind_stance_paths import ensure_layout, spool_path


def _marker_to_dict(marker: BindMarker) -> dict[str, Any]:
    return {"kind": marker.kind, "key": marker.key, "text": marker.text}


def _dict_to_marker(raw: dict[str, Any]) -> BindMarker | None:
    kind = raw.get("kind")
    if kind not in {"set", "retract", "next", "legacy"}:
        return None
    return BindMarker(
        kind=kind,
        key=raw.get("key"),
        text=str(raw.get("text") or ""),
    )


def append_spool_firing(
    session_id: str,
    markers: list[BindMarker],
    *,
    at: datetime | None = None,
) -> int:
    """Append one afterAgentResponse firing to the session spool; return firing number."""
    if not markers:
        return 0
    ensure_layout()
    path = spool_path(session_id)
    firing = _count_spool_lines(path) + 1
    stamp = (at or datetime.now(tz=UTC)).isoformat()
    row = {
        "firing": firing,
        "at": stamp,
        "markers": [_marker_to_dict(m) for m in markers],
    }
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, separators=(",", ":")) + "\n")
    return firing


def read_spool(session_id: str) -> list[dict[str, Any]]:
    """Load all spool rows for ``session_id`` in append order."""
    path = spool_path(session_id)
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return rows


def read_spool_markers(session_id: str) -> list[tuple[int, str, list[BindMarker]]]:
    """Return (firing, at_iso, markers) tuples from the spool."""
    out: list[tuple[int, str, list[BindMarker]]] = []
    for row in read_spool(session_id):
        firing = int(row.get("firing") or 0)
        at = str(row.get("at") or "")
        markers: list[BindMarker] = []
        for raw in row.get("markers") or []:
            if not isinstance(raw, dict):
                continue
            m = _dict_to_marker(raw)
            if m is not None:
                markers.append(m)
        if firing and markers:
            out.append((firing, at, markers))
    return out


def _count_spool_lines(path: Path) -> int:
    if not path.is_file():
        return 0
    return sum(1 for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip())
