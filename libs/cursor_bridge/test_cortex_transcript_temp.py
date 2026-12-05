"""Cortex temp transcript path helpers."""

from __future__ import annotations

import json
from pathlib import Path

from continuity_tape.messages import seal_messages_sha256

import pytest

from cursor_bridge.cortex_transcript_temp import (
    cortex_uri_for_session,
    default_hop_out_path,
    default_out_path,
    hop_transcript_basename,
    normalize_mailbox_id,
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


def test_hop_transcript_basename_mailbox_unix_seconds_suffix() -> None:
    sid = "33333333-3333-3333-3333-333333333333"
    written_at = 1_700_000_000
    name = hop_transcript_basename("25759", sid, written_at=written_at)
    assert name == f"25759-1700000000-current_{sid}.json"
    path = default_hop_out_path("25759", sid, written_at=written_at)
    assert path.name == name


def test_normalize_mailbox_id_digits_only() -> None:
    assert normalize_mailbox_id("25759") == "25759"
    with pytest.raises(ValueError, match="mailbox_invalid"):
        normalize_mailbox_id("25759a")
    with pytest.raises(ValueError, match="mailbox_invalid"):
        normalize_mailbox_id("cursor-25759")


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
    written_at = 1_700_000_123
    out = write_transcript_json(
        payload, transcript_id=sid, mailbox="25759", written_at=written_at
    )
    assert out["ok"] is True
    assert out["basename"] == f"25759-1700000123-current_{sid}.json"
    assert Path(out["path"]).name == out["basename"]
    assert out["uri"] == (
        f"cortex://tmp/cursor-transcripts/25759-1700000123-current_{sid}.json"
    )
    data = json.loads(Path(out["path"]).read_text(encoding="utf-8"))
    assert data["meta"]["mailbox"] == "25759"
    assert data["meta"]["written_at_unix"] == written_at
    # Legacy unprefixed file must not be created by the hop write.
    assert not (tmp_path / "tmp/cursor-transcripts" / f"current_{sid}.json").exists()
    verify = read_transcript_export(sid, out_path=Path(out["path"]))
    assert verify["ok"] is True
    assert verify["uri"] == out["uri"]


def test_write_transcript_json_hop_exclusive_create(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("CORTEX_FILES_ROOT", str(tmp_path))
    sid = "33333333-3333-3333-3333-333333333333"
    payload = {
        "transcript_id": sid,
        "meta": {"message_count": 0},
        "messages": [],
    }
    first = write_transcript_json(
        payload, transcript_id=sid, mailbox="25759", written_at=1_700_000_000
    )
    assert first["ok"] is True
    second = write_transcript_json(
        payload, transcript_id=sid, mailbox="25759", written_at=1_700_000_000
    )
    assert second["ok"] is False
    assert second["reason"] == "path_exists"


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


def test_molten_markdown_keeps_h3_fence_rule_and_drops_only_tool_sections() -> None:
    """``###`` headings inside an answer survive; only ``### Tool`` sections go.

    Shape of the tool section follows Cursor's chat-to-markdown writer: header,
    blank, N-backtick fence (longer than any backtick run in the args), args,
    same fence. The 4-backtick case proves a fenced block inside the args cannot
    end the section early.
    """
    from cursor_bridge.cortex_transcript_temp import (
        messages_from_molten_transcript_markdown,
    )

    answer = (
        "Intro line.\n"
        "\n"
        "### Open items\n"
        "\n"
        "- one\n"
        "\n"
        "```python\n"
        "### not a heading, inside a fence\n"
        "x = 1\n"
        "```\n"
        "\n"
        "---\n"
        "\n"
        "### Compare paths\n"
        "\n"
        "| a | b |\n"
        "|---|---|\n"
        "| 1 | 2 |"
    )
    md = (
        "# Session\n\n"
        "## User\n\nquestion\n\n"
        f"## Assistant\n\n{answer}\n\n"
        "### Tool Run Terminal Command V2\n\n```\n{\"command\":\"ls\"}\n```\n\n"
        "### Tool Mcp\n\n````\n{\"args\":\"```\\nSECRET\\n```\"}\n````\n\n"
        "## Assistant\n\nafter tools\n"
    )
    assert messages_from_molten_transcript_markdown(md) == [
        {"role": "user", "content": "question"},
        {"role": "assistant", "content": answer},
        {"role": "assistant", "content": "after tools"},
    ]
