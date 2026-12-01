#!/usr/bin/env python3
"""Cursor hook entry for BIND stance capture (Shape C).

Primary fold runs inside ``afterAgentResponse`` right after spool append.
``stop`` is optional catch-up; ``sessionEnd`` remains a backup fold.
``afterAgentResponse`` reads only the ``text`` field (never ``transcript_path``).
Malformed or empty hook JSON exits 0 without mutation. Empty stdout always
(no ``followup_message``). Fail-open: every handler returns 0.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

# Hook wrappers may exec this file with sys.path[0]=scripts/cursor; ensure repo root.
_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts.cursor.bind_stance_parse import extract_bind_markers
from scripts.cursor.bind_stance_read import fold_and_persist
from scripts.cursor.bind_stance_spool import append_spool_firing


def _session_id(payload: dict[str, Any]) -> str:
    return str(payload.get("conversation_id") or payload.get("session_id") or "")


def _fold_catch_up(session_id: str) -> None:
    """Fold spool → record; swallow all errors (fail-open)."""
    try:
        fold_and_persist(session_id)
    except Exception:
        return


def handle_after_agent_response(payload: dict[str, Any]) -> int:
    """Append BIND markers, then fold-persist (primary every-turn path)."""
    session_id = _session_id(payload)
    if not session_id:
        return 0
    text = payload.get("text")
    if not isinstance(text, str) or not text.strip():
        return 0
    markers = extract_bind_markers(text)
    if not markers:
        return 0
    try:
        append_spool_firing(session_id, markers)
    except Exception:
        return 0
    # Fold after append so persist does not race a later stop/sessionEnd.
    _fold_catch_up(session_id)
    return 0


def handle_session_end(payload: dict[str, Any]) -> int:
    """Backup fold when the composer session ends."""
    session_id = _session_id(payload)
    if not session_id:
        return 0
    _fold_catch_up(session_id)
    return 0


def handle_stop(payload: dict[str, Any]) -> int:
    """Optional catch-up fold on every stop (blind to status / loop_count)."""
    session_id = _session_id(payload)
    if not session_id:
        return 0
    _fold_catch_up(session_id)
    return 0


def handle_event(event: str, payload: dict[str, Any]) -> int:
    """Dispatch one hook event; unknown events are no-ops."""
    if event == "afterAgentResponse":
        return handle_after_agent_response(payload)
    if event == "sessionEnd":
        return handle_session_end(payload)
    if event == "stop":
        return handle_stop(payload)
    return 0


def _load_payload(stdin: Any = None) -> dict[str, Any] | None:
    stream = stdin if stdin is not None else sys.stdin
    raw = stream.read()
    if not raw.strip():
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    return data


def main(argv: list[str] | None = None) -> int:
    """Parse ``--event``, load hook JSON from stdin, and run the BIND stance handler."""
    parser = argparse.ArgumentParser(description="BIND stance Cursor hooks")
    parser.add_argument("--event", required=True)
    args = parser.parse_args(argv)
    payload = _load_payload()
    if payload is None:
        return 0
    # Fail-open wrapper: never let an unexpected raise become a non-zero exit.
    try:
        return handle_event(args.event, payload)
    except Exception:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
