"""Resolve a Cursor tab id from the Molten session index on one desk.

Glass ``state.vscdb`` stores ``glass.agentConversationPanes.<uuid>``. Molten
composers do not write that key, so a pane miss is not evidence the tab is
absent. A wake-capable Molten tab is a ``sessions.session_id`` row in the
search index under that desk's data dir. One matching desk is the host.
Several desks is ambiguous. Other sessions in the same index are not a host.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from pathlib import Path

from bus_watch.cursor_vscdb import parse_vscdb_path_env, vscdb_candidate_bindings

_INDEX_NAME = "molten-search-index.sqlite"


def _index_path_for_vscdb(path: Path) -> Path | None:
    """Map ``<data>/User/globalStorage/state.vscdb`` to that desk's Molten index."""
    if path.name != "state.vscdb":
        return None
    if path.parent.name != "globalStorage" or path.parent.parent.name != "User":
        return None
    return path.parent.parent.parent / "molten" / _INDEX_NAME


def molten_index_bindings() -> list[tuple[Path, str]]:
    """Env overrides first, then indexes derived from the vscdb host bindings."""
    seen: set[str] = set()
    out: list[tuple[Path, str]] = []
    for path, host in parse_vscdb_path_env(os.environ.get("CURSOR_MOLTEN_INDEX_PATHS")):
        key = str(path)
        if key not in seen:
            seen.add(key)
            out.append((path, host))
    for vscdb_path, host in vscdb_candidate_bindings():
        index = _index_path_for_vscdb(vscdb_path)
        if index is None:
            continue
        key = str(index)
        if key not in seen:
            seen.add(key)
            out.append((index, host))
    return out


def _session_present(db_path: Path, transcript_id: str) -> bool:
    # The Molten index is mode 0600 under a desk directory the mcp user can
    # read but not lock. A plain mode=ro open then fails with "unable to
    # open database file". immutable=1 reads the bytes without a sidecar lock.
    uri = f"file:{db_path}?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        row = conn.execute(
            "SELECT 1 FROM sessions WHERE session_id = ? COLLATE NOCASE LIMIT 1",
            (transcript_id,),
        ).fetchone()
    return row is not None


def resolve_gui_host_from_molten_session(
    transcript_id: str,
) -> tuple[str | None, dict[str, str], str | None, str | None, str | None]:
    """Return (host, meta, limitation, basis, inference_reason).

    A miss is ``limitation=None`` so the caller can keep ``pane_absent``.
    ``molten_ambiguous`` means the same session id is on more than one desk.
    """
    found: dict[str, Path] = {}
    for path, host in molten_index_bindings():
        if not path.is_file():
            continue
        try:
            present = _session_present(path, transcript_id)
        except sqlite3.Error:
            continue
        if present:
            found.setdefault(host, path)
    if not found:
        return None, {}, None, None, None
    if len(found) > 1:
        desks = ", ".join(sorted(found))
        return (
            None,
            {},
            "molten_ambiguous",
            None,
            f"session_id on multiple molten desks: {desks}",
        )
    host = next(iter(found))
    return host, {"layout": "molten", "surface": "cursor"}, None, "molten", None


__all__ = [
    "molten_index_bindings",
    "resolve_gui_host_from_molten_session",
]
