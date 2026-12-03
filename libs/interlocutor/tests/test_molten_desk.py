"""Offline tests — Molten :8 interlocutor list and title-read."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from interlocutor.facade import execute_list, execute_read
from interlocutor.molten_list import _LIST_JS, list_molten_cursor_sync
from interlocutor.molten_read import normalize_molten_title, resolve_title_to_session
from interlocutor.targets import (
    DisplayCursorWindowTarget,
    resolve_molten_cursor_list_target,
    resolve_target,
)

pytestmark = pytest.mark.offline

_SID_A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
_SID_B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"


def test_display_8_cursor_parses_molten_target() -> None:
    resolved = resolve_target("display:8/cursor")
    assert isinstance(resolved, DisplayCursorWindowTarget)
    assert resolved.display == "8"
    assert resolved.app == "cursor"


def test_glass_agent_read_parse_unchanged() -> None:
    resolved = resolve_target(f"display:8/{_SID_A}/cursor")
    assert resolved.kind == "display_eight"  # type: ignore[union-attr]
    assert resolved.agent_id == _SID_A  # type: ignore[union-attr]
    assert resolved.app == "cursor"  # type: ignore[union-attr]


def test_list_js_uses_molten_id_fn_not_root_lister() -> None:
    assert "glassSidebarAgentId" in _LIST_JS
    assert "_list_root_sidebar_rows_js" not in _LIST_JS
    assert "data-sidebar-item-key" in _LIST_JS
    assert "agent-item__title" in _LIST_JS


def test_execute_list_display_8_cursor_empty_rows() -> None:
    with patch("interlocutor.molten_list.probe_molten_sidebar_rows_sync") as probe:
        probe.return_value = {"ok": True, "rows": []}
        with patch("interlocutor.molten_list._mailbox_by_session_id", return_value={}):
            out = execute_list(target="display:8/cursor")
    assert out["ok"] is True
    assert out["agents"] == []
    assert out["adapter"] == "molten_cursor"


def test_execute_list_display_9_unchanged() -> None:
    with patch("interlocutor.display_adapter.list_grok_window_sync") as list_fn:
        list_fn.return_value = {"ok": True, "agents": [{"name": "bot"}]}
        out = execute_list(target="display:9")
    assert out["ok"] is True
    list_fn.assert_called_once()


def test_list_joins_mailbox_by_session_id() -> None:
    target = DisplayCursorWindowTarget()
    with patch(
        "interlocutor.molten_list.probe_molten_sidebar_rows_sync",
        return_value={
            "ok": True,
            "rows": [{"title": "Orion Hop", "session_id": _SID_A}],
        },
    ):
        with patch(
            "interlocutor.molten_list._mailbox_by_session_id",
            return_value={_SID_A: "25759"},
        ):
            out = list_molten_cursor_sync(target)
    assert out["agents"][0]["mailbox"] == "25759"
    assert out["agents"][0]["mailbox_basis"] == "agent_bus.subscriptions"


def test_read_title_required() -> None:
    out = execute_read(target="display:8/cursor", title="  ")
    assert out["code"] == "title_required"


def test_read_not_found() -> None:
    with patch(
        "interlocutor.molten_read.probe_molten_sidebar_rows_sync",
        return_value={"ok": True, "rows": []},
    ):
        out = execute_read(target="display:8/cursor", title="Missing Tab")
    assert out["code"] == "not_found"


def test_read_ambiguous() -> None:
    rows = [
        {"title": "Dup", "session_id": _SID_A},
        {"title": "Dup", "session_id": _SID_B},
    ]
    out = resolve_title_to_session(rows, "Dup")
    assert out["code"] == "ambiguous"
    assert len(out["candidates"]) == 2


def test_read_exact_title_whitespace_normalized() -> None:
    rows = [{"title": "Orion   Hop", "session_id": _SID_A}]
    out = resolve_title_to_session(rows, " Orion Hop ")
    assert out["ok"] is True
    assert out["session_id"] == _SID_A
    assert normalize_molten_title(" Orion Hop ") == "Orion Hop"


def test_read_uses_gui_host_8_and_no_select() -> None:
    fetch_payload = {
        "ok": True,
        "rows": [{"kind": "user", "text": "hi", "status": "done"}],
        "hasOlder": False,
        "rowCount": 1,
    }
    with patch(
        "interlocutor.molten_read.probe_molten_sidebar_rows_sync",
        return_value={
            "ok": True,
            "rows": [{"title": "Tab One", "session_id": _SID_A}],
        },
    ):
        with patch(
            "interlocutor.molten_read.fetch_molten_conversation_rows",
            return_value=fetch_payload,
        ) as fetch_fn:
            with patch("cursor_bridge.chat_surface.select_sidebar_target") as select_fn:
                out = execute_read(target="display:8/cursor", title="Tab One")
    fetch_fn.assert_called_once_with(_SID_A, gui_host=":8")
    select_fn.assert_not_called()
    assert out["ok"] is True
    assert out["session_id"] == _SID_A
    assert out["adapter"] == "molten_cursor"


def test_read_latest_pair_and_gap_flags() -> None:
    fetched = {
        "ok": True,
        "rows": [
            {"kind": "user", "text": "old", "status": "done"},
            {"kind": "assistant", "text": "a1", "status": "done"},
            {"kind": "user", "text": "new", "status": "done"},
            {"kind": "assistant", "text": "a2", "status": "done"},
        ],
        "transcript": (
            "**User**\nold\n\n**Assistant**\na1\n\n**User**\nnew\n\n**Assistant**\na2"
        ),
        "hasOlder": True,
        "rowCount": 4,
    }
    with patch(
        "interlocutor.molten_read.probe_molten_sidebar_rows_sync",
        return_value={
            "ok": True,
            "rows": [{"title": "T", "session_id": _SID_A}],
        },
    ):
        with patch(
            "interlocutor.molten_read.fetch_molten_conversation_rows",
            return_value=fetched,
        ):
            out = execute_read(target="display:8/cursor", title="T", coverage="latest")
    assert out["coverage"] == "latest"
    assert out["coverage_gap"] is True
    assert out["has_older"] is True
    roles = [m["role"] for m in out["messages"]]
    assert roles == ["user", "assistant"]
    assert out["messages"][0]["content"] == "new"
    assert out["messages"][1]["content"] == "a2"


def test_read_pagination_after_turn() -> None:
    fetched = {
        "ok": True,
        "rows": [{"kind": "user", "text": f"u{i}", "status": "done"} for i in range(5)],
        "transcript": "\n\n".join(f"**User**\nu{i}" for i in range(5)),
        "hasOlder": False,
    }
    with patch(
        "interlocutor.molten_read.probe_molten_sidebar_rows_sync",
        return_value={
            "ok": True,
            "rows": [{"title": "Paged", "session_id": _SID_A}],
        },
    ):
        with patch(
            "interlocutor.molten_read.fetch_molten_conversation_rows",
            return_value=fetched,
        ):
            out = execute_read(
                target="display:8/cursor",
                title="Paged",
                coverage="from_turn",
                after_turn=1,
                limit=2,
            )
    assert out["ok"] is True
    assert len(out["messages"]) == 2
    assert out["covered_range"]["from_index"] == 2


def test_resolve_molten_list_rejects_non_cursor_grammar() -> None:
    out = resolve_molten_cursor_list_target("display:8/some-agent")
    assert out.code == "unsupported_target"  # type: ignore[union-attr]
