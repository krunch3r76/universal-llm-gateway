"""Densify executor routing — Grok Bot spine default.

Spine densify (Gate-2 writer) defaults to the Grok Bot interlocutor path
(``preferred_spawn`` / display 14 via ``grok_agent_ops``), not Cursor-IDE
``cursor/grok-4.7``. ``cursor/grok-4.7`` is admitted only when a packet
carries an explicit ``model: cursor/grok-4.7`` (or ``model:cursor/grok-4.7``)
pin — the doctrine-refresh specimen that named the pin first.

``densify_adjudicator`` (Opus / CDP Opus) remains a separate opt-in rung and
is not selected by this resolver.
"""

from __future__ import annotations

import re
from typing import Any

from cursor_bridge.grok_preferred_spawn import preferred_spawn_for

_CURSOR_GROK_PIN = re.compile(
    r"(?im)^\s*model\s*:\s*cursor/grok-4\.7\b"
)


def packet_pins_cursor_grok(packet_text: str | None) -> bool:
    """True when the packet explicitly pins ``model: cursor/grok-4.7``."""
    if not packet_text:
        return False
    return _CURSOR_GROK_PIN.search(packet_text) is not None


def resolve_densify_executor(
    *,
    packet_text: str | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """Return the densify executor for a Gate-2 / densify-reclose fire.

    Explicit ``model=`` / packet ``model:`` pin to ``cursor/grok-4.7`` selects
    cursor-sdk. Otherwise the spine default is Grok Bot on preferred_spawn.
    """
    model_s = (model or "").strip()
    if model_s in {"cursor/grok-4.7", "grok-4.7"} or packet_pins_cursor_grok(
        packet_text
    ):
        return {
            "substrate": "cursor-sdk",
            "model": "cursor/grok-4.7",
            "transport": "team_dispatch",
            "basis": "explicit_model_pin",
        }

    spawn = preferred_spawn_for("grok-bot")
    display = str(spawn.get("display") or "14").strip().lstrip(":") or "14"
    return {
        "substrate": "grok-bot",
        "model": None,
        "transport": "interlocutor",
        "display": display,
        "preferred_spawn": spawn,
        "basis": "spine_default_grok_bot",
    }


__all__ = ["packet_pins_cursor_grok", "resolve_densify_executor"]
