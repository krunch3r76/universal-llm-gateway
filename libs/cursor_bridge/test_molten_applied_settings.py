"""Tests for host-applied model/effort readback (a:45705 stage 1)."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from cursor_bridge.molten_applied_settings import (
    _collect_distinct_slugs,
    build_applied_match_report,
    parse_log_timestamp_prefix,
    read_applied_turn_settings,
)

# Real io daemon turn-routing line (no leading timestamp on the routing row itself).
_REAL_ROUTING_PREFIX = (
    "@anysphere/agent-host:turn-routing: Selected Agent Host turn runtime"
)

_CATALOG = {
    "models": [
        {
            "id": "grok-4.5",
            "knobs": {"effort": ["low", "medium", "high"], "fast": ["false", "true"]},
            "default_variant": {"effort": "high", "fast": "true"},
        },
        {"id": "composer-2.5-fast", "knobs": {}, "default_variant": {}},
        {
            "id": "claude-sonnet-5-5",
            "knobs": {"effort": ["low", "medium", "high", "xhigh", "max"]},
            "default_variant": {"effort": "medium"},
        },
    ]
}


def _routing_line(
    *,
    session_id: str,
    generation_id: str,
    model_id: str,
    ts: str | None = None,
) -> str:
    body = (
        f'{{"conversationId":"{session_id}","generationUUID":"{generation_id}",'
        f'"modelId":"{model_id}"}}'
    )
    prefix = f"{ts} " if ts else ""
    return f"{prefix}{_REAL_ROUTING_PREFIX} {body}"


def _write_log(path: Path, *lines: str) -> None:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_session_sqlite(
    root: Path,
    session_id: str,
    *,
    slugs: list[str],
) -> Path:
    sess_dir = root / session_id
    sess_dir.mkdir(parents=True, exist_ok=True)
    db = sess_dir / "session.sqlite"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE cursorDiskKV (key TEXT PRIMARY KEY, value BLOB)")
    for idx, slug in enumerate(slugs):
        key = f"agentKv:blob:fixture{idx}"
        payload = f'{{"modelName":"{slug}","generation":"x"}}'
        con.execute(
            "INSERT INTO cursorDiskKV(key, value) VALUES (?, ?)",
            (key, payload.encode()),
        )
    con.commit()
    con.close()
    return db


def test_routing_inherits_neighbor_timestamp(host_paths: dict[str, Path]) -> None:
    """Routing rows without a leading ISO use the previous line's timestamp (R1)."""
    sid = "11111111-1111-1111-1111-111111111111"
    _write_log(
        host_paths["log"],
        "2026-12-05T16:29:45.576Z INFO  warm",
        _routing_line(
            session_id=sid, generation_id="gen-a", model_id="claude-sonnet-5-5"
        ),
    )
    _write_session_sqlite(
        host_paths["sessions"], sid, slugs=["claude-sonnet-5-5-medium"]
    )
    out = read_applied_turn_settings(
        sid,
        "2026-12-05T16:29:00Z",
        daemon_log=host_paths["log"],
        sessions_root=host_paths["sessions"],
        catalog=_CATALOG,
    )
    assert out.state == "verified"
    assert out.effort == "medium"
    assert out.fast is None
    ts = (out.sources.get("daemon_log") or {}).get("timestamp")
    assert ts == "2026-12-05T16:29:45.576000Z"


def test_sonnet_slug_without_cursor_prefix_verified(
    host_paths: dict[str, Path],
) -> None:
    sid = "cdaed9f4-b594-46b0-91db-a04840f9acbb"
    gen = "b1401c8d-8235-4567-9055-fae17077eada"
    _write_log(
        host_paths["log"],
        "2026-12-05T16:29:45.576Z INFO  warm",
        _routing_line(session_id=sid, generation_id=gen, model_id="claude-sonnet-5-5"),
    )
    _write_session_sqlite(
        host_paths["sessions"], sid, slugs=["claude-sonnet-5-5-medium"]
    )
    out = read_applied_turn_settings(
        sid,
        "2026-12-05T16:29:00Z",
        daemon_log=host_paths["log"],
        sessions_root=host_paths["sessions"],
        catalog=_CATALOG,
    )
    assert out.state == "verified"
    assert out.model == "claude-sonnet-5-5"
    assert out.effort == "medium"
    assert out.fast is None


def test_bare_model_prefix_slug_model_disagrees(host_paths: dict[str, Path]) -> None:
    sid = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    _write_log(
        host_paths["log"],
        _routing_line(
            session_id=sid,
            generation_id="g",
            model_id="claude-sonnet-5-5",
            ts="2026-12-05T16:29:45.576Z",
        ),
    )
    _write_session_sqlite(host_paths["sessions"], sid, slugs=["claude-opus-5-5-medium"])
    out = read_applied_turn_settings(
        sid,
        "2026-12-05T16:29:00Z",
        daemon_log=host_paths["log"],
        sessions_root=host_paths["sessions"],
        catalog=_CATALOG,
    )
    assert out.state == "mismatch"
    assert out.reason == "slug_model_disagrees"


def test_parse_log_timestamp_prefix_pins_real_neighbor_format() -> None:
    """Pinned format: leading ``2026-..Z`` on adjacent daemon rows (R1 closeout)."""
    ts = parse_log_timestamp_prefix(
        "2026-12-05T15:18:20.434Z INFO  CursorPluginsAgentSkillsService"
    )
    assert ts == datetime(2026, 12, 5, 15, 18, 20, 434000, tzinfo=UTC)
    assert (
        parse_log_timestamp_prefix(
            _routing_line(session_id="x", generation_id="g", model_id="m")
        )
        is None
    )


@pytest.fixture
def host_paths(tmp_path: Path) -> dict[str, Path]:
    log = tmp_path / "daemon.log"
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    return {"log": log, "sessions": sessions}


def test_evidence_a278_verified(host_paths: dict[str, Path]) -> None:
    sid = "a278c822-9515-4c03-a1af-e213618a8d47"
    gen = "f5db5e20-ed23-4ac2-9f91-cb8a417db0f6"
    _write_log(
        host_paths["log"],
        "2026-12-05T15:18:20.434Z INFO  warm",
        _routing_line(session_id=sid, generation_id=gen, model_id="grok-4.5"),
    )
    _write_session_sqlite(
        host_paths["sessions"], sid, slugs=["cursor-grok-4.5-low-fast"]
    )
    out = read_applied_turn_settings(
        sid,
        "2026-12-05T15:18:00Z",
        daemon_log=host_paths["log"],
        sessions_root=host_paths["sessions"],
        catalog=_CATALOG,
    )
    assert out.state == "verified"
    assert out.model == "grok-4.5"
    assert out.generation_id == gen
    assert out.effort == "low"
    assert out.fast is True


def test_evidence_e212_verified(host_paths: dict[str, Path]) -> None:
    sid = "e21235c4-17c9-49a5-8fab-bbd85bea702d"
    gen = "0e8cf618-8ef9-4968-b19b-ce1c96208bdf"
    _write_log(
        host_paths["log"],
        "2026-12-05T14:00:00.000Z INFO  warm",
        _routing_line(session_id=sid, generation_id=gen, model_id="composer-2.5-fast"),
    )
    _write_session_sqlite(host_paths["sessions"], sid, slugs=["composer-2.5-fast"])
    out = read_applied_turn_settings(
        sid,
        "2026-12-04T00:00:00Z",
        daemon_log=host_paths["log"],
        sessions_root=host_paths["sessions"],
        catalog=_CATALOG,
    )
    assert out.state == "verified"
    assert out.model == "composer-2.5-fast"
    assert out.effort is None
    assert out.fast is None


def test_wrong_uuid_no_routing(host_paths: dict[str, Path]) -> None:
    sid = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    _write_log(
        host_paths["log"],
        _routing_line(
            session_id="bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
            generation_id="g",
            model_id="grok-4.5",
            ts="2026-12-05T15:18:20.434Z",
        ),
    )
    _write_session_sqlite(
        host_paths["sessions"], sid, slugs=["cursor-grok-4.5-low-fast"]
    )
    out = read_applied_turn_settings(
        sid,
        "2026-12-05T15:00:00Z",
        daemon_log=host_paths["log"],
        sessions_root=host_paths["sessions"],
        catalog=_CATALOG,
    )
    assert out.state == "unverified"
    assert out.reason == "no_routing_line"


def test_routing_older_than_send(host_paths: dict[str, Path]) -> None:
    sid = "a278c822-9515-4c03-a1af-e213618a8d47"
    _write_log(
        host_paths["log"],
        _routing_line(
            session_id=sid,
            generation_id="f5db5e20-ed23-4ac2-9f91-cb8a417db0f6",
            model_id="grok-4.5",
            ts="2026-12-05T14:00:00.000Z",
        ),
    )
    _write_session_sqlite(
        host_paths["sessions"], sid, slugs=["cursor-grok-4.5-low-fast"]
    )
    out = read_applied_turn_settings(
        sid,
        "2026-12-05T15:00:00Z",
        daemon_log=host_paths["log"],
        sessions_root=host_paths["sessions"],
        catalog=_CATALOG,
    )
    assert out.state == "unverified"
    assert out.reason == "no_routing_line"


def test_no_routing_line(host_paths: dict[str, Path]) -> None:
    sid = "a278c822-9515-4c03-a1af-e213618a8d47"
    host_paths["log"].write_text("no routing here\n", encoding="utf-8")
    _write_session_sqlite(
        host_paths["sessions"], sid, slugs=["cursor-grok-4.5-low-fast"]
    )
    out = read_applied_turn_settings(
        sid,
        "2026-12-05T15:00:00Z",
        daemon_log=host_paths["log"],
        sessions_root=host_paths["sessions"],
        catalog=_CATALOG,
    )
    assert out.state == "unverified"
    assert out.reason == "no_routing_line"


def test_two_routing_lines(host_paths: dict[str, Path]) -> None:
    sid = "a278c822-9515-4c03-a1af-e213618a8d47"
    _write_log(
        host_paths["log"],
        _routing_line(
            session_id=sid,
            generation_id="gen-1",
            model_id="grok-4.5",
            ts="2026-12-05T15:18:20.434Z",
        ),
        _routing_line(
            session_id=sid,
            generation_id="gen-2",
            model_id="grok-4.5",
            ts="2026-12-05T15:19:20.434Z",
        ),
    )
    _write_session_sqlite(
        host_paths["sessions"], sid, slugs=["cursor-grok-4.5-low-fast"]
    )
    out = read_applied_turn_settings(
        sid,
        "2026-12-05T15:00:00Z",
        daemon_log=host_paths["log"],
        sessions_root=host_paths["sessions"],
        catalog=_CATALOG,
    )
    assert out.state == "unverified"
    assert out.reason == "multi_turn_unsupported"


def test_two_distinct_slugs(host_paths: dict[str, Path]) -> None:
    sid = "a278c822-9515-4c03-a1af-e213618a8d47"
    _write_log(
        host_paths["log"],
        _routing_line(
            session_id=sid,
            generation_id="g",
            model_id="grok-4.5",
            ts="2026-12-05T15:18:20.434Z",
        ),
    )
    _write_session_sqlite(
        host_paths["sessions"],
        sid,
        slugs=["cursor-grok-4.5-low-fast", "cursor-grok-4.5-high-fast"],
    )
    out = read_applied_turn_settings(
        sid,
        "2026-12-05T15:00:00Z",
        daemon_log=host_paths["log"],
        sessions_root=host_paths["sessions"],
        catalog=_CATALOG,
    )
    assert out.state == "unverified"
    assert out.reason == "multi_turn_unsupported"


def test_slug_unparsed_token(host_paths: dict[str, Path]) -> None:
    sid = "a278c822-9515-4c03-a1af-e213618a8d47"
    _write_log(
        host_paths["log"],
        _routing_line(
            session_id=sid,
            generation_id="g",
            model_id="grok-4.5",
            ts="2026-12-05T15:18:20.434Z",
        ),
    )
    _write_session_sqlite(
        host_paths["sessions"], sid, slugs=["cursor-grok-4.5-xhigh-fast"]
    )
    out = read_applied_turn_settings(
        sid,
        "2026-12-05T15:00:00Z",
        daemon_log=host_paths["log"],
        sessions_root=host_paths["sessions"],
        catalog=_CATALOG,
    )
    assert out.state == "mismatch"
    assert out.reason == "slug_unparsed"


def test_slug_model_disagrees(host_paths: dict[str, Path]) -> None:
    sid = "a278c822-9515-4c03-a1af-e213618a8d47"
    _write_log(
        host_paths["log"],
        _routing_line(
            session_id=sid,
            generation_id="g",
            model_id="grok-4.5",
            ts="2026-12-05T15:18:20.434Z",
        ),
    )
    _write_session_sqlite(
        host_paths["sessions"], sid, slugs=["cursor-grok-4.7-low-fast"]
    )
    out = read_applied_turn_settings(
        sid,
        "2026-12-05T15:00:00Z",
        daemon_log=host_paths["log"],
        sessions_root=host_paths["sessions"],
        catalog=_CATALOG,
    )
    assert out.state == "mismatch"
    assert out.reason == "slug_model_disagrees"


def test_timestamp_unparsed_on_matching_line(host_paths: dict[str, Path]) -> None:
    sid = "a278c822-9515-4c03-a1af-e213618a8d47"
    host_paths["log"].write_text(
        _routing_line(session_id=sid, generation_id="g", model_id="grok-4.5") + "\n",
        encoding="utf-8",
    )
    out = read_applied_turn_settings(
        sid,
        "2026-12-05T15:00:00Z",
        daemon_log=host_paths["log"],
        sessions_root=host_paths["sessions"],
        catalog=_CATALOG,
    )
    assert out.state == "unverified"
    assert out.reason == "timestamp_unparsed"


def test_match_report_effort_checked_false() -> None:
    from cursor_bridge.molten_applied_settings import AppliedTurnSettings

    settings = AppliedTurnSettings(
        session_id="s",
        model="grok-4.5",
        effort="low",
        fast=True,
        generation_id="g",
        state="verified",
    )
    report = build_applied_match_report(
        settings,
        requested_model="grok-4.5",
        requested_effort=None,
        effort_checked=False,
    )
    assert report["match"] is True
    assert report["effort_checked"] is False


def test_match_report_requires_effort_when_checked() -> None:
    from cursor_bridge.molten_applied_settings import AppliedTurnSettings

    settings = AppliedTurnSettings(
        session_id="s",
        model="grok-4.5",
        effort="low",
        state="verified",
        generation_id="g",
    )
    report = build_applied_match_report(
        settings,
        requested_model="grok-4.5",
        requested_effort="high",
        effort_checked=True,
    )
    assert report["match"] is False


def test_no_slug(host_paths: dict[str, Path]) -> None:
    sid = "a278c822-9515-4c03-a1af-e213618a8d47"
    _write_log(
        host_paths["log"],
        _routing_line(
            session_id=sid,
            generation_id="g",
            model_id="grok-4.5",
            ts="2026-12-05T15:18:20.434Z",
        ),
    )
    sess_dir = host_paths["sessions"] / sid
    sess_dir.mkdir(parents=True)
    sqlite3.connect(sess_dir / "session.sqlite").close()
    out = read_applied_turn_settings(
        sid,
        "2026-12-05T15:00:00Z",
        daemon_log=host_paths["log"],
        sessions_root=host_paths["sessions"],
        catalog=_CATALOG,
    )
    assert out.state == "unverified"
    assert out.reason == "no_slug"


@pytest.mark.parametrize("json_key", ["modelName", "model"])
def test_sqlite_sample_reports_exact_json_key(tmp_path: Path, json_key: str) -> None:
    db = tmp_path / "session.sqlite"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE cursorDiskKV (key TEXT PRIMARY KEY, value BLOB)")
    con.execute(
        "INSERT INTO cursorDiskKV(key, value) VALUES (?, ?)",
        ("agentKv:blob:k", f'{{"{json_key}":"grok-4.5-high"}}'.encode()),
    )
    con.commit()
    con.close()
    slugs, sample = _collect_distinct_slugs(db)
    assert slugs == {"grok-4.5-high"}
    assert sample is not None
    assert sample["json_key"] == json_key
