"""List and resolve the newest hop transcript export for a mailbox thread."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

from cursor_bridge.cortex_transcript_temp import (
    hop_export_rel,
    normalize_mailbox_id,
)
from implement_admission.closeout_helpers import cortex_files_root

_HOP_NAME = re.compile(
    r"(?P<mailbox>[0-9]{1,18})-(?P<ts>[0-9]+)-current_"
    r"(?P<session>[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.json"
)


@dataclass(frozen=True, slots=True)
class HopExport:
    """One hop-named export under ``tmp/cursor-transcripts`` (filename-derived)."""

    path: Path
    rel: str
    uri: str
    mailbox: str
    ts: int
    session: str


class HopExportTieError(Exception):
    """Two or more exports share the newest timestamp for one mailbox."""

    def __init__(self, ts: int, sessions: tuple[str, ...]) -> None:
        self.ts = ts
        self.sessions = sessions
        super().__init__(f"hop_export_tie: ts={ts} sessions={sessions!r}")


class HopExportMailboxError(Exception):
    """The newest export body does not name the requested mailbox."""

    def __init__(
        self,
        export: HopExport,
        reason: str,
        found: str | None,
    ) -> None:
        self.export = export
        self.reason = reason
        self.found = found
        super().__init__(
            f"hop_export_mailbox_{reason}: mailbox export at {export.rel!r}"
        )


class HopExportsDirMissingError(Exception):
    """The hop export directory is not present under the Cortex files root."""

    def __init__(self, rel: str) -> None:
        self.rel = rel
        super().__init__(f"hop_exports_dir_missing: {rel!r}")


def list_hop_exports(mailbox: str) -> list[HopExport]:
    """Return hop exports for ``mailbox``, ordered by ``(ts, session)`` ascending.

    Validates ``mailbox`` before any filesystem access. Opens no file bodies.
    """
    mb = normalize_mailbox_id(mailbox)
    root = cortex_files_root()
    directory = root / hop_export_rel()
    if not directory.is_dir():
        raise HopExportsDirMissingError(hop_export_rel().as_posix())
    rel_base = hop_export_rel()
    rows: list[HopExport] = []
    with os.scandir(directory) as it:
        for entry in it:
            if not entry.is_file(follow_symlinks=False):
                continue
            match = _HOP_NAME.fullmatch(entry.name)
            if match is None or match["mailbox"] != mb:
                continue
            ts = int(match["ts"])
            rel = (rel_base / entry.name).as_posix()
            rows.append(
                HopExport(
                    path=directory / entry.name,
                    rel=rel,
                    uri=f"cortex://{rel}",
                    mailbox=mb,
                    ts=ts,
                    session=match["session"],
                )
            )
    rows.sort(key=lambda r: (r.ts, r.session))
    return rows


def latest_hop_export(mailbox: str) -> HopExport | None:
    """Return the newest hop export after validating ``meta.mailbox`` in its body."""
    rows = list_hop_exports(mailbox)
    if not rows:
        return None
    mb = normalize_mailbox_id(mailbox)
    max_ts = max(r.ts for r in rows)
    at_max = [r for r in rows if r.ts == max_ts]
    if len(at_max) > 1:
        sessions = tuple(sorted(r.session for r in at_max))
        raise HopExportTieError(max_ts, sessions)
    row = at_max[0]
    try:
        raw = row.path.read_text(encoding="utf-8")
        payload = json.loads(raw)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        raise HopExportMailboxError(row, "unreadable", None) from None
    if not isinstance(payload, dict):
        raise HopExportMailboxError(row, "unreadable", None)
    meta = payload.get("meta")
    if not isinstance(meta, dict):
        raise HopExportMailboxError(row, "missing", None)
    found = meta.get("mailbox")
    if not isinstance(found, str):
        raise HopExportMailboxError(row, "missing", None)
    if found != mb:
        raise HopExportMailboxError(row, "mismatch", found)
    return row