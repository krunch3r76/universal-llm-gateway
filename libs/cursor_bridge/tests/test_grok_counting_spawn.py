"""Counting spawn applies startup packet validation (AC14)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
from cursor_bridge.grok_boot_packet import assemble_startup_packet
from cursor_bridge.grok_counting_spawn import spawn_counting_grok_agent

pytestmark = pytest.mark.offline

_TEMPLATES = Path("/mnt/torus/mcp-data/files/notes/system/runbooks/grok-bot-boot-templates.md")


def _template_fence() -> str:
    text = _TEMPLATES.read_text(encoding="utf-8")
    start = text.index("```\n") + 4
    end = text.index("\n```", start)
    return text[start:end]


def _valid_packet() -> str:
    return assemble_startup_packet(
        template_text=_template_fence(),
        first_seat=True,
        work_fields={
            "work_key": "todo:x",
            "ask": "do thing",
            "acceptance": "done",
        },
    )


def test_counting_spawn_refuses_incomplete_packet() -> None:
    with patch("cursor_bridge.grok_counting_spawn.preferred_spawn_for") as pref:
        pref.return_value = {"ok": True, "display": "9"}
        with patch("cursor_bridge.grok_counting_spawn.spawn_grok_agent") as spawn:
            out = spawn_counting_grok_agent(
                "bot",
                text="incomplete packet without first look",
                packet_kind="startup",
            )
    assert out["ok"] is False
    assert out["code"] in {"startup_packet_invalid", "first_look_incomplete"}
    spawn.assert_not_called()


def test_counting_spawn_refuses_inline_valid_packet_over_4096() -> None:
    from interlocutor.text_body import STEER_INLINE_MAX_BYTES

    packet = _valid_packet()
    assert len(packet.encode("utf-8")) > STEER_INLINE_MAX_BYTES
    with patch("cursor_bridge.grok_counting_spawn.preferred_spawn_for") as pref:
        pref.return_value = {"ok": True, "display": "9"}
        with patch("cursor_bridge.grok_counting_spawn.spawn_grok_agent") as spawn:
            out = spawn_counting_grok_agent(
                "bot",
                text=packet,
                packet_kind="startup",
            )
    assert out["ok"] is False
    assert out["code"] == "text_too_large"
    spawn.assert_not_called()


def test_counting_spawn_text_uri_valid_packet(tmp_path) -> None:
    packet = _valid_packet()
    with patch("cursor_bridge.grok_counting_spawn.preferred_spawn_for") as pref:
        pref.return_value = {"ok": True, "display": "9"}
        with patch(
            "interlocutor.text_body._read_share_uri", return_value=packet
        ), patch("cursor_bridge.grok_counting_spawn.spawn_grok_agent") as spawn:
            spawn.return_value = {"ok": True}
            out = spawn_counting_grok_agent(
                "bot",
                text_uri="cortex://notes/tmp/grok-bot/test-fixtures/packet.md",
                packet_kind="startup",
            )
    assert out["ok"] is True
    spawn.assert_called_once()


def test_counting_spawn_packet_kind_none_skips_validate() -> None:
    with patch("cursor_bridge.grok_counting_spawn.preferred_spawn_for") as pref:
        pref.return_value = {"ok": True, "display": "9"}
        with patch("cursor_bridge.grok_counting_spawn.spawn_grok_agent") as spawn:
            spawn.return_value = {"ok": True}
            out = spawn_counting_grok_agent(
                "bot",
                text="not a startup packet",
                packet_kind="none",
            )
    assert out["ok"] is True
    spawn.assert_called_once()
