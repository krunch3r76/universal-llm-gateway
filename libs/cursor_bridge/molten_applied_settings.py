"""Read-only host truth for model and effort on a Molten hop's first turn.

R1 timestamps: observed io ``daemon.log`` turn-routing rows usually have **no**
leading ISO prefix on the same line. When a routing line lacks one, the reader
inherits the most recent preceding line's leading UTC timestamp while scanning
the 4 MiB tail (fail-closed ``timestamp_unparsed`` only when no ISO neighbor
exists). Slug parse (R3) accepts ``cursor-{modelId}-`` **or** ``{modelId}-``
prefixes (Claude slugs omit ``cursor-``).
"""

from __future__ import annotations

import json
import os
import pwd
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Literal

from cursor_bridge.molten_hop_model import fetch_cursor_catalog

_ROUTING_MARKER: Final[str] = (
    "@anysphere/agent-host:turn-routing: Selected Agent Host turn runtime"
)
_LOG_TAIL_BYTES: Final[int] = 4 * 1024 * 1024
_ISO_LEADING_RE: Final[re.Pattern[str]] = re.compile(
    r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z)\s+"
)
_JSON_IN_LINE_RE: Final[re.Pattern[str]] = re.compile(r"(\{.*\})\s*$")
_MODEL_KEY_RE: Final[re.Pattern[str]] = re.compile(
    r'"(?:model|modelName)"\s*:\s*"([^"]+)"'
)

AppliedState = Literal["verified", "unverified", "mismatch"]


@dataclass
class AppliedTurnSettings:
    """Host-applied model and effort for the first turn of a hop session."""

    session_id: str
    generation_id: str | None = None
    model: str | None = None
    slug: str | None = None
    effort: str | None = None
    fast: bool | None = None
    state: AppliedState = "unverified"
    reason: str | None = None
    sources: dict[str, Any] = field(default_factory=dict)


def _default_agent_host_daemon_root() -> Path:
    """Resolve ``~/.grok/agent-host-daemon`` (dispatch HOME may differ from passwd home)."""
    explicit = os.environ.get("AGENT_HOST_DAEMON_ROOT", "").strip()
    if explicit:
        return Path(explicit)
    primary = Path.home() / ".grok" / "agent-host-daemon"
    if primary.is_dir():
        return primary
    try:
        passwd_home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    except KeyError:
        return primary
    fallback = passwd_home / ".grok" / "agent-host-daemon"
    return fallback if fallback.is_dir() else primary


def parse_log_timestamp_prefix(line: str) -> datetime | None:
    """Parse a leading UTC ISO timestamp from a daemon log line."""
    m = _ISO_LEADING_RE.match(line)
    if not m:
        return None
    raw = m.group(1)
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(raw).astimezone(UTC)
    except ValueError:
        return None


def _parse_send_started_at(value: str | datetime) -> datetime:
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _read_log_tail(path: Path) -> tuple[bytes, int]:
    """Return up to the last ``_LOG_TAIL_BYTES`` of a log file and its file offset."""
    size = path.stat().st_size
    start = max(0, size - _LOG_TAIL_BYTES)
    with path.open("rb") as fh:
        fh.seek(start)
        data = fh.read()
    return data, start


def _routing_lines_in_tail(
    tail: bytes,
    file_offset: int,
) -> list[dict[str, Any]]:
    """Collect turn-routing lines with byte offsets and resolved timestamps."""
    text = tail.decode("utf-8", errors="replace")
    lines = text.splitlines()
    out: list[dict[str, Any]] = []
    last_iso: datetime | None = None
    pos = 0
    for line in lines:
        line_start = file_offset + pos
        own_ts = parse_log_timestamp_prefix(line)
        if own_ts is not None:
            last_iso = own_ts
        if _ROUTING_MARKER in line:
            json_m = _JSON_IN_LINE_RE.search(line)
            payload: dict[str, Any] | None = None
            if json_m:
                try:
                    parsed = json.loads(json_m.group(1))
                    if isinstance(parsed, dict):
                        payload = parsed
                except json.JSONDecodeError:
                    payload = None
            line_ts = own_ts if own_ts is not None else last_iso
            out.append(
                {
                    "byte_offset": line_start,
                    "line": line,
                    "timestamp": line_ts,
                    "timestamp_on_line": own_ts,
                    "payload": payload,
                }
            )
        pos += len(line.encode("utf-8")) + 1
    return out


def _collect_distinct_slugs(
    session_sqlite: Path,
) -> tuple[set[str], dict[str, Any] | None]:
    """Distinct ``model`` / ``modelName`` slug strings from session turn blobs."""
    con = sqlite3.connect(f"file:{session_sqlite}?mode=ro", uri=True)
    slugs: set[str] = set()
    sample: dict[str, Any] | None = None
    try:
        for table in ("cursorDiskKV", "ItemTable"):
            try:
                rows = con.execute(f"SELECT key, value FROM [{table}]").fetchall()
            except sqlite3.Error:
                continue
            for key, val in rows:
                raw = (
                    val.decode("utf-8", errors="replace")
                    if isinstance(val, bytes)
                    else str(val)
                )
                for m in _MODEL_KEY_RE.finditer(raw):
                    slug = m.group(1)
                    slugs.add(slug)
                    if sample is None:
                        key_name = (
                            "modelName"
                            if m.group(0).startswith('"modelName"')
                            else "model"
                        )
                        sample = {
                            "table": table,
                            "key": str(key),
                            "json_key": key_name,
                            "value": slug,
                        }
    finally:
        con.close()
    return slugs, sample


def _catalog_model_row(catalog: dict[str, Any], model_id: str) -> dict[str, Any] | None:
    rows = catalog.get("models")
    if not isinstance(rows, list):
        return None
    for row in rows:
        if isinstance(row, dict) and str(row.get("id") or "") == model_id:
            return row
    return None


def _slug_token_remainder(model: str, slug: str) -> str | None:
    """Return hyphen token suffix after ``cursor-{model}-`` or ``{model}-``."""
    for prefix in (f"cursor-{model}-", f"{model}-"):
        if slug.startswith(prefix):
            return slug[len(prefix) :]
    return None


def _parse_slug_tokens(
    *,
    model: str,
    slug: str,
    catalog: dict[str, Any],
) -> tuple[str | None, bool | None, AppliedState, str | None]:
    """Map sqlite slug to effort/fast per packet R3."""
    if slug == model:
        return None, None, "verified", None
    remainder = _slug_token_remainder(model, slug)
    if remainder is None:
        return None, None, "mismatch", "slug_model_disagrees"
    tokens = [t for t in remainder.split("-") if t]
    card = _catalog_model_row(catalog, model)
    knobs = card.get("knobs") if isinstance(card, dict) else None
    if not isinstance(knobs, dict):
        knobs = {}
    effort_knob = "effort"
    effort_values = knobs.get(effort_knob)
    if not isinstance(effort_values, list):
        effort_values = []
    has_fast_knob = "fast" in knobs
    effort: str | None = None
    fast: bool | None = None
    for token in tokens:
        if token == "fast":
            fast = True
            continue
        matches = [k for k, vals in knobs.items() if k != "fast" and token in vals]
        if len(matches) != 1:
            return None, None, "mismatch", "slug_unparsed"
        knob = matches[0]
        if knob == effort_knob:
            if effort is not None and effort != token:
                return None, None, "mismatch", "slug_unparsed"
            effort = token
        else:
            return None, None, "mismatch", "slug_unparsed"
    if fast is None and has_fast_knob:
        fast = False
    return effort, fast, "verified", None


def read_applied_turn_settings(
    session_id: str,
    send_started_at: str | datetime,
    *,
    daemon_log: Path | None = None,
    sessions_root: Path | None = None,
    catalog: dict[str, Any] | None = None,
) -> AppliedTurnSettings:
    """Implement packet R1–R4 for the first hop turn of ``session_id``."""
    sid = str(session_id or "").strip()
    started = _parse_send_started_at(send_started_at)
    daemon_root = _default_agent_host_daemon_root()
    log_path = daemon_log or (daemon_root / "daemon.log")
    sess_root = sessions_root or (daemon_root / "sessions")
    cat = catalog if catalog is not None else fetch_cursor_catalog()

    base = AppliedTurnSettings(session_id=sid)
    if not sid:
        base.state = "unverified"
        base.reason = "no_routing_line"
        return base

    # R1 — daemon turn-routing
    routing_source: dict[str, Any] | None = None
    model: str | None = None
    generation_id: str | None = None
    if not log_path.is_file():
        base.state = "unverified"
        base.reason = "no_routing_line"
        base.sources["daemon_log"] = {"path": str(log_path), "missing": True}
    else:
        tail, file_offset = _read_log_tail(log_path)
        candidates: list[dict[str, Any]] = []
        for row in _routing_lines_in_tail(tail, file_offset):
            payload = row.get("payload")
            if not isinstance(payload, dict):
                continue
            if str(payload.get("conversationId") or "") != sid:
                continue
            if row.get("timestamp_on_line") is None and row.get("timestamp") is None:
                base.state = "unverified"
                base.reason = "timestamp_unparsed"
                base.sources["daemon_log"] = {
                    "path": str(log_path),
                    "byte_offset": row["byte_offset"],
                    "line": row["line"],
                }
                return base
            line_ts = row.get("timestamp")
            if not isinstance(line_ts, datetime):
                base.state = "unverified"
                base.reason = "timestamp_unparsed"
                base.sources["daemon_log"] = {
                    "path": str(log_path),
                    "byte_offset": row["byte_offset"],
                    "line": row["line"],
                }
                return base
            if line_ts < started:
                continue
            candidates.append(row)
        if len(candidates) == 0:
            base.state = "unverified"
            base.reason = "no_routing_line"
            base.sources["daemon_log"] = {
                "path": str(log_path),
                "tail_bytes": len(tail),
            }
        elif len(candidates) > 1:
            base.state = "unverified"
            base.reason = "multi_turn_unsupported"
            base.sources["daemon_log"] = {
                "path": str(log_path),
                "matches": len(candidates),
            }
        else:
            hit = candidates[0]
            payload = hit["payload"]
            assert isinstance(payload, dict)
            generation_id = str(payload.get("generationUUID") or "") or None
            model = str(payload.get("modelId") or "") or None
            routing_source = {
                "path": str(log_path),
                "byte_offset": hit["byte_offset"],
                "line": hit["line"],
                "timestamp": (
                    hit["timestamp"].isoformat().replace("+00:00", "Z")
                    if isinstance(hit.get("timestamp"), datetime)
                    else None
                ),
            }
            base.sources["daemon_log"] = routing_source
            base.generation_id = generation_id
            base.model = model

    # R2 — sqlite slugs
    sqlite_path = sess_root / sid / "session.sqlite"
    slugs: set[str] = set()
    sqlite_source: dict[str, Any] | None = None
    if not sqlite_path.is_file():
        base.state = "unverified"
        base.reason = "no_slug"
        base.sources.setdefault("sqlite", {"path": str(sqlite_path), "missing": True})
        return base
    slugs, sqlite_source = _collect_distinct_slugs(sqlite_path)
    if sqlite_source:
        base.sources["sqlite"] = {**sqlite_source, "path": str(sqlite_path)}
    if len(slugs) == 0:
        base.state = "unverified"
        base.reason = "no_slug"
        return base
    if len(slugs) > 1:
        base.state = "unverified"
        base.reason = "multi_turn_unsupported"
        return base
    slug = next(iter(slugs))
    base.slug = slug

    if base.reason in ("no_routing_line", "multi_turn_unsupported"):
        return base
    if not model or not generation_id:
        base.state = "unverified"
        base.reason = base.reason or "no_routing_line"
        return base

    effort, fast, slug_state, slug_reason = _parse_slug_tokens(
        model=model,
        slug=slug,
        catalog=cat,
    )
    base.effort = effort
    base.fast = fast
    if slug_state == "mismatch":
        base.state = "mismatch"
        base.reason = slug_reason
        return base

    base.state = "verified"
    base.reason = None
    return base


def build_applied_match_report(
    settings: AppliedTurnSettings,
    *,
    requested_model: str,
    requested_effort: str | None,
    effort_checked: bool,
) -> dict[str, Any]:
    """R5 report + ``match`` for molten-hop output."""
    observed_model = settings.model
    out: dict[str, Any] = {
        "requested_model": requested_model,
        "requested_effort": requested_effort,
        "observed_model": observed_model,
        "observed_effort": settings.effort,
        "observed_fast": settings.fast,
        "generation_id": settings.generation_id,
        "state": settings.state,
        "reason": settings.reason,
        "sources": settings.sources,
        "effort_checked": effort_checked,
    }
    match = settings.state == "verified" and observed_model == requested_model
    if effort_checked and requested_effort is not None:
        match = match and settings.effort == requested_effort
    out["match"] = match
    return out


def poll_applied_turn_settings(
    session_id: str,
    send_started_at: str | datetime,
    *,
    requested_model: str,
    requested_effort: str | None,
    effort_checked: bool,
    daemon_log: Path | None = None,
    sessions_root: Path | None = None,
    catalog: dict[str, Any] | None = None,
    poll_interval_s: float = 1.0,
    poll_timeout_s: float = 20.0,
) -> dict[str, Any]:
    """Poll the reader per R6 until terminal state or timeout."""
    import time

    terminal_reasons = {
        "timestamp_unparsed",
        "multi_turn_unsupported",
        "slug_unparsed",
        "slug_model_disagrees",
    }
    deadline = time.monotonic() + poll_timeout_s
    last_report: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        settings = read_applied_turn_settings(
            session_id,
            send_started_at,
            daemon_log=daemon_log,
            sessions_root=sessions_root,
            catalog=catalog,
        )
        report = build_applied_match_report(
            settings,
            requested_model=requested_model,
            requested_effort=requested_effort,
            effort_checked=effort_checked,
        )
        last_report = report
        if settings.state != "unverified":
            return report
        reason = settings.reason or ""
        if reason in terminal_reasons:
            return report
        if reason not in ("no_routing_line", "no_slug"):
            return report
        time.sleep(poll_interval_s)
    return last_report or build_applied_match_report(
        AppliedTurnSettings(
            session_id=session_id, state="unverified", reason="no_routing_line"
        ),
        requested_model=requested_model,
        requested_effort=requested_effort,
        effort_checked=effort_checked,
    )
