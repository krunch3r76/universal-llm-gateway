"""RC4 wire golden parity for frontier.describe increment 1.

Baseline captured at pre-change HEAD into
``_frontier_describe_wire_baseline_head.json`` (url/headers/body_json).

Matrix: every id in ``_ANTHROPIC_ADAPTIVE_FAMILIES`` stems, every
``_ANTHROPIC_MAX_OUTPUT_CEILINGS`` marker, every ``anthropic/`` id in
``config/model_rates.yaml``; reasoning_effort ∈ {unset, low, high, max};
skills_mount empty|one; provider_options with/without ``context_management``.

Expected deltas (behaviour meant to change) are listed explicitly — all other
cells must match the HEAD golden exactly (json.dumps body + header equality
including anthropic-beta order).
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
from model_id import ModelId

from llm_adapters.anthropic import AnthropicAdapter
from llm_adapters.capability_dispatch import resolve_dispatch
from llm_adapters.capability_dispatch.registry import (
    _ANTHROPIC_ADAPTIVE_FAMILIES,
    _ANTHROPIC_MAX_OUTPUT_CEILINGS,
)
from llm_adapters.capability_dispatch.types import CatalogMissError, ProtocolError
from llm_adapters.core import FrontierRequest

pytestmark = pytest.mark.offline

_BASELINE_PATH = Path(__file__).with_name("_frontier_describe_wire_baseline_head.json")
_REPO_ROOT = Path(__file__).resolve().parents[3]
_RATES_PATH = _REPO_ROOT / "config" / "model_rates.yaml"

# Ids whose wire/resolve behaviour is meant to change under increment 1.
# Dotted ceiling/rate aliases were exact-match misses at HEAD (silent budget);
# RC2 requires they classify like their dash forms (adaptive).
_EXPECTED_DELTA_ADAPTIVE = frozenset(
    {
        "anthropic/claude-mythos-5-1",
        "anthropic/claude-mythos-5-2",
        "anthropic/claude-opus-4.8",
        "anthropic/claude-opus-4.7",
        "anthropic/claude-opus-4.6",
        "anthropic/claude-sonnet-4.6",
    }
)
_EXPECTED_DELTA_REJECT = frozenset(
    {
        "anthropic/claude-opus-4-9",
        "anthropic/claude-opus-4-60",
    }
)

_EFFORTS: tuple[str | None, ...] = (None, "low", "high", "max")
_SKILLS: tuple[list[dict[str, str]], ...] = (
    [],
    [{"type": "custom", "skill_id": "test-skill", "version": "latest"}],
)


def _matrix_ids() -> list[str]:
    rates = _RATES_PATH.read_text(encoding="utf-8")
    rate_ids = sorted(set(re.findall(r"anthropic/[A-Za-z0-9._-]+", rates)))
    ceiling_ids = [f"anthropic/{m}" for m, _ in _ANTHROPIC_MAX_OUTPUT_CEILINGS]
    adaptive_ids = [f"anthropic/{m}" for m in sorted(_ANTHROPIC_ADAPTIVE_FAMILIES)]
    seen: set[str] = set()
    out: list[str] = []
    for mid in [*adaptive_ids, *ceiling_ids, *rate_ids]:
        if mid not in seen:
            seen.add(mid)
            out.append(mid)
    return out


def _compose(
    model: str,
    *,
    effort: str | None,
    skills: list[dict[str, str]],
    with_ctx: bool,
) -> dict[str, Any]:
    """Mirror gen_params: default effort → translate → resolve_dispatch → FrontierRequest."""
    # Local import keeps libs tests runnable without stargate on PYTHONPATH for
    # collection; the parity module adds stargate path when executing.
    from systems.pipeline.core.handlers.frontier_dispatch.request import (
        resolve_default_reasoning_effort,
        translate_reasoning_effort,
    )

    gen_params: dict[str, Any] = {}
    if effort:
        gen_params["reasoning_effort"] = effort
    existing = gen_params.get("reasoning_effort")
    if not (isinstance(existing, str) and existing):
        default_effort = resolve_default_reasoning_effort(model)
        if default_effort is not None:
            gen_params["reasoning_effort"] = default_effort
    effort_raw = gen_params.get("reasoning_effort")
    if isinstance(effort_raw, str) and effort_raw and not gen_params.get("thinking"):
        translated = translate_reasoning_effort(
            effort_raw, "anthropic", model=model
        )
        if translated is not None:
            gen_params["thinking"] = translated
    thinking = gen_params.get("thinking")
    thinking_dict = thinking if isinstance(thinking, dict) else None
    effort_for_dispatch = (
        effort_raw if isinstance(effort_raw, str) and effort_raw else None
    )
    dispatch = resolve_dispatch(
        model,
        reasoning_effort=effort_for_dispatch,
        thinking=thinking_dict,
    )
    provider_options = None
    if with_ctx:
        provider_options = {
            "anthropic": {
                "context_management": {
                    "edits": [{"type": "clear_tool_uses_20250919"}],
                }
            }
        }
    req = FrontierRequest(
        messages=[{"role": "user", "content": "ping"}],
        model=ModelId.parse(model).api_model_id,
        max_tokens=dispatch.max_output.resolved,
        thinking=thinking_dict,
        effort=gen_params.get("reasoning_effort"),
        skills_mount=skills or None,
        provider_options=provider_options,
    )
    adapter = AnthropicAdapter(api_key="test-key", base_url="https://api.anthropic.com")
    url, headers, body = adapter.build_frontier_request(req)
    headers = dict(headers)
    headers["x-api-key"] = "REDACTED"
    return {
        "url": url,
        "headers": headers,
        "body_json": json.dumps(body, separators=(",", ":"), ensure_ascii=False),
    }


def _outcome_key(model: str, effort: str | None, skills: list, with_ctx: bool) -> str:
    sk = "one" if skills else "empty"
    ctx = "ctx" if with_ctx else "noctx"
    eff = "unset" if effort is None else effort
    return f"{model}|effort={eff}|skills={sk}|{ctx}"


@pytest.fixture(scope="module")
def head_baseline() -> dict[str, Any]:
    assert _BASELINE_PATH.is_file(), f"missing HEAD golden {_BASELINE_PATH}"
    return json.loads(_BASELINE_PATH.read_text(encoding="utf-8"))


def test_wire_matrix_matches_head_golden_except_listed_deltas(
    head_baseline: dict[str, Any],
) -> None:
    fixtures = head_baseline["fixtures"]
    errors = head_baseline.get("errors") or {}
    mismatches: list[str] = []
    for model in _matrix_ids():
        # Expected-delta ids are not in the HEAD matrix as changing cells;
        # matrix membership for mythos-5-x would be additive and is covered below.
        if model in _EXPECTED_DELTA_ADAPTIVE or model in _EXPECTED_DELTA_REJECT:
            continue
        for effort in _EFFORTS:
            for skills in _SKILLS:
                for with_ctx in (False, True):
                    key = _outcome_key(model, effort, skills, with_ctx)
                    try:
                        actual = _compose(
                            model, effort=effort, skills=skills, with_ctx=with_ctx
                        )
                    except (ProtocolError, CatalogMissError) as exc:
                        err = f"{type(exc).__name__}:{exc}"
                        expected_err = errors.get(key)
                        if expected_err != err:
                            # ProtocolError message text can vary; compare class+prefix
                            if expected_err and expected_err.split(":", 1)[0] == type(
                                exc
                            ).__name__:
                                continue
                            mismatches.append(
                                f"{key}: error {err!r} != baseline {expected_err!r}"
                            )
                        continue
                    expected = fixtures.get(key)
                    if expected is None:
                        mismatches.append(f"{key}: missing from HEAD fixtures")
                        continue
                    if actual["url"] != expected["url"]:
                        mismatches.append(f"{key}: url drift")
                    if actual["headers"] != expected["headers"]:
                        mismatches.append(
                            f"{key}: headers drift "
                            f"{actual['headers']!r} != {expected['headers']!r}"
                        )
                    if actual["body_json"] != expected["body_json"]:
                        mismatches.append(f"{key}: body_json drift")
    assert not mismatches, "\n".join(mismatches[:40])


@pytest.mark.parametrize("model", sorted(_EXPECTED_DELTA_ADAPTIVE))
def test_expected_delta_adaptive_composes(model: str) -> None:
    actual = _compose(model, effort="high", skills=[], with_ctx=False)
    body = json.loads(actual["body_json"])
    assert body["thinking"] == {"type": "adaptive"}
    assert body.get("output_config", {}).get("effort") == "high"
    # Unset effort must inherit adaptive default high (silent-budget → adaptive).
    unset = _compose(model, effort=None, skills=[], with_ctx=False)
    unset_body = json.loads(unset["body_json"])
    assert unset_body["thinking"] == {"type": "adaptive"}
    assert unset_body.get("output_config", {}).get("effort") == "high"


@pytest.mark.parametrize("model", sorted(_EXPECTED_DELTA_REJECT))
def test_expected_delta_rc3_rejects(model: str) -> None:
    with pytest.raises(CatalogMissError) as exc_info:
        _compose(model, effort="high", skills=[], with_ctx=False)
    assert exc_info.value.miss_reason == "no_thinking_classification"
