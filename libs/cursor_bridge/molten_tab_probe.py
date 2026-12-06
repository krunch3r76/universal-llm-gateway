"""Diagnostic read of which model the host routed for one Cursor tab turn.

Nothing may require or gate on ``probe_routed_turn`` results (Kaywan, 2025-12-05).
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

_VERB: Final[str] = "cursor-tab-probe-v1"
_SURFACE: Final[str] = "cursor.tab"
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


def _null_daemon_log_evidence() -> dict[str, Any]:
    return dict.fromkeys(_DAEMON_LOG_KEYS, None)


def _safe_echo(value: Any) -> Any:
    """Echo a request field; non-JSON values become ``repr`` without raising."""
    try:
        json.dumps(value)
        return value
    except (TypeError, ValueError):
        pass
    try:
        return repr(value)
    except Exception:
        return "<unrepresentable>"


def _elapsed_ms_since(t0: float) -> int:
    return int((time.time() - t0) * 1000)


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
        "requested": {"session_id": session_id, "turn": _safe_echo(turn)},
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
    return not isinstance(session_id, str) or not session_id.strip()


def _parse_turn_selector(turn: Any) -> tuple[str, str | None] | None:
    """Return (\"generation_id\", id) or (\"latest\", None); None when invalid."""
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
    return None


def _session_rows(
    routing: list[dict[str, Any]], session_id: str
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in routing:
        payload = row.get("payload")
        if not isinstance(payload, dict):
            continue
        if str(payload.get("conversationId") or "") != session_id:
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
    routing = _routing_lines_in_tail(tail, tail_start)
    session_hits = _session_rows(routing, sid)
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
            and str(row["payload"].get("generationUUID") or "") == gen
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

    gen_uuid = str(payload["generationUUID"])
    model_id = str(payload["modelId"])
    routing_row_count = sum(
        1
        for row in session_hits
        if isinstance(row.get("payload"), dict)
        and str(row["payload"].get("generationUUID") or "") == gen_uuid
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


def probe_routed_turn(
    session_id: str,
    turn: dict[str, Any],
    *,
    daemon_log: Path | None = None,
) -> dict[str, Any]:
    """Report the model the host routed for one turn (by generation id or latest)."""
    t0 = time.time()
    partial_log_evidence = _null_daemon_log_evidence()
    try:
        return _probe_routed_turn_body(
            session_id, turn, daemon_log=daemon_log, t0=t0
        )
    except Exception as exc:
        log_path: str | None = None
        try:
            lp = (
                daemon_log
                if daemon_log is not None
                else _default_agent_host_daemon_root() / "daemon.log"
            )
            log_path = str(lp)
            partial_log_evidence["path"] = log_path
        except Exception:
            pass
        return _envelope(
            session_id=session_id,
            turn=turn,
            step="internal_error",
            ok=False,
            observed=_NULL_OBSERVED,
            elapsed_ms=_elapsed_ms_since(t0),
            evidence=_evidence_block(
                daemon_log=partial_log_evidence,
                error={"type": type(exc).__name__, "message": str(exc)},
            ),
        )
