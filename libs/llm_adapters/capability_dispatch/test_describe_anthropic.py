"""Offline tests for ``describe_anthropic`` (frontier.describe increment 1)."""

from __future__ import annotations

import pytest

from llm_adapters._mcp_entry import ANTHROPIC_AGENTIC_MCP_TOOLS
from llm_adapters.anthropic._helpers import (
    _ANTHROPIC_SERVER_TOOL_VERSION_MAP,
    _is_claude4_model,
)
from llm_adapters.anthropic.adapter import (
    _ANTHROPIC_BETA_INTERLEAVED,
    _CODE_EXEC_TOOL,
)
from llm_adapters.capability_dispatch import (
    CatalogMissError,
    default_reasoning_effort,
    describe_anthropic,
    resolve,
)
from llm_adapters.capability_dispatch.describe_anthropic import (
    ANTHROPIC_ADAPTIVE_STEMS,
)

pytestmark = pytest.mark.offline


@pytest.mark.parametrize(
    "model",
    [
        "claude-opus-4-5",
        "claude-opus-4-1",
        "claude-sonnet-4-5",
        "claude-haiku-4-5",
        "claude-opus-4",
    ],
)
def test_budget_stems_resolve_budget(model: str) -> None:
    record = describe_anthropic(model)
    assert record.known is True
    assert record.thinking_mode == "budget"
    assert record.effort_default is None
    assert resolve(f"anthropic/{model}").reasoning.value_kind == "token_budget"


@pytest.mark.parametrize("model", ["claude-opus-4-60", "claude-opus-4-9"])
def test_false_friend_ids_are_unknown_and_catalog_miss(model: str) -> None:
    record = describe_anthropic(model)
    assert record.known is False
    assert record.thinking_mode == "unknown"
    assert default_reasoning_effort(f"anthropic/{model}") is None
    with pytest.raises(CatalogMissError) as exc_info:
        resolve(f"anthropic/{model}")
    assert exc_info.value.miss_reason == "no_thinking_classification"


@pytest.mark.parametrize("model", ["claude-mythos-5-1", "claude-mythos-5-2"])
def test_mythos_5_x_resolve_adaptive(model: str) -> None:
    """RC5: pin mythos 5.x as adaptive via stem ``claude-mythos-5``."""
    record = describe_anthropic(model)
    assert record.known is True
    assert record.thinking_mode == "adaptive"
    assert record.effort_default == "high"
    assert resolve(f"anthropic/{model}").reasoning.value_kind == "adaptive"
    assert default_reasoning_effort(f"anthropic/{model}") == "high"


@pytest.mark.parametrize(
    "dotted,dashed",
    [
        ("claude-opus-4.8", "claude-opus-4-8"),
        ("claude-opus-4.7", "claude-opus-4-7"),
        ("claude-opus-4.6", "claude-opus-4-6"),
        ("claude-sonnet-4.6", "claude-sonnet-4-6"),
    ],
)
def test_dotted_aliases_match_dash_forms(dotted: str, dashed: str) -> None:
    left = describe_anthropic(dotted)
    right = describe_anthropic(dashed)
    assert left.thinking_mode == right.thinking_mode == "adaptive"
    assert left.wire_id == right.wire_id == dashed.replace(".", "-")


@pytest.mark.parametrize("stem", ANTHROPIC_ADAPTIVE_STEMS)
def test_adaptive_stems_are_adaptive(stem: str) -> None:
    assert describe_anthropic(stem).thinking_mode == "adaptive"


def test_describe_reports_existing_constants_without_moving_them() -> None:
    record = describe_anthropic("claude-opus-4-6")
    assert record.server_tool_version_map == dict(_ANTHROPIC_SERVER_TOOL_VERSION_MAP)
    assert record.skills_code_execution_tool == dict(_CODE_EXEC_TOOL)
    assert record.agentic_mcp_tools == frozenset(ANTHROPIC_AGENTIC_MCP_TOOLS)
    assert record.interleaved_thinking_beta == _ANTHROPIC_BETA_INTERLEAVED
    # Claude 5 families: no interleaved beta (reproduces today's adapter result).
    assert describe_anthropic("claude-sonnet-5-5").interleaved_thinking_beta is None
    assert _is_claude4_model("claude-opus-4-6") is True
    assert _is_claude4_model("claude-sonnet-5-5") is False


def test_ceiling_match_without_stem_rejects_thinking_classification() -> None:
    """RC3: substring ceiling hit alone must not yield silent budget thinking."""
    # ``claude-opus-4-9`` matches ceiling marker ``claude-opus-4`` via substring
    # but matches no thinking stem.
    with pytest.raises(CatalogMissError) as exc_info:
        resolve("anthropic/claude-opus-4-9")
    assert exc_info.value.miss_reason == "no_thinking_classification"
