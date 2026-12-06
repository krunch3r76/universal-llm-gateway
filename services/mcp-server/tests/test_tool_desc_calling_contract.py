"""Guard shape-c trims: calling contract stays on tools/list descriptions."""

from __future__ import annotations

import asyncio

import pytest

pytestmark = pytest.mark.offline


def _desc(surface: str, name: str) -> str:
    from server import _build_server

    mcp, *_ = _build_server(surface)
    tools = asyncio.run(mcp.list_tools())
    tool = next(t for t in tools if t.name == name)
    return tool.description or ""


@pytest.mark.parametrize(
    ("name", "pointer", "vocab_tokens"),
    [
        (
            "team_dispatch",
            "Depth: `agent_skill:dispatch-shape`",
            (
                "generate",
                "to_thread",
                "handoff",
                "steer",
                "claim",
                "claim_release",
                "claim_update",
                "occupancy",
                "registry",
                "ledger",
            ),
        ),
        (
            "manage",
            "Depth: `agent_skill:landed-not-live`",
            (
                "status",
                "health",
                "start",
                "stop",
                "restart",
                "sync_restart",
                "rebuild",
                "wait_healthy",
                "busy_status",
                "restart_intent_status",
                "list_restart_intents",
                "cancel_restart_intent",
                "whoami",
                "recycle_giw",
            ),
        ),
        (
            "fs",
            "Depth: `agent_skill:fs`",
            (
                "Standard ops:",
                "md_list",
                "md_read",
                "read",
                "write",
            ),
        ),
    ],
)
def test_trimmed_tool_descriptions_keep_pointer_and_op_vocab(
    name: str, pointer: str, vocab_tokens: tuple[str, ...]
) -> None:
    desc = _desc("code", name)
    assert pointer in desc, f"{name} missing pointer {pointer!r}"
    for token in vocab_tokens:
        assert token in desc, f"{name} missing op/vocab token {token!r}"
