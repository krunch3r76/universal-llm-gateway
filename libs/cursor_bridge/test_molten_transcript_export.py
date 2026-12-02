"""Molten transcript export prefers shell-write Cortex temp JSON."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from cursor_bridge.cortex_transcript_temp import cortex_uri_for_out_path
from cursor_bridge.molten_transcript_export import (
    build_export_payload,
    export_molten_transcript,
    messages_from_conversation_rows,
    redact_conversation_fetch_payload,
    redact_export_result_for_cli,
    write_export_json,
)

pytestmark = pytest.mark.offline


def test_messages_from_conversation_rows_dialogue_only() -> None:
    rows = [
        {"kind": "user", "text": "hello"},
        {"kind": "thinking", "text": "secret"},
        {"kind": "assistant", "text": "hi"},
        {"kind": "tool", "text": "ran"},
    ]
    msgs = messages_from_conversation_rows(rows)
    assert msgs == [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "hi"},
    ]


def test_write_export_json_lands_under_cortex_tmp(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("CORTEX_FILES_ROOT", str(tmp_path))
    sid = "11111111-1111-1111-1111-111111111111"
    payload = build_export_payload(
        sid,
        [{"role": "user", "content": "export me"}],
        source="test",
        gui_host="orion-node",
    )
    out = write_export_json(payload)
    assert out["ok"] is True
    assert out["path_kind"] == "shell_write"
    assert out["uri"] == f"cortex://tmp/cursor-transcripts/current_{sid}.json"
    sha = out.get("written_sha256") or out.get("file_sha256")
    assert sha and len(sha) == 64
    path = Path(out["path"])
    assert path.is_file()
    data = json.loads(path.read_text())
    assert data["transcript_id"] == sid
    assert data["messages"][0]["content"] == "export me"
    assert data["meta"]["path_kind"] == "shell_write"
    assert cortex_uri_for_out_path(path) == out["uri"]


def test_build_export_payload_seals_message_count() -> None:
    payload = build_export_payload(
        "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
        [
            {"role": "user", "content": "u"},
            {"role": "assistant", "content": "a"},
        ],
        source="unit",
    )
    assert payload["meta"]["message_count"] == 2
    assert payload["meta"]["turn_count"] == 1
    assert payload["meta"]["surface"] == "molten"
    assert len(payload["meta"]["messages_sha256"]) == 64


def test_export_molten_transcript_rejects_bad_session_id() -> None:
    out = export_molten_transcript("not-a-uuid", gui_host="orion-node")
    assert out["ok"] is False
    assert out["reason"] == "session_id_invalid"


def test_export_molten_transcript_fetch_fail_keeps_shell_write_default(
    monkeypatch,
) -> None:
    sid = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"

    monkeypatch.setattr(
        "cursor_bridge.molten_transcript_export.fetch_molten_conversation_rows",
        lambda *_a, **_k: {"ok": False, "reason": "no_page"},
    )
    explorer_calls: list[str] = []

    def _explorer(session_id: str, **kwargs: object) -> dict[str, object]:
        explorer_calls.append(session_id)
        return {"ok": True, "path_kind": "explorer_fallback"}

    monkeypatch.setattr(
        "cursor_bridge.molten_transcript_export.explorer_export_fallback",
        _explorer,
    )
    out = export_molten_transcript(sid, allow_explorer_fallback=False)
    assert out["ok"] is False
    assert out["path_kind"] == "shell_write"
    assert out["reason"] == "no_page"
    assert explorer_calls == []


def test_export_molten_transcript_explorer_only_when_flag_set(monkeypatch) -> None:
    sid = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"

    monkeypatch.setattr(
        "cursor_bridge.molten_transcript_export.fetch_molten_conversation_rows",
        lambda *_a, **_k: {"ok": False, "reason": "no_conversation_open"},
    )
    explorer_calls: list[str] = []

    def _explorer(session_id: str, **kwargs: object) -> dict[str, object]:
        explorer_calls.append(session_id)
        return {"ok": True, "path_kind": "explorer_fallback", "picked": None}

    monkeypatch.setattr(
        "cursor_bridge.molten_transcript_export.explorer_export_fallback",
        _explorer,
    )
    out = export_molten_transcript(sid, allow_explorer_fallback=True)
    assert explorer_calls == [sid]
    assert out["ok"] is True
    assert out["path_kind"] == "explorer_fallback"


def test_export_molten_transcript_mixed_rows_writes_dialogue_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("CORTEX_FILES_ROOT", str(tmp_path))
    sid = "cccccccc-cccc-cccc-cccc-cccccccccccc"
    rows = [
        {"kind": "user", "text": "ask"},
        {"kind": "thinking", "text": "hidden thought"},
        {"kind": "assistant", "text": "answer"},
        {"kind": "tool", "text": "tool output"},
    ]

    monkeypatch.setattr(
        "cursor_bridge.molten_transcript_export.fetch_molten_conversation_rows",
        lambda *_a, **_k: {"ok": True, "rowCount": len(rows), "rows": rows},
    )
    out = export_molten_transcript(sid, gui_host="orion-node")
    assert out["ok"] is True
    path = Path(out["path"])
    data = json.loads(path.read_text(encoding="utf-8"))
    roles = {m.get("role") for m in data["messages"]}
    assert roles <= {"user", "assistant"}
    blob = path.read_text(encoding="utf-8")
    assert "hidden thought" not in blob
    assert "tool output" not in blob


def test_export_molten_transcript_only_tool_thinking_no_leak(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sid = "dddddddd-dddd-dddd-dddd-dddddddddddd"
    secret_thinking = "leak-thinking-payload"
    secret_tool = "leak-tool-payload"
    rows = [
        {"kind": "thinking", "text": secret_thinking},
        {"kind": "tool", "text": secret_tool},
    ]

    monkeypatch.setattr(
        "cursor_bridge.molten_transcript_export.fetch_molten_conversation_rows",
        lambda *_a, **_k: {"ok": True, "rowCount": len(rows), "rows": rows},
    )
    out = export_molten_transcript(sid, gui_host="orion-node")
    assert out["ok"] is False
    assert out["reason"] == "no_dialogue_messages"
    dumped = json.dumps(out)
    assert secret_thinking not in dumped
    assert secret_tool not in dumped
    detail = out.get("detail") or {}
    assert "rows" not in detail
    assert detail.get("kind_counts") == {"thinking": 1, "tool": 1}


def test_redact_conversation_fetch_payload_omits_row_text() -> None:
    payload = {
        "ok": True,
        "rowCount": 2,
        "rows": [
            {"kind": "thinking", "text": "secret"},
            {"kind": "tool", "text": "also-secret"},
        ],
    }
    redacted = redact_conversation_fetch_payload(payload)
    assert "rows" not in redacted
    assert redacted["kind_counts"] == {"thinking": 1, "tool": 1}
    assert "secret" not in json.dumps(redacted)


def test_redact_export_result_for_cli_success_error_and_explorer_fallback() -> None:
    """CLI printer must not leak tool/thinking text on any export result shape."""
    thinking = "cli-leak-thinking"
    tool = "cli-leak-tool"
    raw_fetch = {
        "ok": True,
        "rowCount": 2,
        "rows": [
            {"kind": "thinking", "text": thinking},
            {"kind": "tool", "text": tool},
        ],
    }
    success = {
        "ok": True,
        "session_id": "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee",
        "uri": "cortex://tmp/cursor-transcripts/current_eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee.json",
        "path_kind": "shell_write",
        "messages": [
            {"role": "user", "content": "ask"},
            {"role": "assistant", "content": "answer"},
        ],
    }
    error = {
        "ok": False,
        "session_id": "ffffffff-ffff-ffff-ffff-ffffffffffff",
        "reason": "no_dialogue_messages",
        "path_kind": "shell_write",
        "detail": raw_fetch,
        "kind_counts": {"thinking": 1, "tool": 1},
    }
    explorer = {
        "ok": True,
        "path_kind": "explorer_fallback",
        "session_id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
        "fallback_of": raw_fetch,
    }

    for label, result in (
        ("success", success),
        ("error", error),
        ("explorer_fallback", explorer),
    ):
        printed = json.dumps(redact_export_result_for_cli(result), default=str)
        assert thinking not in printed, label
        assert tool not in printed, label
        assert '"rows"' not in printed, label

    redacted_error = redact_export_result_for_cli(error)
    assert redacted_error["detail"]["kind_counts"] == {"thinking": 1, "tool": 1}
    assert "rows" not in redacted_error["detail"]

    redacted_explorer = redact_export_result_for_cli(explorer)
    assert redacted_explorer["fallback_of"]["kind_counts"] == {"thinking": 1, "tool": 1}
    assert "rows" not in redacted_explorer["fallback_of"]
