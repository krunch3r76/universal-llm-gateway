"""Diagnostic read of which model the host routed for one Cursor tab turn.

Nothing may require or gate on ``probe_routed_turn`` results (Kaywan, 2026-12-05).
Effort, fast, and turn selection by send time are not offered yet. Opens no database
and makes no network calls; only reads the agent-host ``daemon.log`` tail.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Final

from cursor_bridge.molten_applied_settings import (
    _default_agent_host_daemon_root,
    _read_log_tail,
    _routing_lines_in_tail,
)

_VERB: Final[str] = "molten-tab-probe-v1"
_SURFACE: Final[str] = "molten.tab"
_END_STATE_NAME: Final[str] = "routed_model_read"
_DAEMON_LOG_KEYS: Final[tuple[str, ...]] = (
    "path",
    "tail_start_offset",
    "tail_bytes",
    "session_row_count",
    "byte_offset",
    "line",
)
_NULL_OBSERVED: Final[dict[str, Any]] = {
    "generation_id": None,
    "model": None,
    "routing_row_count": None,
}
_FALLBACK_INTERNAL_ERROR: Final[dict[str, Any]] = {
    "ok": False,
    "verb": _VERB,
    "surface": _SURFACE,
    "step": "internal_error",
    "requested": {"session_id": "<unrepresentable>", "turn": "<unrepresentable>"},
    "observed": dict(_NULL_OBSERVED),
    "end_state": {
        "name": _END_STATE_NAME,
        "reached": False,
        "elapsed_ms": 0,
        "attempts": 1,
    },
    "evidence": {
        "daemon_log": dict.fromkeys(_DAEMON_LOG_KEYS, None),
        "error": {"type": "Exception", "message": "<envelope build failed>"},
    },
}


def _null_daemon_log_evidence() -> dict[str, Any]:
    return dict.fromkeys(_DAEMON_LOG_KEYS, None)


def _safe_echo(value: Any) -> Any:
    """Echo a request field; non-JSON values become ``repr`` (best effort, no raise)."""
    try:
        json.dumps(value)
        return value
    except Exception:
        pass
    try:
        return repr(value)
    except Exception:
        return "<unrepresentable>"


def _safe_exc_fields(exc: BaseException) -> tuple[str, str]:
    try:
        name = type(exc).__name__
    except Exception:
        name = "Exception"
    try:
        message = str(exc)
    except Exception:
        message = "<message unavailable>"
    return name, message


def _elapsed_ms_since(t0: float) -> int:
    return int((time.time() - t0) * 1000)


class _DaemonLogProgress:
    """Evidence fields known so far when an exception aborts the probe."""

    def __init__(self) -> None:
        self._data = _null_daemon_log_evidence()

    def snapshot(self) -> dict[str, Any]:
        return dict(self._data)

    def set_path(self, path: str) -> None:
        self._data["path"] = path

    def set_tail(self, *, start_offset: int, nbytes: int) -> None:
        self._data["tail_start_offset"] = start_offset
        self._data["tail_bytes"] = nbytes

    def set_session_row_count(self, count: int) -> None:
        self._data["session_row_count"] = count

    def set_picked_row(self, *, byte_offset: Any, line: Any) -> None:
        self._data["byte_offset"] = byte_offset
        self._data["line"] = line


def _envelope(
    *,
    session_id: Any,
    turn: Any,
    step: str,
    ok: bool,
    observed: dict[str, Any],
    elapsed_ms: int,
    evidence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "ok": ok,
        "verb": _VERB,
        "surface": _SURFACE,
        "step": step,
        "requested": {
            "session_id": _safe_echo(session_id),
            "turn": _safe_echo(turn),
        },
        "observed": observed if ok else dict(_NULL_OBSERVED),
        "end_state": {
            "name": _END_STATE_NAME,
            "reached": ok,
            "elapsed_ms": elapsed_ms,
            "attempts": 1,
        },
    }
    if not ok and evidence is not None:
        out["evidence"] = evidence
    return out


def _evidence_block(
    *,
    daemon_log: dict[str, Any],
    error: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {"daemon_log": daemon_log, "error": error}


def _session_id_invalid(session_id: Any) -> bool:
    try:
        if not isinstance(session_id, str):
            return True
        return not session_id.strip()
    except Exception:
        return True


def _parse_turn_selector(turn: Any) -> tuple[str, str | None] | None:
    """Return (\"generation_id\", id) or (\"latest\", None); None when invalid."""
    try:
        if not isinstance(turn, dict) or len(turn) != 1:
            return None
        key = next(iter(turn))
        if key == "generation_id":
            val = turn["generation_id"]
            if not isinstance(val, str) or not val.strip():
                return None
            return ("generation_id", val.strip())
        if key == "latest":
            if turn["latest"] is True:
                return ("latest", None)
            return None
    except Exception:
        return None
    return None


def _session_rows(
    routing: list[dict[str, Any]], session_id: str
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in routing:
        payload = row.get("payload")
        if not isinstance(payload, dict):
            continue
        if payload.get("conversationId") != session_id:
            continue
        out.append(row)
    return out


def _payload_fields_complete(payload: dict[str, Any]) -> bool:
    for key in ("modelId", "generationUUID"):
        val = payload.get(key)
        if not isinstance(val, str) or not val.strip():
            return False
    return True


def _probe_routed_turn_body(
    session_id: Any,
    turn: Any,
    *,
    daemon_log: Path | None,
    t0: float,
    progress: _DaemonLogProgress,
) -> dict[str, Any]:
    def elapsed() -> int:
        return _elapsed_ms_since(t0)

    if _session_id_invalid(session_id):
        return _envelope(
            session_id=session_id,
            turn=turn,
            step="invalid_session_id",
            ok=False,
            observed=_NULL_OBSERVED,
            elapsed_ms=elapsed(),
            evidence=_evidence_block(
                daemon_log=_null_daemon_log_evidence(), error=None
            ),
        )

    assert isinstance(session_id, str)
    sid = session_id.strip()

    parsed = _parse_turn_selector(turn)
    if parsed is None:
        return _envelope(
            session_id=session_id,
            turn=turn,
            step="invalid_turn_selector",
            ok=False,
            observed=_NULL_OBSERVED,
            elapsed_ms=elapsed(),
            evidence=_evidence_block(
                daemon_log=_null_daemon_log_evidence(), error=None
            ),
        )

    log_path = (
        daemon_log
        if daemon_log is not None
        else _default_agent_host_daemon_root() / "daemon.log"
    )
    progress.set_path(str(log_path))

    if not log_path.is_file():
        return _envelope(
            session_id=session_id,
            turn=turn,
            step="daemon_log_missing",
            ok=False,
            observed=_NULL_OBSERVED,
            elapsed_ms=elapsed(),
            evidence=_evidence_block(
                daemon_log={
                    "path": str(log_path),
                    **{k: None for k in _DAEMON_LOG_KEYS if k != "path"},
                },
                error=None,
            ),
        )

    tail, tail_start = _read_log_tail(log_path)
    progress.set_tail(start_offset=tail_start, nbytes=len(tail))
    routing = _routing_lines_in_tail(tail, tail_start)
    session_hits = _session_rows(routing, sid)
    progress.set_session_row_count(len(session_hits))
    base_log_evidence = {
        "path": str(log_path),
        "tail_start_offset": tail_start,
        "tail_bytes": len(tail),
        "session_row_count": len(session_hits),
        "byte_offset": None,
        "line": None,
    }

    if not session_hits:
        return _envelope(
            session_id=session_id,
            turn=turn,
            step="no_routing_line",
            ok=False,
            observed=_NULL_OBSERVED,
            elapsed_ms=elapsed(),
            evidence=_evidence_block(daemon_log=base_log_evidence, error=None),
        )

    picked: dict[str, Any] | None = None
    if parsed[0] == "latest":
        picked = session_hits[-1]
    else:
        gen = parsed[1]
        assert gen is not None
        matches = [
            row
            for row in session_hits
            if isinstance(row.get("payload"), dict)
            and row["payload"].get("generationUUID") == gen
        ]
        if not matches:
            return _envelope(
                session_id=session_id,
                turn=turn,
                step="generation_not_found",
                ok=False,
                observed=_NULL_OBSERVED,
                elapsed_ms=elapsed(),
                evidence=_evidence_block(daemon_log=base_log_evidence, error=None),
            )
        picked = matches[-1]

    assert picked is not None
    payload = picked.get("payload")
    assert isinstance(payload, dict)
    progress.set_picked_row(
        byte_offset=picked.get("byte_offset"), line=picked.get("line")
    )

    row_evidence = {
        **base_log_evidence,
        "byte_offset": picked.get("byte_offset"),
        "line": picked.get("line"),
    }

    if not _payload_fields_complete(payload):
        return _envelope(
            session_id=session_id,
            turn=turn,
            step="routing_row_incomplete",
            ok=False,
            observed=_NULL_OBSERVED,
            elapsed_ms=elapsed(),
            evidence=_evidence_block(daemon_log=row_evidence, error=None),
        )

    gen_uuid = payload["generationUUID"]
    model_id = payload["modelId"]
    routing_row_count = sum(
        1
        for row in session_hits
        if isinstance(row.get("payload"), dict)
        and row["payload"].get("generationUUID") == gen_uuid
    )

    return _envelope(
        session_id=session_id,
        turn=turn,
        step="routed_turn_read",
        ok=True,
        observed={
            "generation_id": gen_uuid,
            "model": model_id,
            "routing_row_count": routing_row_count,
        },
        elapsed_ms=elapsed(),
    )


def _internal_error_envelope(
    *,
    session_id: Any,
    turn: Any,
    t0: float,
    progress: _DaemonLogProgress,
    exc: BaseException,
) -> dict[str, Any]:
    try:
        err_type, err_msg = _safe_exc_fields(exc)
        return _envelope(
            session_id=session_id,
            turn=turn,
            step="internal_error",
            ok=False,
            observed=_NULL_OBSERVED,
            elapsed_ms=_elapsed_ms_since(t0),
            evidence=_evidence_block(
                daemon_log=progress.snapshot(),
                error={"type": err_type, "message": err_msg},
            ),
        )
    except Exception:
        return dict(_FALLBACK_INTERNAL_ERROR)


def probe_routed_turn(
    session_id: str,
    turn: dict[str, Any],
    *,
    daemon_log: Path | None = None,
) -> dict[str, Any]:
    """Report the model the host routed for one turn (by generation id or latest)."""
    t0 = time.time()
    progress = _DaemonLogProgress()
    try:
        return _probe_routed_turn_body(
            session_id,
            turn,
            daemon_log=daemon_log,
            t0=t0,
            progress=progress,
        )
    except Exception as exc:
        return _internal_error_envelope(
            session_id=session_id,
            turn=turn,
            t0=t0,
            progress=progress,
            exc=exc,
        )
