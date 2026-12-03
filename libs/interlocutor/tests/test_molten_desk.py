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


# --- Slice 2: Molten steer ---


def test_steer_title_required_before_reserve() -> None:
    from interlocutor.facade import execute_steer
    from interlocutor import idempotency

    idempotency.clear_for_tests()
    out = execute_steer(
        target="display:8/cursor",
        text="hello",
        idempotency_key="k-title",
        title="  ",
    )
    assert out["code"] == "title_required"
    decision = idempotency.reserve(
        target="display:8/cursor",
        idempotency_key="k-title",
        text="hello",
        voice="self",
        title="  ",
    )
    assert decision.get("action") == "proceed"


def test_steer_operator_relay_gate() -> None:
    from interlocutor.facade import execute_steer

    out = execute_steer(
        target="display:8/cursor",
        text="hi",
        title="Tab",
        voice="operator_relay",
    )
    assert out["code"] == "watermark_missing_authorization"


def test_canonical_target_title_scoped_no_collision() -> None:
    from interlocutor import idempotency

    a = idempotency.canonical_target("display:8/cursor", title="Tab A")
    b = idempotency.canonical_target("display:8/cursor", title="Tab B")
    assert a != b
    assert a.endswith("#title=Tab A")


def test_molten_receipt_delivered_alone_not_verified() -> None:
    from interlocutor import idempotency

    receipt = {
        "ok": True,
        "adapter": "molten_cursor",
        "delivered": True,
        "commit_verified": False,
    }
    assert idempotency.is_verified_steer_receipt(receipt) is False
    receipt["commit_verified"] = True
    assert idempotency.is_verified_steer_receipt(receipt) is True


def test_steer_no_glass_paste() -> None:
    from interlocutor.facade import execute_steer

    rows = [{"title": "T", "session_id": _SID_A}]
    fetch_n = {"n": 0}

    def fake_fetch(sid: str, *, gui_host: str = ":8") -> dict:
        fetch_n["n"] += 1
        if fetch_n["n"] == 1:
            return {"ok": True, "rows": [], "transcript": "", "hasOlder": False}
        return {
            "ok": True,
            "rows": [{"kind": "user", "text": "steer body", "status": "done"}],
            "transcript": "**User**\nsteer body",
            "hasOlder": False,
        }

    def fake_dialogue(fetched: dict) -> tuple:
        if fetched.get("transcript"):
            return (
                [{"role": "user", "content": "steer body"}],
                "molten.conversation.transcript",
            )
        return [], "molten.conversation.open"

    with patch(
        "interlocutor.molten_steer.probe_molten_sidebar_rows_sync",
        return_value={"ok": True, "rows": rows},
    ):
        with patch(
            "interlocutor.molten_steer.fetch_molten_conversation_rows",
            side_effect=fake_fetch,
        ):
            with patch(
                "interlocutor.molten_steer.dialogue_messages_from_fetch",
                side_effect=fake_dialogue,
            ):
                with patch(
                    "interlocutor.molten_steer._eval_expression_sync",
                    return_value={"ok": True, "delivered": True, "transport": "link_bridges"},
                ):
                    with patch(
                        "cursor_bridge.electron_chat_relay.paste_endpoint_message"
                    ) as paste_fn:
                        with patch(
                            "cursor_bridge.operator_paste.deliver_operator_paste"
                        ) as op_paste:
                            out = execute_steer(
                                target="display:8/cursor",
                                title="T",
                                text="steer body",
                            )
    paste_fn.assert_not_called()
    op_paste.assert_not_called()
    assert out.get("adapter") == "molten_cursor"
    assert out.get("commit_verified") is True


def test_steer_preclick_clear_not_found() -> None:
    from interlocutor import idempotency
    from interlocutor.facade import execute_steer

    idempotency.clear_for_tests()
    with patch(
        "interlocutor.molten_steer.probe_molten_sidebar_rows_sync",
        return_value={"ok": True, "rows": []},
    ):
        execute_steer(
            target="display:8/cursor",
            title="Missing",
            text="x",
            idempotency_key="nf",
        )
        second = idempotency.reserve(
            target="display:8/cursor",
            idempotency_key="nf",
            text="x",
            voice="self",
            title="Missing",
        )
    assert second.get("action") == "proceed"


def test_steer_target_mismatch_pre_send() -> None:
    from interlocutor.molten_steer import steer_molten_cursor_sync
    from interlocutor.targets import DisplayCursorWindowTarget

    target = DisplayCursorWindowTarget()
    calls = {"n": 0}

    def probe(*_a: object, **_k: object) -> dict:
        calls["n"] += 1
        sid = _SID_A if calls["n"] == 1 else _SID_B
        return {"ok": True, "rows": [{"title": "T", "session_id": sid}]}

    with patch("interlocutor.molten_steer.probe_molten_sidebar_rows_sync", side_effect=probe):
        with patch(
            "interlocutor.molten_steer.fetch_molten_conversation_rows",
            return_value={
                "ok": True,
                "rows": [],
                "transcript": "",
                "hasOlder": False,
            },
        ):
            with patch(
                "interlocutor.molten_steer.dialogue_messages_from_fetch",
                return_value=([], "molten.conversation.open"),
            ):
                out = steer_molten_cursor_sync(
                    target, title="T", body="hello", voice="self"
                )
    assert out["code"] == "target_mismatch"


def test_steer_baseline_blocks_false_verify_on_repeat_text() -> None:
    from interlocutor.molten_steer import steer_molten_cursor_sync
    from interlocutor.targets import DisplayCursorWindowTarget

    body = "repeat"
    dialogue = [{"role": "user", "content": body}, {"role": "user", "content": body}]

    with patch(
        "interlocutor.molten_steer.probe_molten_sidebar_rows_sync",
        return_value={"ok": True, "rows": [{"title": "T", "session_id": _SID_A}]},
    ):
        with patch(
            "interlocutor.molten_steer.fetch_molten_conversation_rows",
            return_value={"ok": True, "rows": [], "transcript": "", "hasOlder": False},
        ):
            with patch(
                "interlocutor.molten_steer.dialogue_messages_from_fetch",
                return_value=(dialogue, "molten.conversation.transcript"),
            ):
                with patch(
                    "interlocutor.molten_steer._eval_expression_sync",
                    return_value={"ok": True, "delivered": True},
                ):
                    out = steer_molten_cursor_sync(
                        DisplayCursorWindowTarget(),
                        title="T",
                        body=body,
                        voice="self",
                    )
    assert out["baseline_match_count"] == 2
    assert out["commit_verified"] is False


def test_steer_unknown_blocks_retry() -> None:
    from interlocutor import idempotency
    from interlocutor.facade import execute_steer

    idempotency.clear_for_tests()
    rows = [{"title": "T", "session_id": _SID_A}]

    with patch(
        "interlocutor.molten_steer.probe_molten_sidebar_rows_sync",
        return_value={"ok": True, "rows": rows},
    ):
        with patch(
            "interlocutor.molten_steer.fetch_molten_conversation_rows",
            return_value={"ok": True, "rows": [], "transcript": "", "hasOlder": False},
        ):
            with patch(
                "interlocutor.molten_steer.dialogue_messages_from_fetch",
                return_value=([], "molten.conversation.open"),
            ):
                with patch(
                    "interlocutor.molten_steer._eval_expression_sync",
                    return_value={"ok": True, "delivered": True},
                ):
                    execute_steer(
                        target="display:8/cursor",
                        title="T",
                        text="new text",
                        idempotency_key="unk",
                    )
                    second = execute_steer(
                        target="display:8/cursor",
                        title="T",
                        text="new text",
                        idempotency_key="unk",
                    )
    assert second["code"] == "idempotency_unknown"


def test_reconcile_promote_and_clear() -> None:
    from interlocutor import idempotency

    idempotency.clear_for_tests()
    idempotency.reserve(
        target="display:8/cursor",
        idempotency_key="rk",
        text="promote me",
        voice="self",
        title="T",
    )
    idempotency.settle(
        target="display:8/cursor",
        idempotency_key="rk",
        text="promote me",
        voice="self",
        title="T",
        receipt={
            "ok": False,
            "adapter": "molten_cursor",
            "session_id": _SID_A,
            "baseline_match_count": 0,
            "steer_text": "promote me",
            "delivered": True,
        },
    )
    promoted = idempotency.reconcile_after_read(
        session_id=_SID_A,
        messages=[{"role": "user", "content": "promote me"}],
    )
    assert promoted[0]["action"] == "promoted"
    assert idempotency.lookup(
        target="display:8/cursor", idempotency_key="rk", title="T"
    ) is not None

    idempotency.reserve(
        target="display:8/cursor",
        idempotency_key="ck",
        text="gone",
        voice="self",
        title="T",
    )
    idempotency.settle(
        target="display:8/cursor",
        idempotency_key="ck",
        text="gone",
        voice="self",
        title="T",
        receipt={
            "ok": False,
            "adapter": "molten_cursor",
            "session_id": _SID_A,
            "baseline_match_count": 0,
            "steer_text": "gone",
            "delivered": True,
        },
    )
    cleared = idempotency.reconcile_after_read(
        session_id=_SID_A,
        messages=[{"role": "assistant", "content": "no user copy"}],
    )
    assert any(e["action"] == "cleared" for e in cleared)
    assert idempotency.reserve(
        target="display:8/cursor",
        idempotency_key="ck",
        text="gone",
        voice="self",
        title="T",
    ).get("action") == "proceed"


def _molten_steer_patches(rows: list[dict], *, fetch_side_effect, send_res: dict):
    return (
        patch(
            "interlocutor.molten_steer.probe_molten_sidebar_rows_sync",
            return_value={"ok": True, "rows": rows},
        ),
        patch(
            "interlocutor.molten_steer.fetch_molten_conversation_rows",
            side_effect=fetch_side_effect,
        ),
        patch(
            "interlocutor.molten_steer._eval_expression_sync",
            return_value=send_res,
        ),
    )


def test_steer_delayed_commit_within_poll_window() -> None:
    from interlocutor.facade import execute_steer
    from interlocutor import idempotency

    idempotency.clear_for_tests()
    body = "late commit"
    rows = [{"title": "T", "session_id": _SID_A}]
    post_attempt = {"n": 0}
    sleeper_calls: list[float] = []

    def fake_fetch(sid: str, *, gui_host: str = ":8") -> dict:
        post_attempt["n"] += 1
        if post_attempt["n"] <= 3:
            return {"ok": True, "rows": [], "transcript": "", "hasOlder": False}
        return {
            "ok": True,
            "rows": [{"kind": "user", "text": body, "status": "done"}],
            "transcript": f"**User**\n{body}",
            "hasOlder": False,
        }

    def fake_sleeper(seconds: float) -> None:
        sleeper_calls.append(seconds)

    p_probe, p_fetch, p_send = _molten_steer_patches(
        rows,
        fetch_side_effect=fake_fetch,
        send_res={"ok": True, "delivered": True, "transport": "link_bridges"},
    )
    with p_probe, p_fetch, p_send, patch(
        "interlocutor.molten_steer._confirm_sleeper", side_effect=fake_sleeper
    ):
        out = execute_steer(
            target="display:8/cursor",
            title="T",
            text=body,
            idempotency_key="delayed",
        )
    assert out["code"] == "committed"
    assert out["commit_verified"] is True
    assert out["post_match_count"] == 1
    assert sleeper_calls == [0.5, 0.5]


def test_steer_no_commit_in_window_tombstones_unknown() -> None:
    from interlocutor.facade import execute_steer
    from interlocutor import idempotency

    idempotency.clear_for_tests()
    rows = [{"title": "T", "session_id": _SID_A}]
    empty = {"ok": True, "rows": [], "transcript": "", "hasOlder": False}

    def baseline_then_empty(sid: str, *, gui_host: str = ":8") -> dict:
        return empty

    p_probe, p_fetch, p_send = _molten_steer_patches(
        rows,
        fetch_side_effect=baseline_then_empty,
        send_res={"ok": True, "delivered": True},
    )
    with p_probe, p_fetch, p_send, patch("interlocutor.molten_steer._confirm_sleeper"):
        out = execute_steer(
            target="display:8/cursor",
            title="T",
            text="never lands",
            idempotency_key="nocommit",
        )
        second = execute_steer(
            target="display:8/cursor",
            title="T",
            text="never lands",
            idempotency_key="nocommit",
        )
    assert out["code"] == "delivery_unconfirmed"
    assert out["delivered"] is True
    assert second["code"] == "idempotency_unknown"


def test_steer_same_key_duplicate_after_window_commit() -> None:
    from interlocutor.facade import execute_steer
    from interlocutor import idempotency

    idempotency.clear_for_tests()
    body = "dup body"
    rows = [{"title": "T", "session_id": _SID_A}]
    committed = {
        "ok": True,
        "rows": [{"kind": "user", "text": body, "status": "done"}],
        "transcript": f"**User**\n{body}",
        "hasOlder": False,
    }
    n = {"c": 0}

    def fetch_fn(sid: str, *, gui_host: str = ":8") -> dict:
        n["c"] += 1
        if n["c"] == 1:
            return {"ok": True, "rows": [], "transcript": "", "hasOlder": False}
        return committed

    p_probe, p_fetch, p_send = _molten_steer_patches(
        rows,
        fetch_side_effect=fetch_fn,
        send_res={"ok": True, "delivered": True},
    )
    with p_probe, p_fetch, p_send, patch("interlocutor.molten_steer._confirm_sleeper"):
        first = execute_steer(
            target="display:8/cursor",
            title="T",
            text=body,
            idempotency_key="dupk",
        )
        second = execute_steer(
            target="display:8/cursor",
            title="T",
            text=body,
            idempotency_key="dupk",
        )
    assert first["commit_verified"] is True
    assert second.get("duplicate") is True


def test_reconcile_partial_read_does_not_clear_unknown() -> None:
    from interlocutor import idempotency

    idempotency.clear_for_tests()
    idempotency.reserve(
        target="display:8/cursor",
        idempotency_key="partial",
        text="still unknown",
        voice="self",
        title="T",
    )
    idempotency.settle(
        target="display:8/cursor",
        idempotency_key="partial",
        text="still unknown",
        voice="self",
        title="T",
        receipt={
            "ok": False,
            "adapter": "molten_cursor",
            "session_id": _SID_A,
            "baseline_match_count": 0,
            "steer_text": "still unknown",
            "delivered": True,
        },
    )
    events = idempotency.reconcile_after_read(
        session_id=_SID_A,
        messages=[{"role": "assistant", "content": "nope"}],
        read_complete=False,
    )
    assert events == []
    assert (
        idempotency.reserve(
            target="display:8/cursor",
            idempotency_key="partial",
            text="still unknown",
            voice="self",
            title="T",
        ).get("action")
        == "tombstone"
    )


def test_steer_display_8_session_id_uses_molten_path() -> None:
    from interlocutor import idempotency
    from interlocutor.facade import execute_steer

    idempotency.clear_for_tests()
    body = "session-id steer body"
    rows = [{"title": "T", "session_id": _SID_A}]

    with patch(
        "interlocutor.display_adapter.steer_display_sync",
        side_effect=AssertionError("must not use Glass paste path"),
    ):
        with patch(
            "interlocutor.molten_steer.probe_molten_sidebar_rows_sync",
            return_value={"ok": True, "rows": rows},
        ):
            with patch(
                "interlocutor.molten_steer.fetch_molten_conversation_rows",
                side_effect=[
                    {"ok": True, "rows": [], "transcript": "", "hasOlder": False},
                    {
                        "ok": True,
                        "rows": [{"kind": "user", "text": body, "status": "done"}],
                        "transcript": f"**User**\n{body}",
                        "hasOlder": False,
                    },
                ],
            ):
                with patch(
                    "interlocutor.molten_steer.dialogue_messages_from_fetch",
                    side_effect=[
                        ([], "molten.conversation.open"),
                        (
                            [{"role": "user", "content": body}],
                            "molten.conversation.transcript",
                        ),
                    ],
                ):
                    with patch(
                        "interlocutor.molten_steer._eval_expression_sync",
                        return_value={"ok": True, "delivered": True},
                    ):
                        out = execute_steer(
                            target=f"display:8/{_SID_A}/cursor",
                            text=body,
                        )
    assert out["adapter"] == "molten_cursor"
    assert out["commit_verified"] is True
    assert out["session_id"] == _SID_A


def test_steer_session_id_absent_refuses_before_send() -> None:
    from interlocutor.facade import execute_steer

    with patch(
        "interlocutor.molten_steer.probe_molten_sidebar_rows_sync",
        return_value={"ok": True, "rows": []},
    ):
        out = execute_steer(
            target=f"display:8/{_SID_A}/cursor",
            text="nope",
        )
    assert out["code"] == "target_absent"
    assert out.get("delivered") is False


def test_steer_session_id_duplicate_returns_receipt() -> None:
    from interlocutor import idempotency
    from interlocutor.facade import execute_steer

    idempotency.clear_for_tests()
    body = "dup steer"
    rows = [{"title": "T", "session_id": _SID_A}]
    receipt = {
        "ok": True,
        "adapter": "molten_cursor",
        "commit_verified": True,
        "delivered": True,
        "session_id": _SID_A,
    }

    with patch(
        "interlocutor.molten_steer.probe_molten_sidebar_rows_sync",
        return_value={"ok": True, "rows": rows},
    ):
        with patch(
            "interlocutor.molten_steer.fetch_molten_conversation_rows",
            return_value={"ok": True, "rows": [], "transcript": "", "hasOlder": False},
        ):
            with patch(
                "interlocutor.molten_steer.dialogue_messages_from_fetch",
                return_value=([], "molten.conversation.open"),
            ):
                with patch(
                    "interlocutor.molten_steer._eval_expression_sync",
                    return_value={"ok": True, "delivered": True},
                ):
                    with patch(
                        "interlocutor.molten_steer._molten_send_and_confirm_commit",
                        return_value=receipt,
                    ):
                        first = execute_steer(
                            target=f"display:8/{_SID_A}/cursor",
                            text=body,
                            idempotency_key="sid-dup",
                        )
    assert first["commit_verified"] is True
    second = execute_steer(
        target=f"display:8/{_SID_A}/cursor",
        text=body,
        idempotency_key="sid-dup",
    )
    assert second.get("duplicate") is True
    assert second["commit_verified"] is True


def test_delayed_confirm_unconfirmed_read_promote_replay_harness() -> None:
    """Focused 25793 proof: row hidden during confirm → read promotes → duplicate replay."""
    from interlocutor import idempotency
    from interlocutor.facade import execute_read, execute_steer

    idempotency.clear_for_tests()
    marker = "ulg-molten-proof-25792 exact-session commit"
    idem_key = "ulg-proof-25793-delayed-proof-harness"
    message_id = "harness-msg-25793-delayed-confirm"
    target = f"display:8/{_SID_A}/cursor"
    rows = [{"title": "25793 scratch harness", "session_id": _SID_A}]
    empty = {"ok": True, "rows": [], "transcript": "", "hasOlder": False}
    committed = {
        "ok": True,
        "rows": [{"kind": "user", "text": marker, "status": "done"}],
        "transcript": f"**User**\n{marker}",
        "hasOlder": False,
    }
    phase = {"expose": False}
    send_calls = {"n": 0}

    def fetch_fn(sid: str, *, gui_host: str = ":8") -> dict:
        if not phase["expose"]:
            return empty
        return committed

    def send_fn(*_a, **_k):
        send_calls["n"] += 1
        return {
            "ok": True,
            "delivered": True,
            "transport": "link_bridges",
            "message_id": message_id,
        }

    def dialogue_from_fetch(_fetched):
        if phase["expose"]:
            return (
                [{"role": "user", "content": marker}],
                "molten.conversation.transcript",
            )
        return ([], "molten.conversation.open")

    with (
        patch(
            "interlocutor.molten_steer.probe_molten_sidebar_rows_sync",
            return_value={"ok": True, "rows": rows},
        ),
        patch(
            "interlocutor.molten_steer.fetch_molten_conversation_rows",
            side_effect=fetch_fn,
        ),
        patch(
            "interlocutor.molten_read.fetch_molten_conversation_rows",
            side_effect=fetch_fn,
        ),
        patch(
            "interlocutor.molten_read.probe_molten_sidebar_rows_sync",
            return_value={"ok": True, "rows": rows},
        ),
        patch("interlocutor.molten_steer._eval_expression_sync", side_effect=send_fn),
        patch("interlocutor.molten_steer._confirm_sleeper"),
        patch(
            "interlocutor.molten_steer.dialogue_messages_from_fetch",
            side_effect=dialogue_from_fetch,
        ),
        patch(
            "interlocutor.molten_read.dialogue_messages_from_fetch",
            side_effect=dialogue_from_fetch,
        ),
    ):
        first = execute_steer(
            target=target,
            text=marker,
            voice="self",
            idempotency_key=idem_key,
        )
        assert first["code"] == "delivery_unconfirmed"
        assert first["commit_verified"] is False
        assert first.get("delivered") is True
        assert first.get("message_id") == message_id
        assert send_calls["n"] == 1

        phase["expose"] = True
        read_out = execute_read(target=target, coverage="latest", limit=10)
        assert read_out["ok"] is True
        promoted = idempotency.lookup(target=target, idempotency_key=idem_key)
        assert promoted is not None
        assert promoted.get("commit_verified") is True
        assert promoted.get("message_id") == message_id

        second = execute_steer(
            target=target,
            text=marker,
            voice="self",
            idempotency_key=idem_key,
        )
        assert second.get("duplicate") is True
        assert second.get("message_id") == message_id
        assert send_calls["n"] == 1

        user_marker_rows = sum(
            1
            for m in read_out.get("messages") or []
            if m.get("role") == "user" and marker in str(m.get("content") or "")
        )
        assert user_marker_rows == 1
