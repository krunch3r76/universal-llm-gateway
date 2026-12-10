"""Facade routing and pass-through tests."""

from __future__ import annotations

import asyncio
import threading
from unittest.mock import AsyncMock, patch

import pytest
from chat_harvest.models import ClassifyRefuse
from interlocutor import display_adapter, idempotency
from interlocutor.facade import execute_read, execute_steer
from interlocutor.targets import (
    MAESTRO_COWORK_PARENT_THREAD,
    DisplayEightTarget,
    resolve_target,
)

pytestmark = pytest.mark.offline

_DISPLAY_TARGET = "display:8/test-agent"


@pytest.fixture(autouse=True)
def _clear_idempotency() -> None:
    idempotency.clear_for_tests()


def test_read_meta_refusal_names_target_display() -> None:
    out = execute_read(target="display:9/agent-1", coverage="meta")
    assert out["ok"] is False
    assert out["code"] == "capability_unsupported"
    assert ":9" in out["reason"]
    assert ":8" not in out["reason"]
    assert out["display"] == "9"


def test_read_meta_refusal_on_display_8_unchanged() -> None:
    out = execute_read(target="display:8/agent-1", coverage="meta")
    assert out["reason"] == "display :8 supports coverage=latest only (got 'meta')"
    assert out["display"] == "8"


def test_read_latest_carries_display() -> None:
    with patch(
        "interlocutor.display_adapter.read_endpoint_turn", new_callable=AsyncMock
    ) as read_turn:
        read_turn.return_value = {"ok": True, "latest_message": "hi"}
        out = execute_read(target="display:9/agent-1", coverage="latest")
    assert out["ok"] is True
    assert out["adapter"] == "display_eight"
    assert out["coverage"] == "latest"
    assert out["latest_message"] == "hi"
    assert out["display"] == "9"


def test_read_latest_forwards_empty_basis_and_generating() -> None:
    with patch(
        "interlocutor.display_adapter.read_endpoint_turn", new_callable=AsyncMock
    ) as read_turn:
        read_turn.return_value = {
            "ok": True,
            "latest_message": "",
            "generating": True,
            "empty_basis": "pending_no_messages",
            "recent_messages": [],
            "latest_fingerprint": "",
            "active_agent_id": "a1",
            "active_title": "lane",
            "endpoint": ":9:a1",
        }
        out = execute_read(target="display:9/agent-1", coverage="latest")
    assert out["generating"] is True
    assert out["empty_basis"] == "pending_no_messages"


def test_read_latest_forwards_role_labelled_message_turns() -> None:
    with patch(
        "interlocutor.display_adapter.read_endpoint_turn", new_callable=AsyncMock
    ) as read_turn:
        read_turn.return_value = {
            "ok": True,
            "latest_message": "TEAL-79-LARCH",
            "generating": False,
            "empty_basis": "messages_present",
            "recent_messages": ["U-MARKER", "progress…", "TEAL-79-LARCH"],
            "message_turns": [
                {"role": "user", "text": "U-MARKER"},
                {"role": "assistant", "text": "progress…"},
                {"role": "assistant", "text": "TEAL-79-LARCH"},
                {"role": "tool", "text": "drop-me"},
                {"role": "assistant", "text": ""},
            ],
            "latest_fingerprint": "abc",
            "active_agent_id": "a1",
            "active_title": "Orion scratch",
            "endpoint": ":8:a1",
        }
        out = execute_read(target="display:8/agent-1", coverage="latest")
    assert out["empty_basis"] == "messages_present"
    assert out["message_turns"] == [
        {"role": "user", "text": "U-MARKER"},
        {"role": "assistant", "text": "progress…"},
        {"role": "assistant", "text": "TEAL-79-LARCH"},
    ]


def test_read_display_empty_basis_discriminates_pending_extractor_empty() -> None:
    target = DisplayEightTarget(display="8", agent_id="agent-1")
    cases = [
        (
            {
                "ok": True,
                "generating": True,
                "empty_basis": "pending_no_messages",
                "recent_messages": [],
            },
            "pending_no_messages",
        ),
        (
            {
                "ok": True,
                "generating": False,
                "empty_basis": "extractor_miss",
                "recent_messages": [],
            },
            "extractor_miss",
        ),
        (
            {
                "ok": True,
                "generating": False,
                "empty_basis": "empty_conversation",
                "recent_messages": [],
            },
            "empty_conversation",
        ),
    ]
    for snap, expected in cases:
        with patch(
            "interlocutor.display_adapter.read_endpoint_turn", new_callable=AsyncMock
        ) as read_turn:
            read_turn.return_value = snap
            out = asyncio.run(display_adapter.read_display_latest(target))
        assert out["empty_basis"] == expected
        assert out["generating"] is snap["generating"]

    with patch(
        "interlocutor.display_adapter.read_endpoint_turn", new_callable=AsyncMock
    ) as read_turn:
        read_turn.return_value = {"ok": False, "code": "no_active_chat"}
        out = execute_read(target="display:9/agent-1", coverage="latest")
    assert out["ok"] is False
    assert out["code"] == "no_active_chat"
    assert out["display"] == "9"


def test_steer_success_on_display_9_carries_display_and_replays() -> None:
    with patch(
        "cursor_bridge.electron_chat_relay.paste_endpoint_message",
        new_callable=AsyncMock,
    ) as paste:
        paste.return_value = {
            "ok": True,
            "delivered": True,
            "pasted": True,
            "message": "once",
            "display": ":9",
        }
        first = execute_steer(
            target="display:9/agent-1", text="once", idempotency_key="k9"
        )
        second = execute_steer(
            target="display:9/agent-1", text="once", idempotency_key="k9"
        )
    assert first["ok"] is True
    assert first["adapter"] == "display_eight"
    assert first["display"] == "9"
    assert second.get("duplicate") is True
    assert second["display"] == "9"
    assert paste.await_count == 1


def test_is_verified_steer_receipt_ignores_display_field() -> None:
    base = {"adapter": "display_eight", "display": "9"}
    assert idempotency.is_verified_steer_receipt(
        {**base, "ok": True, "delivered": True, "pasted": True}
    )
    assert not idempotency.is_verified_steer_receipt({**base, "ok": True})
    assert not idempotency.is_verified_steer_receipt(
        {**base, "ok": True, "delivered": True, "pasted": False}
    )


def test_display_adapter_refusals_carry_display() -> None:
    target = DisplayEightTarget(display="9", agent_id="a")
    out = display_adapter.steer_display_sync(
        target,
        text="",
        voice="self",
        grant=None,
        authorization_source=None,
        scope=None,
    )
    assert out["code"] == "text_required"
    assert out["display"] == "9"

    sel = asyncio.run(
        display_adapter.select_display_target(
            DisplayEightTarget(display="9", app="cursor", agent_id="a")
        )
    )
    assert sel["code"] == "unsupported_app"
    assert sel["adapter"] == "display_eight"
    assert sel["display"] == "9"

    with patch(
        "cursor_bridge.grok_agent_ops.retire_grok_agent", return_value={"ok": True}
    ):
        retired = display_adapter.retire_grok_agent_sync(target)
    assert retired["adapter"] == "display_eight"
    assert retired["op"] == "retire"
    assert retired["display"] == "9"


def test_maestro_target_resolves_to_cowork_house_12286() -> None:
    resolved = resolve_target("maestro")
    assert not isinstance(resolved, ClassifyRefuse)
    assert resolved.kind == "cowork_maestro"  # type: ignore[union-attr]
    assert resolved.parent_thread == MAESTRO_COWORK_PARENT_THREAD  # type: ignore[union-attr]


def test_read_passes_after_turn_unchanged() -> None:
    with patch("interlocutor.facade.cowork_adapter.harvest") as harvest:
        harvest.return_value = {"ok": True}
        execute_read(target="maestro", after_turn=7)
        harvest.assert_called_once()
        assert harvest.call_args.kwargs["after_turn"] == 7


def test_steer_operator_relay_refuses_without_authorization() -> None:
    out = execute_steer(
        target="maestro",
        text="hi",
        voice="operator_relay",
        grant="operator",
        authorization_source="",
    )
    assert out["ok"] is False
    assert out["code"] == "watermark_missing_authorization"


def test_steer_text_uri_resolves_before_idempotency() -> None:
    with (
        patch("interlocutor.text_body.resolve_interlocutor_text") as resolve,
        patch("interlocutor.facade.display_adapter.steer_display_sync") as steer,
    ):
        resolve.return_value = {"ok": True, "body": "from-uri"}
        steer.return_value = {"ok": True, "delivered": True}
        out = execute_steer(
            target="display:8/agent-1",
            text="",
            text_uri="cortex://notes/tmp/x.md",
        )
        assert out["ok"] is True
        resolve.assert_called_once()
        assert steer.call_args.kwargs["text"] == "from-uri"


def test_steer_self_voice_does_not_watermark_display_paste() -> None:
    with patch("interlocutor.facade.display_adapter.steer_display_sync") as steer:
        steer.return_value = {"ok": True, "watermarked": False, "voice": "self"}
        out = execute_steer(
            target="display:8/agent-1",
            text="plain",
            voice="self",
        )
        assert out["ok"] is True
        assert steer.call_args.kwargs["voice"] == "self"


def test_idempotency_returns_duplicate_receipt() -> None:
    with patch("interlocutor.facade.cowork_adapter.followup") as followup:
        followup.return_value = {"ok": True, "receipt": "first"}
        first = execute_steer(
            target="maestro",
            text="once",
            idempotency_key="k1",
        )
        second = execute_steer(
            target="maestro",
            text="once",
            idempotency_key="k1",
        )
        assert first.get("duplicate") is not True
        assert second.get("duplicate") is True
        assert followup.call_count == 1


def test_refusal_is_classify_refuse_shape() -> None:
    out = execute_steer(target="", text="x")
    assert out["ok"] is False
    assert "code" in out and "reason" in out


def test_steer_display_unverified_inner_failure_is_outer_ok_false_not_cached() -> None:
    """Inner paste failure without verified delivery must not cache as success."""
    with patch(
        "cursor_bridge.electron_chat_relay.paste_endpoint_message",
        new_callable=AsyncMock,
    ) as paste:
        paste.return_value = {
            "ok": False,
            "code": "composer_text_mismatch",
            "reason": "composer_text_mismatch",
            "pasted": False,
            "delivered": False,
        }
        out = execute_steer(
            target=_DISPLAY_TARGET,
            text="hello",
            idempotency_key="idem-mismatch",
        )
    assert out["ok"] is False
    assert out["code"] == "composer_text_mismatch"
    assert (
        idempotency.lookup(target=_DISPLAY_TARGET, idempotency_key="idem-mismatch")
        is None
    )


def test_steer_same_key_fail_then_retry_invokes_send_twice() -> None:
    """Failed idempotency key must not block a later retry from calling paste again."""
    with patch(
        "cursor_bridge.electron_chat_relay.paste_endpoint_message",
        new_callable=AsyncMock,
    ) as paste:
        paste.side_effect = [
            {
                "ok": False,
                "code": "composer_text_mismatch",
                "reason": "composer_text_mismatch",
                "pasted": False,
                "delivered": False,
            },
            {
                "ok": True,
                "delivered": True,
                "pasted": True,
                "message": "hello",
            },
        ]
        first = execute_steer(
            target=_DISPLAY_TARGET, text="hello", idempotency_key="retry-key"
        )
        second = execute_steer(
            target=_DISPLAY_TARGET, text="hello", idempotency_key="retry-key"
        )
    assert first["ok"] is False
    assert second["ok"] is True
    assert paste.await_count == 2


def test_steer_click_timeout_not_cached() -> None:
    with patch(
        "cursor_bridge.electron_chat_relay.paste_endpoint_message",
        new_callable=AsyncMock,
    ) as paste:
        paste.return_value = {
            "ok": False,
            "code": "cdp_eval_timeout",
            "reason": "cdp_eval_timeout",
            "pasted": False,
            "delivered": False,
            "clicked_unknown": True,
            "retryable": False,
        }
        out = execute_steer(
            target=_DISPLAY_TARGET,
            text="hello",
            idempotency_key="timeout-key",
        )
    assert out["ok"] is False
    assert out.get("retryable") is False
    assert (
        idempotency.lookup(target=_DISPLAY_TARGET, idempotency_key="timeout-key")
        is None
    )


def test_preseeded_bad_ok_true_inner_false_does_not_replay_success() -> None:
    idempotency.remember(
        target=_DISPLAY_TARGET,
        idempotency_key="bad-seed",
        receipt={
            "ok": True,
            "adapter": "display_eight",
            "result": {"ok": False, "reason": "composer_text_mismatch"},
        },
    )
    with patch(
        "cursor_bridge.electron_chat_relay.paste_endpoint_message",
        new_callable=AsyncMock,
    ) as paste:
        paste.return_value = {
            "ok": True,
            "delivered": True,
            "pasted": True,
            "message": "hello",
        }
        out = execute_steer(
            target=_DISPLAY_TARGET, text="hello", idempotency_key="bad-seed"
        )
    assert out.get("duplicate") is not True
    assert out["ok"] is True
    paste.assert_awaited_once()


def test_steer_active_agent_id_hop_refuses_paste() -> None:
    with patch(
        "cursor_bridge.electron_chat_relay.paste_endpoint_message",
        new_callable=AsyncMock,
    ) as paste:
        paste.return_value = {
            "ok": False,
            "code": "target_mismatch",
            "reason": "target_mismatch",
            "pasted": False,
            "delivered": False,
        }
        out = execute_steer(target=_DISPLAY_TARGET, text="hop check")
    assert out["ok"] is False
    assert out["code"] == "target_mismatch"
    paste.assert_awaited_once()


def test_steer_verified_success_replays_with_duplicate() -> None:
    with patch(
        "cursor_bridge.electron_chat_relay.paste_endpoint_message",
        new_callable=AsyncMock,
    ) as paste:
        paste.return_value = {
            "ok": True,
            "delivered": True,
            "pasted": True,
            "message": "once",
        }
        first = execute_steer(
            target=_DISPLAY_TARGET, text="once", idempotency_key="good-key"
        )
        second = execute_steer(
            target=_DISPLAY_TARGET, text="once", idempotency_key="good-key"
        )
    assert first["ok"] is True
    assert first["fidelity"] == "verbatim"
    assert first["phase"] == "submitted_visible"
    assert second.get("duplicate") is True
    assert paste.await_count == 1


def test_operator_relay_success_fidelity_is_flattened_watermark() -> None:
    with patch(
        "cursor_bridge.operator_paste.deliver_operator_paste",
        new_callable=AsyncMock,
    ) as paste:
        paste.return_value = {
            "ok": True,
            "delivered": True,
            "pasted": True,
            "message": "flat line",
        }
        out = execute_steer(
            target=_DISPLAY_TARGET,
            text="a\nb",
            voice="operator_relay",
            grant="operator",
            authorization_source="kaywan",
            scope="probe",
        )
    assert out["ok"] is True
    assert out["fidelity"] == "flattened_watermark"
    assert out["watermarked"] is True
    assert paste.await_count == 1


class _FakeMCP:
    def tool(self, title: str | None = None):
        def deco(fn):
            self.fn = fn
            return fn

        return deco


def test_spawn_refuses_incomplete_startup_packet() -> None:
    from interlocutor.facade import execute_spawn

    with patch("interlocutor.facade.display_adapter.spawn_grok_window_sync") as spawn:
        out = execute_spawn(
            target="display:9/grok",
            name="bot",
            text="too short for a packet",
            packet_kind="startup",
        )
    assert out["ok"] is False
    assert out.get("code") in {
        "startup_packet_invalid",
        "first_look_incomplete",
        "readiness_block_missing",
    }
    assert out.get("pasted") is False
    assert "packet_kind=none" in str(out.get("reason") or "")
    spawn.assert_not_called()


def test_resolve_spawn_commission_text_uri_includes_full_body() -> None:
    from pathlib import Path

    from cursor_bridge.grok_boot_packet import assemble_startup_packet
    from interlocutor.text_body import (
        STEER_INLINE_MAX_BYTES,
        resolve_spawn_commission_text,
    )

    tpl_path = Path(
        "/mnt/torus/mcp-data/files/notes/system/runbooks/grok-bot-boot-templates.md"
    )
    raw = tpl_path.read_text(encoding="utf-8")
    start = raw.index("```\n") + 4
    end = raw.index("\n```", start)
    packet = assemble_startup_packet(
        template_text=raw[start:end],
        first_seat=True,
        work_fields={"work_key": "todo:t", "ask": "a", "acceptance": "c"},
    )
    assert len(packet.encode("utf-8")) > STEER_INLINE_MAX_BYTES
    with patch(
        "interlocutor.text_body._read_share_uri", return_value=packet
    ) as read_uri:
        out = resolve_spawn_commission_text(
            text=None,
            text_uri="cortex://notes/tmp/x.md",
            packet_kind="startup",
        )
    assert read_uri.call_count == 1
    assert out["ok"] is True
    assert out.get("full_body") == packet.strip()
    assert out.get("large_delivered_via_pointer") is True


def test_spawn_large_text_uri_validates_full_body(tmp_path) -> None:
    from pathlib import Path

    from cursor_bridge.grok_boot_packet import assemble_startup_packet
    from interlocutor.facade import execute_spawn
    from interlocutor.text_body import STEER_INLINE_MAX_BYTES

    tpl_path = Path(
        "/mnt/torus/mcp-data/files/notes/system/runbooks/grok-bot-boot-templates.md"
    )
    text = tpl_path.read_text(encoding="utf-8")
    start = text.index("```\n") + 4
    end = text.index("\n```", start)
    packet = assemble_startup_packet(
        template_text=text[start:end],
        first_seat=True,
        work_fields={
            "work_key": "todo:large-uri",
            "ask": "ask",
            "acceptance": "ac",
        },
    )
    assert len(packet.encode("utf-8")) > STEER_INLINE_MAX_BYTES
    uri_path = tmp_path / "large-packet.md"
    uri_path.write_text(packet, encoding="utf-8")
    text_uri = f"cortex://notes/tmp/grok-bot/test-fixtures/{uri_path.name}"
    with patch(
        "interlocutor.text_body._read_share_uri", return_value=packet
    ), patch("interlocutor.facade.display_adapter.spawn_grok_window_sync") as spawn:
        spawn.return_value = {"ok": True, "agent_id": "x"}
        out = execute_spawn(
            target="display:9/grok",
            name="bot",
            text_uri=text_uri,
            packet_kind="startup",
        )
    assert out["ok"] is True
    pasted = spawn.call_args.kwargs["text"]
    assert "Full commission text (" in str(pasted)
    spawn.assert_called_once()


def test_spawn_accepts_valid_startup_packet() -> None:
    from pathlib import Path

    from cursor_bridge.grok_boot_packet import assemble_startup_packet
    from interlocutor.facade import execute_spawn

    tpl_path = Path(
        "/mnt/torus/mcp-data/files/notes/system/runbooks/grok-bot-boot-templates.md"
    )
    text = tpl_path.read_text(encoding="utf-8")
    start = text.index("```\n") + 4
    end = text.index("\n```", start)
    packet = assemble_startup_packet(
        template_text=text[start:end],
        first_seat=True,
        work_fields={
            "work_key": "todo:t",
            "ask": "ask",
            "acceptance": "ac",
        },
    )
    with patch(
        "interlocutor.text_body._read_share_uri", return_value=packet
    ), patch("interlocutor.facade.display_adapter.spawn_grok_window_sync") as spawn:
        spawn.return_value = {"ok": True, "agent_id": "x"}
        out = execute_spawn(
            target="display:9/grok",
            name="bot",
            text_uri="cortex://notes/tmp/valid-packet.md",
            packet_kind="startup",
        )
    assert out["ok"] is True
    spawn.assert_called_once()


def test_spawn_inline_valid_packet_over_4096_refuses() -> None:
    from pathlib import Path

    from cursor_bridge.grok_boot_packet import assemble_startup_packet
    from interlocutor.facade import execute_spawn
    from interlocutor.text_body import STEER_INLINE_MAX_BYTES

    tpl_path = Path(
        "/mnt/torus/mcp-data/files/notes/system/runbooks/grok-bot-boot-templates.md"
    )
    raw = tpl_path.read_text(encoding="utf-8")
    start = raw.index("```\n") + 4
    end = raw.index("\n```", start)
    packet = assemble_startup_packet(
        template_text=raw[start:end],
        first_seat=True,
        work_fields={"work_key": "todo:t", "ask": "a", "acceptance": "c"},
    )
    assert len(packet.encode("utf-8")) > STEER_INLINE_MAX_BYTES
    with patch("interlocutor.facade.display_adapter.spawn_grok_window_sync") as spawn:
        out = execute_spawn(
            target="display:9/grok",
            name="bot",
            text=packet,
            packet_kind="startup",
        )
    assert out["ok"] is False
    assert out["code"] == "text_too_large"
    spawn.assert_not_called()


def test_spawn_pointer_not_first_line_refuses_commission_use_text_uri() -> None:
    from interlocutor.facade import execute_spawn
    from interlocutor.text_body import pointer_body_for_large_text

    pointer = pointer_body_for_large_text(
        source_uri="cortex://notes/tmp/x.md", body_bytes=5000
    )
    with patch("interlocutor.facade.display_adapter.spawn_grok_window_sync") as spawn:
        out = execute_spawn(
            target="display:9/grok",
            name="bot",
            text=f"Preamble\n{pointer}",
            packet_kind="startup",
        )
    assert out["ok"] is False
    assert out["code"] == "commission_use_text_uri"
    spawn.assert_not_called()


def test_spawn_refuses_commission_pointer_in_text() -> None:
    from interlocutor.facade import execute_spawn
    from interlocutor.text_body import pointer_body_for_large_text

    pointer = pointer_body_for_large_text(
        source_uri="cortex://notes/tmp/x.md", body_bytes=5000
    )
    with patch("interlocutor.facade.display_adapter.spawn_grok_window_sync") as spawn:
        out = execute_spawn(
            target="display:9/grok",
            name="bot",
            text=pointer,
            packet_kind="startup",
        )
    assert out["ok"] is False
    assert out["code"] == "commission_use_text_uri"
    spawn.assert_not_called()


def test_spawn_packet_kind_none_skips_validation() -> None:
    from interlocutor.facade import execute_spawn

    with patch("interlocutor.facade.display_adapter.spawn_grok_window_sync") as spawn:
        spawn.return_value = {"ok": True}
        out = execute_spawn(
            target="display:9/grok",
            name="bot",
            text="plain steer",
            packet_kind="none",
        )
    assert out["ok"] is True
    spawn.assert_called_once()


def test_mcp_spawn_refused_records_envelope_scalars() -> None:
    from interlocutor.mcp_tool import register_interlocutor_tool

    recorded: list[tuple[str, dict[str, object]]] = []
    mcp = _FakeMCP()

    def _rec(signal: str, **payload: object) -> None:
        recorded.append((signal, payload))

    with patch("interlocutor.mcp_tool._record", side_effect=_rec):
        register_interlocutor_tool(mcp)
        fail = {
            "ok": False,
            "code": "create_unknown",
            "reason": "create_agent_threw",
            "needs_operator": True,
            "envelope": {
                "code": "permission_denied",
                "transportKind": "app_refusal",
                "command": "roster.createAgent",
            },
        }
        with patch("interlocutor.mcp_tool.execute_spawn", return_value=fail):
            mcp.fn(op="spawn", target="display:9", name="bot")
    assert recorded[0][0] == "interlocutor.spawn.refused"
    payload = recorded[0][1]
    assert payload["envelope_code"] == "permission_denied"
    assert payload["transport_kind"] == "app_refusal"
    assert payload["command"] == "roster.createAgent"
    assert payload["needs_operator"] is True


def test_mcp_spawn_completed_payload_unchanged() -> None:
    from interlocutor.mcp_tool import register_interlocutor_tool

    recorded: list[tuple[str, dict[str, object]]] = []
    mcp = _FakeMCP()
    success = {
        "ok": True,
        "agent_id": "a1",
        "name": "bot",
        "display": "9",
        "hidden": True,
        "clientNonce": "uuid",
        "select": {"ok": True},
        "subscription": None,
        "steer": None,
        "currentAgentId": "a1",
    }
    expected_keys = frozenset(success) | {"op", "target"}

    def _rec(signal: str, **payload: object) -> None:
        recorded.append((signal, payload))

    with patch("interlocutor.mcp_tool._record", side_effect=_rec):
        register_interlocutor_tool(mcp)
        with patch("interlocutor.mcp_tool.execute_spawn", return_value=dict(success)):
            out = mcp.fn(op="spawn", target="display:9", name="bot")
    assert frozenset(out) == expected_keys
    assert recorded == [("interlocutor.spawn.completed", {"target": "display:9"})]


def test_mcp_retire_refused_records_code_and_reason() -> None:
    from interlocutor.mcp_tool import register_interlocutor_tool

    recorded: list[tuple[str, dict[str, object]]] = []
    mcp = _FakeMCP()

    def _rec(signal: str, **payload: object) -> None:
        recorded.append((signal, payload))

    with patch("interlocutor.mcp_tool._record", side_effect=_rec):
        register_interlocutor_tool(mcp)
        with patch(
            "interlocutor.mcp_tool.execute_retire",
            return_value={"ok": False, "code": "row_not_found", "reason": "missing"},
        ):
            mcp.fn(op="retire", target="display:9/ghost")
        with patch(
            "interlocutor.mcp_tool.execute_retire",
            return_value={"ok": True, "code": "retired"},
        ):
            mcp.fn(op="retire", target="display:9/vis")
    assert recorded[0] == (
        "interlocutor.retire.refused",
        {"target": "display:9/ghost", "code": "row_not_found", "reason": "missing"},
    )
    assert recorded[1] == ("interlocutor.retire.completed", {"target": "display:9/vis"})


def test_mcp_steer_records_committed_refused_and_unknown() -> None:
    from interlocutor.mcp_tool import register_interlocutor_tool

    recorded: list[str] = []
    mcp = _FakeMCP()
    with patch(
        "interlocutor.mcp_tool._record", lambda signal, **_p: recorded.append(signal)
    ):
        register_interlocutor_tool(mcp)
        with patch(
            "interlocutor.mcp_tool.execute_steer",
            return_value={"ok": True, "delivered": True},
        ):
            mcp.fn(op="steer", target=_DISPLAY_TARGET, text="hi")
        with patch(
            "interlocutor.mcp_tool.execute_steer",
            return_value={"ok": False, "code": "composer_text_mismatch"},
        ):
            mcp.fn(op="steer", target=_DISPLAY_TARGET, text="hi")
        with patch(
            "interlocutor.mcp_tool.execute_steer",
            return_value={"delivered": False},
        ):
            mcp.fn(op="steer", target=_DISPLAY_TARGET, text="hi")
    assert recorded == [
        "interlocutor.steer.committed",
        "interlocutor.steer.refused",
        "interlocutor.steer.unknown",
    ]


def test_unknown_outcome_blocks_same_key_resend() -> None:
    with patch(
        "cursor_bridge.electron_chat_relay.paste_endpoint_message",
        new_callable=AsyncMock,
    ) as paste:
        paste.return_value = {
            "ok": False,
            "code": "cdp_eval_timeout",
            "reason": "cdp_eval_timeout",
            "clicked_unknown": True,
            "delivered": False,
            "retryable": False,
        }
        execute_steer(target=_DISPLAY_TARGET, text="hello", idempotency_key="unk")
        second = execute_steer(
            target=_DISPLAY_TARGET, text="hello", idempotency_key="unk"
        )
    assert paste.await_count == 1
    assert second["ok"] is False
    assert second["code"] == "idempotency_unknown"


def test_same_key_different_text_conflicts() -> None:
    with patch(
        "cursor_bridge.electron_chat_relay.paste_endpoint_message",
        new_callable=AsyncMock,
    ) as paste:
        paste.return_value = {
            "ok": True,
            "delivered": True,
            "pasted": True,
            "message": "hello",
        }
        execute_steer(target=_DISPLAY_TARGET, text="hello", idempotency_key="k")
        conflict = execute_steer(
            target=_DISPLAY_TARGET, text="other", idempotency_key="k"
        )
    assert paste.await_count == 1
    assert conflict["code"] == "idempotency_conflict"
    assert conflict["delivered"] is False


def test_alias_display_target_shares_verified_slot() -> None:
    with patch(
        "cursor_bridge.electron_chat_relay.paste_endpoint_message",
        new_callable=AsyncMock,
    ) as paste:
        paste.return_value = {
            "ok": True,
            "delivered": True,
            "pasted": True,
            "message": "hello",
        }
        execute_steer(
            target="display:8/test-agent", text="hello", idempotency_key="alias"
        )
        replay = execute_steer(
            target="display:8/test-agent/grok",
            text="hello",
            idempotency_key="alias",
        )
    assert paste.await_count == 1
    assert replay.get("duplicate") is True


def test_cursor_timer_outcome_blocks_same_key_resend() -> None:
    with patch(
        "cursor_bridge.electron_chat_relay.paste_endpoint_message",
        new_callable=AsyncMock,
    ) as paste:
        paste.return_value = {
            "ok": False,
            "code": "delivery_unconfirmed",
            "reason": "delivery_unconfirmed",
            "pasted": True,
            "delivered": False,
            "retryable": False,
            "phase": "send_unknown",
            "race_winner": "timer",
        }
        first = execute_steer(
            target=_DISPLAY_TARGET, text="hello", idempotency_key="timer"
        )
        second = execute_steer(
            target=_DISPLAY_TARGET, text="hello", idempotency_key="timer"
        )
    assert first["code"] == "delivery_unconfirmed"
    assert first["delivered"] is False
    assert paste.await_count == 1
    assert second["code"] == "idempotency_unknown"


def test_concurrent_same_key_sends_once() -> None:
    started = threading.Event()
    release = threading.Event()

    async def _slow(*_a, **_k):
        started.set()
        assert release.wait(timeout=2)
        return {"ok": True, "delivered": True, "pasted": True, "message": "hello"}

    with patch(
        "cursor_bridge.electron_chat_relay.paste_endpoint_message",
        side_effect=_slow,
    ):
        holder: dict[str, dict] = {}

        def _first() -> None:
            holder["first"] = execute_steer(
                target=_DISPLAY_TARGET, text="hello", idempotency_key="race"
            )

        thread = threading.Thread(target=_first)
        thread.start()
        assert started.wait(timeout=2)
        second = execute_steer(
            target=_DISPLAY_TARGET, text="hello", idempotency_key="race"
        )
        release.set()
        thread.join(timeout=2)
    assert second["code"] == "idempotency_in_flight"
    assert holder["first"]["ok"] is True
