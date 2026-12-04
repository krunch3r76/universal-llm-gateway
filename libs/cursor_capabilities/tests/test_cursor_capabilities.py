"""Tests for cursor model capability cards."""

from __future__ import annotations

import logging

import pytest
from cursor_capabilities import (
    CURSOR_MODEL_CAPABILITIES,
    ModelCapability,
    effective_knobs,
    effort_knob_name,
    suggest_effort_knobs,
    to_model_card_dict,
)

_GOVERNED_INSTRUCTION_PROFILES: dict[str, str] = {
    "composer-2.5": "mechanical",
    "gemini-3.5-flash": "mechanical",
    "gemini-3.6-flash": "mechanical",
    "gemini-3.7-flash": "mechanical",
    "kimi-k2.7-code": "mechanical",
    "claude-haiku-4-5": "mechanical",
    "claude-opus-5": "reasoner",
    "claude-opus-5-5": "reasoner",
    "claude-opus-4-8": "reasoner",
    "claude-sonnet-5": "reasoner",
    "claude-sonnet-5-5": "reasoner",
    "claude-fable-5": "reasoner",
    "claude-fable-5-1": "reasoner",
    "claude-fable-5-2": "reasoner",
    "gpt-5.5": "reasoner",
    "gpt-6.2-astra": "reasoner",
    "gpt-6.2-sol": "reasoner",
    "glm-5.2": "reasoner",
    "grok-4.5": "reasoner",
    "grok-4.7": "reasoner",
    "gemini-4-argon": "reasoner",
    "gemini-4-carbon": "reasoner",
    "gemini-4-hydrogen": "reasoner",
    "gemini-4-neon": "reasoner",
    "muse-wonder-1.0": "reasoner",
}


def test_gemini_4_argon_stamped_from_listmodels_probe() -> None:
    """Production card: stamped from live ListModels probe (2026-10-14)."""
    cap = CURSOR_MODEL_CAPABILITIES["gemini-4-argon"]
    assert cap.probed_at == "2026-10-14"
    assert set(cap.knobs) == {"effort"}
    assert cap.knobs["effort"].accepted == ("low", "medium", "high")
    assert cap.knobs["effort"].default == "medium"
    assert cap.default_variant == {"effort": "medium"}
    assert cap.context_window_tokens == 200_000


def test_gemini_4_carbon_stamped_from_listmodels_probe() -> None:
    """Production card: stamped from live ListModels probe (2026-11-12)."""
    cap = CURSOR_MODEL_CAPABILITIES["gemini-4-carbon"]
    assert cap.probed_at == "2026-11-12"
    assert set(cap.knobs) == {"effort"}
    assert cap.knobs["effort"].accepted == ("low", "medium", "high")
    assert cap.knobs["effort"].default == "medium"
    assert cap.default_variant == {"effort": "medium"}
    assert cap.context_window_tokens is None


def test_gemini_4_hydrogen_stamped_from_listmodels_probe() -> None:
    """Production card: stamped from live ListModels probe (2026-11-15)."""
    cap = CURSOR_MODEL_CAPABILITIES["gemini-4-hydrogen"]
    assert cap.probed_at == "2026-11-15"
    assert set(cap.knobs) == {"effort"}
    assert cap.knobs["effort"].accepted == ("low", "medium", "high", "xhigh")
    assert cap.knobs["effort"].default == "high"
    assert cap.default_variant == {"effort": "high"}
    assert cap.context_window_tokens is None


def test_gemini_4_neon_stamped_from_docs_and_hydrogen_parity() -> None:
    """Production card: cursor.com/docs 2026-11-19; knobs mirror Hydrogen until ListModels probe."""
    cap = CURSOR_MODEL_CAPABILITIES["gemini-4-neon"]
    assert cap.probed_at == "2026-11-19"
    assert set(cap.knobs) == {"effort"}
    assert cap.knobs["effort"].accepted == ("low", "medium", "high", "xhigh")
    assert cap.knobs["effort"].default == "high"
    assert cap.default_variant == {"effort": "high"}
    assert cap.instruction_profile == "reasoner"
    assert cap.context_window_tokens is None


def test_gemini_3_7_flash_stamped_from_listmodels_probe() -> None:
    """Production card: stamped from live ListModels probe (2026-10-17)."""
    cap = CURSOR_MODEL_CAPABILITIES["gemini-3.7-flash"]
    assert cap.probed_at == "2026-10-17"
    assert set(cap.knobs) == {"effort"}
    assert cap.knobs["effort"].accepted == ("low", "medium", "high")
    assert cap.knobs["effort"].default == "high"
    assert cap.default_variant == {"effort": "high"}


def test_model_capability_default_instruction_profile_is_mechanical() -> None:
    cap = ModelCapability(knobs={}, default_variant={})
    assert cap.instruction_profile == "mechanical"


def test_grok_4_5_stamped_from_live_catalog() -> None:
    """Production card: live catalog GET :8091/api/v1/cursor/catalog 2026-11-21."""
    cap = CURSOR_MODEL_CAPABILITIES["grok-4.5"]
    assert cap.probed_at == "2026-11-21"
    assert set(cap.knobs) == {"effort", "fast"}
    assert cap.knobs["effort"].accepted == ("low", "medium", "high")
    assert cap.knobs["effort"].default == "high"
    assert cap.knobs["fast"].accepted == ("false", "true")
    assert cap.knobs["fast"].default == "true"
    assert cap.default_variant == {"effort": "high", "fast": "true"}
    assert cap.instruction_profile == "reasoner"
    assert cap.context_window_tokens == 256_000


def test_gpt_6_2_sol_stamped_from_listmodels_probe() -> None:
    """Production card: stamped from live ListModels probe (2026-12-03)."""
    cap = CURSOR_MODEL_CAPABILITIES["gpt-6.2-sol"]
    assert cap.probed_at == "2026-12-03"
    assert set(cap.knobs) == {"context", "reasoning", "fast"}
    assert cap.knobs["reasoning"].accepted == (
        "low",
        "medium",
        "high",
        "xhigh",
        "max",
    )
    assert cap.default_variant == {
        "context": "1m",
        "reasoning": "high",
        "fast": "false",
    }


def test_governed_rows_carry_instruction_profile_classifications() -> None:
    assert len(CURSOR_MODEL_CAPABILITIES) == 30
    opus55 = CURSOR_MODEL_CAPABILITIES["claude-opus-5-5"]
    assert set(opus55.knobs) == {"context", "effort", "fast"}
    assert opus55.fixed_params == {"cyber": "false"}
    assert opus55.default_variant == {
        "cyber": "false",
        "context": "1m",
        "effort": "medium",
        "fast": "false",
    }
    assert opus55.probed_at == "2026-11-16"
    fable52 = CURSOR_MODEL_CAPABILITIES["claude-fable-5-2"]
    assert set(fable52.knobs) == {"context", "effort", "fast"}
    assert fable52.default_variant == {
        "context": "1m",
        "effort": "high",
        "fast": "false",
    }
    assert fable52.probed_at == "2026-11-16"
    sonnet5 = CURSOR_MODEL_CAPABILITIES["claude-sonnet-5"]
    sonnet55 = CURSOR_MODEL_CAPABILITIES["claude-sonnet-5-5"]
    assert set(sonnet55.knobs) == {"context", "effort"}
    assert sonnet55.knobs["context"].accepted == ("300k", "1m")
    assert sonnet55.knobs["context"].default == "1m"
    assert sonnet55.knobs["effort"].accepted == (
        "low",
        "medium",
        "high",
        "xhigh",
        "max",
    )
    assert sonnet55.fixed_params == sonnet5.fixed_params
    assert sonnet55.default_variant == {"context": "1m", "effort": "high"}
    assert sonnet55.probed_at == "2026-11-16"
    for model_id, expected in _GOVERNED_INSTRUCTION_PROFILES.items():
        assert CURSOR_MODEL_CAPABILITIES[model_id].instruction_profile == expected


def test_model_capability_frozen_round_trip() -> None:
    cap = CURSOR_MODEL_CAPABILITIES["composer-2.5"]
    round_trip = ModelCapability(
        knobs=cap.knobs,
        default_variant=cap.default_variant,
        fixed_params=cap.fixed_params,
        instruction_profile=cap.instruction_profile,
        context_window_tokens=cap.context_window_tokens,
        probed_at=cap.probed_at,
    )
    assert round_trip == cap
    assert cap.context_window_tokens == 200_000
    with pytest.raises(AttributeError):
        cap.instruction_profile = "reasoner"  # type: ignore[misc]


def test_opus_default_variant_includes_cyber_for_live_parity() -> None:
    cap = CURSOR_MODEL_CAPABILITIES["claude-opus-4-8"]
    assert cap.fixed_params == {"cyber": "false"}
    assert cap.default_variant["cyber"] == "false"


def test_to_model_card_dict_projects_knobs_and_fixed_params() -> None:
    cap = CURSOR_MODEL_CAPABILITIES["claude-opus-4-8"]
    card = to_model_card_dict(cap)
    assert set(card) == {"knobs", "fixed_params", "instruction_profile"}
    assert card["fixed_params"] == {"cyber": "false"}
    assert card["instruction_profile"] == "reasoner"
    assert "effort" in card["knobs"]
    assert card["knobs"]["effort"]["accepted"] == [
        "low",
        "medium",
        "high",
        "xhigh",
        "max",
    ]


def test_effort_knob_name_prefers_effort_then_reasoning() -> None:
    assert effort_knob_name("claude-opus-5") == "effort"
    assert effort_knob_name("gpt-5.6-sol") == "reasoning"
    assert effort_knob_name("composer-2.5") is None
    assert effort_knob_name("gemini-3.6-flash") == "effort"
    assert effort_knob_name("gemini-3.7-flash") == "effort"


def test_suggest_effort_knobs_accepted_and_empty() -> None:
    assert suggest_effort_knobs("claude-opus-5", "low") == {"effort": "low"}
    assert suggest_effort_knobs("gpt-5.6-sol", "low") == {"reasoning": "low"}
    assert suggest_effort_knobs("gpt-5.6-sol", "xhigh") == {"reasoning": "xhigh"}
    assert suggest_effort_knobs("grok-4.7", "xhigh") == {"effort": "xhigh"}
    assert suggest_effort_knobs("grok-4.7", "max") == {}
    assert suggest_effort_knobs("composer-2.5", "low") == {}


def test_effective_knobs_grok_omit_path_fast_true() -> None:
    """Grok caller omits fast → stamp includes descriptor default fast=true."""
    assert effective_knobs("grok-4.7", {"effort": "xhigh"}) == {
        "context": "256k",
        "effort": "xhigh",
        "fast": "true",
    }


def test_effective_knobs_explicit_fast_false() -> None:
    """Caller fast=false wins over the omit-path card default."""
    assert effective_knobs("grok-4.7", {"effort": "xhigh", "fast": "false"}) == {
        "context": "256k",
        "effort": "xhigh",
        "fast": "false",
    }


def test_effective_knobs_explicit_fast_true() -> None:
    assert effective_knobs("grok-4.7", {"effort": "xhigh", "fast": "true"}) == {
        "context": "256k",
        "effort": "xhigh",
        "fast": "true",
    }


def test_effective_knobs_drops_invalid_override() -> None:
    assert effective_knobs("grok-4.7", {"effort": "max", "fast": "true"}) == {
        "context": "256k",
        "fast": "true",
    }


def test_effective_knobs_warns_invalid_effort_value(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger="cursor_capabilities.cursor_capabilities")
    assert effective_knobs("grok-4.7", {"effort": "max"}) == {
        "context": "256k",
        "fast": "true",
    }
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    msg = warnings[0].message
    assert "grok-4.7" in msg
    assert "effort" in msg
    assert "max" in msg
    assert "high" in msg


def test_effective_knobs_warns_no_such_knob(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="cursor_capabilities.cursor_capabilities")
    assert effective_knobs("composer-2.5", {"effort": "high"}) == {"fast": "true"}
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    msg = warnings[0].message
    assert "composer-2.5" in msg
    assert "effort" in msg
    assert "high" in msg
    assert "absent" in msg


def test_effective_knobs_accepted_values_no_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger="cursor_capabilities.cursor_capabilities")
    assert effective_knobs("grok-4.7", {"effort": "xhigh", "fast": "true"}) == {
        "context": "256k",
        "effort": "xhigh",
        "fast": "true",
    }
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings == []
