"""Hop handoff expression submits via sendMessage, not createAgent text."""

from __future__ import annotations

import json

from cursor_bridge.molten_hop_handoff import hop_handoff_expression

POINTER = "cortex://tmp/cursor-transcripts/current_d38c5d35-612b-49fd-a233-e52790f37d31.json"


def test_handoff_text_is_send_message_not_create_text() -> None:
    expr = hop_handoff_expression(
        "11111111-1111-1111-1111-111111111111",
        f"Read {POINTER}. Do not read a compaction segment.",
        workspace="/mnt/torus/projects/universal-llm-gateway",
        title="hop-handoff",
    )
    start = expr.index("const args = ") + len("const args = ")
    end = expr.index(";", start)
    args = json.loads(expr[start:end])
    assert args["createText"] == ""
    assert POINTER in args["handoff"]
    assert "segment_" not in args["handoff"]
    assert "compaction/" not in args["handoff"]
    assert "agents.sendMessage" in expr
    assert "agents.createAgent" in expr
    assert args["createText"] != args["handoff"]
