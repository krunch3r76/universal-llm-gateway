"""Cortex temp transcript path helpers."""

from __future__ import annotations

from pathlib import Path

from continuity_tape.messages import seal_messages_sha256

from cursor_bridge.cortex_transcript_temp import (
    cortex_uri_for_session,
    default_hop_out_path,
    default_out_path,
    hop_transcript_basename,
    normalize_session_id,
    read_transcript_export,
    write_transcript_json,
)


def test_default_out_path_under_cortex_tmp(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("CORTEX_FILES_ROOT", str(tmp_path))
    sid = "33333333-3333-3333-3333-333333333333"
    path = default_out_path(sid)
    assert path == tmp_path / "tmp/cursor-transcripts" / f"current_{sid.lower()}.json"
    assert cortex_uri_for_session(sid) == (
        f"cortex://tmp/cursor-transcripts/current_{sid.lower()}.json"
    )


def test_hop_transcript_basename_mailbox_unixtime_suffix() -> None:
    sid = "33333333-3333-3333-3333-333333333333"
    name = hop_transcript_basename("25759", sid, written_at=1_700_000_000)
    assert name == f"25759-1700000000-current_{sid}.json"
    path = default_hop_out_path("25759", sid, written_at=1_700_000_000)
    assert path.name == name


def test_write_transcript_json_hop_mailbox_prefix(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("CORTEX_FILES_ROOT", str(tmp_path))
    sid = "33333333-3333-3333-3333-333333333333"
    payload = {
        "transcript_id": sid,
        "meta": {"message_count": 0},
        "messages": [],
    }
    out = write_transcript_json(
        payload, transcript_id=sid, mailbox="25759", written_at=1_700_000_123
    )
    assert out["ok"] is True
    assert out["basename"] == f"25759-1700000123-current_{sid}.json"
    assert Path(out["path"]).name == out["basename"]
    assert out["uri"] == (
        f"cortex://tmp/cursor-transcripts/25759-1700000123-current_{sid}.json"
    )
    # Legacy unprefixed file must not be created by the hop write.
    assert not (tmp_path / "tmp/cursor-transcripts" / f"current_{sid}.json").exists()


def test_normalize_session_id_lowercases_uuid() -> None:
    raw = "A1B2C3D4-E5F6-7890-ABCD-EF1234567890"
    assert normalize_session_id(raw) == raw.lower()


def test_read_transcript_export_checks_messages_sha256(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("CORTEX_FILES_ROOT", str(tmp_path))
    sid = "22222222-2222-2222-2222-222222222222"
    messages = [
        {"role": "user", "content": "a"},
        {"role": "assistant", "content": "b"},
    ]
    payload = {
        "transcript_id": sid,
        "meta": {
            "message_count": 2,
            "messages_sha256": seal_messages_sha256(messages),
        },
        "messages": messages,
    }
    write_transcript_json(payload, default_out_path(sid), transcript_id=sid)
    loaded = read_transcript_export(sid)
    assert loaded["ok"] is True
    assert loaded["uri"] == f"cortex://tmp/cursor-transcripts/current_{sid}.json"
    assert loaded["payload"]["messages"][0]["content"] == "a"
