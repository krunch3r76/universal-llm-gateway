"""Molten transcript export prefers shell-write Cortex temp JSON."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from cursor_bridge.cortex_transcript_temp import (
    cortex_uri_for_out_path,
    messages_from_molten_transcript_markdown,
)
from cursor_bridge.molten_transcript_export import (
    build_export_payload,
    cap_dialogue_messages,
    dialogue_messages_from_fetch,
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


def test_export_molten_transcript_rejects_non_digit_mailbox() -> None:
    sid = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    out = export_molten_transcript(sid, gui_host="orion-node", mailbox="25759x")
    assert out["ok"] is False
    assert out["reason"] == "mailbox_invalid"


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


def test_redact_conversation_fetch_payload_strips_transcript_text() -> None:
    payload = {
        "ok": True,
        "transcript": "## Assistant\n\n### Tool X\n\ntool-secret-body\n",
        "rows": [{"kind": "tool", "text": "also-secret"}],
    }
    redacted = redact_conversation_fetch_payload(payload)
    assert "transcript" not in redacted
    assert redacted.get("transcript_chars") == len(payload["transcript"])
    assert "tool-secret-body" not in json.dumps(redacted)


def test_messages_from_molten_transcript_markdown_keeps_prior_dialogue_only() -> None:
    """Full transcript markdown includes prior turns; tool subsections are dropped."""
    md = """# Session

## User

first prior question

## Assistant

first answer

### Tool Shell

```
secret-tool-output-should-not-leak
```

## User

latest question

## Assistant

latest answer

### Tool Read

```
more-secret-tool
```
"""
    msgs = messages_from_molten_transcript_markdown(md)
    assert msgs == [
        {"role": "user", "content": "first prior question"},
        {"role": "assistant", "content": "first answer"},
        {"role": "user", "content": "latest question"},
        {"role": "assistant", "content": "latest answer"},
    ]
    blob = json.dumps(msgs)
    assert "secret-tool" not in blob
    assert "more-secret-tool" not in blob


def test_dialogue_messages_from_fetch_prefers_full_transcript_over_window() -> None:
    """open() window may only hold the latest turns; transcript has the chain."""
    fetched = {
        "ok": True,
        "rowCount": 3,
        "hasOlder": True,
        "rows": [
            {"kind": "user", "text": "latest only"},
            {"kind": "thinking", "text": "hidden"},
            {"kind": "assistant", "text": "latest reply"},
        ],
        "transcript": (
            "## User\n\nprior turn\n\n"
            "## Assistant\n\nprior reply\n\n"
            "### Tool Grep\n\n```\nleak-me\n```\n\n"
            "## User\n\nlatest only\n\n"
            "## Assistant\n\nlatest reply\n"
        ),
    }
    messages, source = dialogue_messages_from_fetch(fetched)
    assert source == "molten.conversation.transcript"
    assert [m["role"] for m in messages] == [
        "user",
        "assistant",
        "user",
        "assistant",
    ]
    assert messages[0]["content"] == "prior turn"
    assert "leak-me" not in json.dumps(messages)


def test_cap_dialogue_messages_keeps_newest() -> None:
    msgs = [{"role": "user", "content": f"m{i}"} for i in range(5)]
    capped, meta = cap_dialogue_messages(msgs, max_messages=2)
    assert [m["content"] for m in capped] == ["m3", "m4"]
    assert meta["capped"] is True
    assert meta["dropped_oldest"] == 3
    assert meta["dialogue_total"] == 5
    uncapped, meta2 = cap_dialogue_messages(msgs, max_messages=0)
    assert len(uncapped) == 5
    assert meta2["capped"] is False


def test_export_molten_transcript_includes_prior_transcript_dialogue(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("CORTEX_FILES_ROOT", str(tmp_path))
    sid = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    fetched = {
        "ok": True,
        "rowCount": 2,
        "hasOlder": True,
        "transcript": (
            "## User\n\nearlier house question\n\n"
            "## Assistant\n\nearlier house answer\n\n"
            "## User\n\nrecent question\n\n"
            "## Assistant\n\nrecent answer\n"
        ),
        "rows": [
            {"kind": "user", "text": "recent question"},
            {"kind": "assistant", "text": "recent answer"},
        ],
    }
    monkeypatch.setattr(
        "cursor_bridge.molten_transcript_export.fetch_molten_conversation_rows",
        lambda *_a, **_k: fetched,
    )
    out = export_molten_transcript(sid, gui_host="orion-node")
    assert out["ok"] is True
    assert out["message_source"] == "molten.conversation.transcript"
    assert out["message_count"] == 4
    data = json.loads(Path(out["path"]).read_text(encoding="utf-8"))
    assert data["meta"]["message_source"] == "molten.conversation.transcript"
    assert data["meta"]["has_older"] is True
    assert data["meta"]["capped"] is False
    assert [m["content"] for m in data["messages"]] == [
        "earlier house question",
        "earlier house answer",
        "recent question",
        "recent answer",
    ]


def test_export_molten_transcript_caps_long_session_keeping_newest(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Long multi-turn transcript is bounded; oldest dialogue is dropped."""
    monkeypatch.setenv("CORTEX_FILES_ROOT", str(tmp_path))
    sid = "cccccccc-cccc-cccc-cccc-cccccccccccc"
    blocks: list[str] = []
    for i in range(1, 7):
        blocks.append(f"## User\n\nuser-{i}\n")
        blocks.append(f"## Assistant\n\nassistant-{i}\n")
        blocks.append("### Tool Shell\n\n```\nsecret-should-not-appear\n```\n")
    fetched = {
        "ok": True,
        "rowCount": 2,
        "hasOlder": True,
        "transcript": "\n".join(blocks),
        "rows": [
            {"kind": "user", "text": "user-6"},
            {"kind": "assistant", "text": "assistant-6"},
        ],
    }
    monkeypatch.setattr(
        "cursor_bridge.molten_transcript_export.fetch_molten_conversation_rows",
        lambda *_a, **_k: fetched,
    )
    out = export_molten_transcript(sid, gui_host="orion-node", max_messages=4)
    assert out["ok"] is True
    assert out["capped"] is True
    assert out["dialogue_total"] == 12
    assert out["message_count"] == 4
    data = json.loads(Path(out["path"]).read_text(encoding="utf-8"))
    assert data["meta"]["capped"] is True
    assert data["meta"]["dropped_oldest"] == 8
    assert data["meta"]["max_dialogue_messages"] == 4
    assert [m["content"] for m in data["messages"]] == [
        "user-5",
        "assistant-5",
        "user-6",
        "assistant-6",
    ]
    assert "secret-should-not-appear" not in Path(out["path"]).read_text(encoding="utf-8")
    assert "user-1" not in Path(out["path"]).read_text(encoding="utf-8")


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


_WAKE = "BRIDGE_WAKE thread=25974 turn=3 tab=9956603f-52bb-4aeb-92f1-6730e062c327 to=cursor from=cursor-sdk"


def _wake_fixture_fetch() -> dict:
    """Transcript with a wake-only user turn (tool section attached, as the writer does)."""
    md = (
        "## User\n\nreal question\n\n"
        "## Assistant\n\n### Plan\n\ndetails\n\n"
        f"## User\n\n{_WAKE}\n\n### Tool Mcp\n\n```\n{{\"a\":1}}\n```\n\n"
        f"## User\n\n{_WAKE}\nplus a real follow-up\n\n"
        "## Assistant\n\nfinal\n"
    )
    return {"ok": True, "transcript": md, "rows": []}


def test_wake_lines_dropped_from_user_turns_and_counted() -> None:
    from cursor_bridge.molten_transcript_export import dialogue_export_from_fetch

    messages, source, wake = dialogue_export_from_fetch(_wake_fixture_fetch())
    assert source == "molten.conversation.transcript"
    assert messages == [
        {"role": "user", "content": "real question"},
        {"role": "assistant", "content": "### Plan\n\ndetails"},
        {"role": "user", "content": "plus a real follow-up"},
        {"role": "assistant", "content": "final"},
    ]
    assert wake == {"wake_lines_dropped": 2, "wake_messages_dropped": 1}


def test_wake_lines_dropped_on_open_row_fallback() -> None:
    from cursor_bridge.molten_transcript_export import dialogue_export_from_fetch

    rows = [{"kind": "user", "text": _WAKE}, {"kind": "assistant", "text": "hi"}]
    messages, source, wake = dialogue_export_from_fetch({"ok": True, "rows": rows})
    assert source == "molten.conversation.open"
    assert messages == [{"role": "assistant", "content": "hi"}]
    assert wake["wake_messages_dropped"] == 1


def test_export_records_wake_counts_and_voice_gap(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("CORTEX_FILES_ROOT", str(tmp_path))
    sid = "dddddddd-dddd-dddd-dddd-dddddddddddd"
    fetched = _wake_fixture_fetch() | {
        "voice": {"ok": True, "calls": 2, "assistant_utterances": 7, "user_utterances": 4}
    }
    monkeypatch.setattr(
        "cursor_bridge.molten_transcript_export.fetch_molten_conversation_rows",
        lambda *_a, **_k: fetched,
    )
    out = export_molten_transcript(sid, gui_host=":8", max_messages=None, mailbox="24611")
    assert out["ok"] is True
    data = json.loads(Path(out["path"]).read_text(encoding="utf-8"))
    assert data["voice_only_turns_missing"] == 7
    assert data["meta"]["wake_lines_dropped"] == 2
    assert data["meta"]["wake_messages_dropped"] == 1
    assert "BRIDGE_WAKE" not in json.dumps(data["messages"])
    assert {m["role"] for m in data["messages"]} == {"user", "assistant"}


def test_voice_gap_is_unknown_not_zero_when_voice_store_unreadable() -> None:
    from cursor_bridge.molten_voice_wake import voice_only_turns_missing

    assert voice_only_turns_missing({}) is None
    assert voice_only_turns_missing({"voice": {"ok": False, "reason": "no_voice_bridge"}}) is None
    assert voice_only_turns_missing({"voice": {"ok": True, "assistant_utterances": 0}}) == 0
