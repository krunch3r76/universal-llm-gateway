"""Anthropic-family model truth for frontier dispatch (``frontier.describe`` increment 1).

``describe_anthropic`` is the single resolver for thinking classification and the
read-only report of model-dependent Anthropic constants already owned elsewhere.
It does not move those constants and does not change request-content-driven
betas. Sampling / ``tool_choice`` acceptance are out of scope.

Matching (RC2): normalize (lowercase, strip provider prefix, map ``.`` → ``-``),
then match a listed family stem at a boundary — ``id == stem`` or
``id.startswith(stem + "-")``. Stems are longest-first. Short base stems
``claude-opus-4`` and ``claude-sonnet-4`` are exact-only so ``claude-opus-4-9`` /
``claude-opus-4-60`` stay unknown (boundary continuation on those bases would
silently classify them as budget). Dated and ``-0`` aliases are listed as their
own stems. An id matching no stem is unknown.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from model_id import ModelId

from llm_adapters._mcp_entry import ANTHROPIC_AGENTIC_MCP_TOOLS
from llm_adapters.anthropic._helpers import _ANTHROPIC_SERVER_TOOL_VERSION_MAP

ThinkingMode = Literal["adaptive", "budget", "unknown"]

# Longest-first. ``exact_only`` stems match equality alone (see module docstring).
_ADAPTIVE_STEMS: tuple[tuple[str, bool], ...] = (
    ("claude-haiku-5-5", False),
    ("claude-fable-5", False),
    ("claude-mythos-preview", False),
    ("claude-mythos-5", False),
    ("claude-opus-5", False),
    ("claude-sonnet-5", False),
    ("claude-opus-4-8", False),
    ("claude-opus-4-7", False),
    ("claude-opus-4-6", False),
    ("claude-sonnet-4-6", False),
)

_BUDGET_STEMS: tuple[tuple[str, bool], ...] = (
    ("claude-haiku-4-5-20251001", False),
    ("claude-haiku-4-5", False),
    ("claude-opus-4-5-20251101", False),
    ("claude-opus-4-5", False),
    ("claude-sonnet-4-5-20250929", False),
    ("claude-sonnet-4-5", False),
    ("claude-opus-4-1-20250805", False),
    ("claude-opus-4-1", False),
    ("claude-sonnet-4-20250514", False),
    ("claude-sonnet-4-0", False),
    ("claude-opus-4-20250514", False),
    ("claude-opus-4-0", False),
    ("claude-sonnet-4", True),
    ("claude-opus-4", True),
    ("claude-3-5-sonnet", False),
    ("claude-3-5-haiku", False),
    ("claude-3-opus", False),
    ("claude-3-sonnet", False),
    ("claude-3-haiku", False),
)

# Canonical stem ids for checklist / coherence tests (no dated duplicates).
ANTHROPIC_ADAPTIVE_STEMS: tuple[str, ...] = tuple(stem for stem, _ in _ADAPTIVE_STEMS)
ANTHROPIC_BUDGET_STEMS: tuple[str, ...] = (
    "claude-haiku-4-5",
    "claude-opus-4-5",
    "claude-sonnet-4-5",
    "claude-opus-4-1",
    "claude-sonnet-4-0",
    "claude-opus-4-0",
    "claude-sonnet-4-20250514",
    "claude-opus-4-20250514",
    "claude-sonnet-4",
    "claude-opus-4",
    "claude-3-5-sonnet",
    "claude-3-5-haiku",
    "claude-3-opus",
    "claude-3-sonnet",
    "claude-3-haiku",
)


@dataclass(frozen=True, slots=True)
class AnthropicModelRecord:
    """Read-only Anthropic model truth for frontier dispatch."""

    wire_id: str
    api_surface: str
    thinking_mode: ThinkingMode
    effort_default: str | None
    known: bool
    interleaved_thinking_beta: str | None
    server_tool_version_map: Mapping[str, str]
    skills_code_execution_tool: Mapping[str, Any]
    agentic_mcp_tools: frozenset[str]


def normalize_anthropic_model_id(model: str) -> str:
    """Lowercase, strip provider prefix, map ``.`` → ``-`` in the bare id."""
    parsed = ModelId.parse(model)
    bare = (parsed.api_model_id or str(model)).strip().lower()
    if "/" in bare:
        bare = bare.rsplit("/", 1)[-1]
    return bare.replace(".", "-")


def _stem_match(normalized: str, stem: str, *, exact_only: bool) -> bool:
    if normalized == stem:
        return True
    if exact_only:
        return False
    return normalized.startswith(stem + "-")


def _classify_thinking(normalized: str) -> ThinkingMode:
    for stem, exact_only in _ADAPTIVE_STEMS:
        if _stem_match(normalized, stem, exact_only=exact_only):
            return "adaptive"
    for stem, exact_only in _BUDGET_STEMS:
        if _stem_match(normalized, stem, exact_only=exact_only):
            return "budget"
    return "unknown"


def _interleaved_beta_for(normalized: str) -> str | None:
    """Reproduce today's ``_is_claude4_model`` wire result without moving the beta literal."""
    # Lazy import: adapter imports helpers which call describe; avoid cycle at import.
    from llm_adapters.anthropic.adapter import _ANTHROPIC_BETA_INTERLEAVED

    if any(
        marker in normalized
        for marker in ("claude-sonnet-4", "claude-opus-4", "claude-4")
    ):
        return _ANTHROPIC_BETA_INTERLEAVED
    return None


def describe_anthropic(model: str) -> AnthropicModelRecord:
    """Return Anthropic-family truth for ``model`` (bare or ``anthropic/...``).

    Unknown family stems yield ``known=False`` and ``thinking_mode="unknown"``.
    Reported constant fields import existing module literals; they are not moved.
    """
    from llm_adapters.anthropic.adapter import _CODE_EXEC_TOOL

    wire_id = normalize_anthropic_model_id(model)
    mode = _classify_thinking(wire_id)
    known = mode != "unknown"
    effort_default = "high" if mode == "adaptive" else None
    return AnthropicModelRecord(
        wire_id=wire_id,
        api_surface="anthropic",
        thinking_mode=mode,
        effort_default=effort_default,
        known=known,
        interleaved_thinking_beta=_interleaved_beta_for(wire_id),
        server_tool_version_map=dict(_ANTHROPIC_SERVER_TOOL_VERSION_MAP),
        skills_code_execution_tool=dict(_CODE_EXEC_TOOL),
        agentic_mcp_tools=frozenset(ANTHROPIC_AGENTIC_MCP_TOOLS),
    )
