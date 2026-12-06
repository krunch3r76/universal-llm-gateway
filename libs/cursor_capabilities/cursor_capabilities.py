"""Shared plain-data Cursor model capability descriptor (no cursor_sdk dependency)."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Final

from effort_vocabulary import WIRE_LADDER

# Full wire ladder for models that accept every rung; capability subsets below.
_FULL_EFFORT: Final[tuple[str, ...]] = WIRE_LADDER

logger = logging.getLogger(__name__)

__all__ = [
    "CURSOR_BARE_ALIASES",
    "CURSOR_DENIED_MODELS",
    "CURSOR_SDK_ADMITTED_MODELS",
    "CURSOR_MODEL_CAPABILITIES",
    "DESCRIPTOR_VERSION",
    "KnobSpec",
    "ModelCapability",
    "CARD_TO_LIVE_MODEL_ID",
    "canonical_cursor_bare_id",
    "catalog_divergences",
    "fold_cursor_bare_id",
    "live_model_id",
    "default_variant",
    "effort_knob_name",
    "is_cursor_model_denied",
    "is_cursor_sdk_model_admitted",
    "cursor_sdk_model_set_details",
    "cursor_sdk_model_set_fix_hint",
    "suggest_effort_knobs",
    "supported_knobs",
    "to_model_card_dict",
]

DESCRIPTOR_VERSION: Final[str] = "2026-12-04"

# Emergency denylist for cursor-sdk substrate admission (bare ids, lowercased).
# Dispatch refuse/override for barred models lives in route_policy ``model_bans``;
# keep this empty so admit gates — not sdk_generate_model_invalid — govern bans.
CURSOR_DENIED_MODELS: Final[frozenset[str]] = frozenset()

# Cursor-sdk generate admits only these bare wire ids (pair allowlist).
CURSOR_SDK_ADMITTED_MODELS: Final[frozenset[str]] = frozenset(
    {"composer-2.5", "grok-4.5", "grok-4.7"}
)

CURSOR_SDK_ADMITTED_MODELS_PREFIXED: Final[tuple[str, ...]] = (
    "cursor/composer-2.5",
    "cursor/grok-4.5",
    "cursor/grok-4.7",
)


def cursor_sdk_model_set_fix_hint(*, explicit_pin: bool = False) -> str:
    """Actionable hint when a cursor-sdk model pin fails admission."""
    if explicit_pin:
        return (
            "Explicit cursor-sdk pins must name a carded cursor/ id on the "
            "Cursor Models or Other Models pool; omit model= for composer-2.5 "
            "or grok-4.7 defaults."
        )
    return (
        "Omit-model on cursor-sdk resolves to cursor/composer-2.5 or "
        "cursor/grok-4.7; pin model= explicitly for Other Models pool ids "
        "(e.g. cursor/claude-opus-5-5)."
    )


def cursor_sdk_model_set_details(
    *, requested_model: str | None = None, explicit_pin: bool = False
) -> dict[str, Any]:
    """Shared Stargate ``details`` payload for model-set refusals."""
    details: dict[str, Any] = {
        "fix_hint": cursor_sdk_model_set_fix_hint(explicit_pin=explicit_pin),
        "allowed_models": list(CURSOR_SDK_ADMITTED_MODELS_PREFIXED),
    }
    if requested_model is not None:
        details["requested_model"] = requested_model
        details["retryable"] = False
    return details


def is_cursor_sdk_model_admitted(model: str, *, explicit_pin: bool = False) -> bool:
    """True when *model* is admitted for cursor-sdk generate.

    Omit path (``explicit_pin=False``): only ``CURSOR_SDK_ADMITTED_MODELS``.
    Explicit ``model=`` pin (``explicit_pin=True``): any carded cursor id; Other
    Models pool pins still pass through the pool fence at prepare time.
    """
    if not model or not str(model).strip():
        return False
    try:
        bare = canonical_cursor_bare_id(model)
    except ValueError:
        return False
    if is_cursor_model_denied(model):
        return False
    if explicit_pin:
        return bare in CURSOR_MODEL_CAPABILITIES
    return bare in CURSOR_SDK_ADMITTED_MODELS


@dataclass(frozen=True, slots=True)
class KnobSpec:
    accepted: tuple[str, ...]
    default: str | None = None


@dataclass(frozen=True, slots=True)
class ModelCapability:
    knobs: Mapping[str, KnobSpec]
    default_variant: Mapping[str, str]
    fixed_params: Mapping[str, str] = field(default_factory=dict)
    instruction_profile: str = "mechanical"
    # Non-null when a ListModels probe stamped this card entry; admit requires it.
    probed_at: str | None = None
    # Context window of the served model, when operator-verified. Drives the
    # headless CONTEXT_BUDGET stop. ``None`` means no verified window — callers
    # do not substitute a flat token default.
    context_window_tokens: int | None = None


def _knob_card_entry(spec: KnobSpec) -> dict[str, Any]:
    entry: dict[str, Any] = {"accepted": list(spec.accepted)}
    if spec.default is not None:
        entry["default"] = spec.default
    return entry


def to_model_card_dict(cap: ModelCapability) -> dict[str, Any]:
    """Neutral model-card projection for the cursor-sdk substrate.

    Shared key vocabulary: ``knobs``, ``fixed_params``, and ``api_surface`` only
    on the cloud side. Distinct from provider wire-body projection.
    """
    return {
        "knobs": {name: _knob_card_entry(spec) for name, spec in cap.knobs.items()},
        "fixed_params": dict(cap.fixed_params),
        "instruction_profile": cap.instruction_profile,
    }


def catalog_divergences(
    live_catalog: Mapping[str, Mapping[str, object]],
) -> list[str]:
    """Compare a projected live catalog against ``CURSOR_MODEL_CAPABILITIES``."""
    errors: list[str] = []
    for model_id, capability in CURSOR_MODEL_CAPABILITIES.items():
        live = live_catalog.get(model_id)
        if live is None:
            live = live_catalog.get(live_model_id(model_id))
        if live is None:
            errors.append(f"missing model {model_id!r} in live catalog")
            continue
        live_knobs = live.get("knobs")
        if not isinstance(live_knobs, Mapping):
            errors.append(f"model {model_id!r}: live knobs not a mapping")
            continue
        for knob_name, spec in capability.knobs.items():
            live_values = live_knobs.get(knob_name)
            if live_values is None:
                errors.append(f"model {model_id!r}: missing knob {knob_name!r}")
                continue
            if frozenset(live_values) != frozenset(spec.accepted):
                errors.append(
                    f"model {model_id!r}: knob {knob_name!r} accepted "
                    f"{tuple(live_values)!r} != descriptor {spec.accepted!r}"
                )
        live_default = live.get("default_variant")
        if not isinstance(live_default, Mapping):
            errors.append(f"model {model_id!r}: live default_variant not a mapping")
            continue
        if dict(live_default) != dict(capability.default_variant):
            errors.append(
                f"model {model_id!r}: default_variant "
                f"{dict(live_default)!r} != descriptor "
                f"{dict(capability.default_variant)!r}"
            )
    return errors


def is_judgment_profile_mismatch(*, role: str, model: str) -> bool:
    """True when a mechanical cursor model is requested on a judgment role."""
    from implement_admission.check_review_substrate import (
        CheckReviewAdmissionReject,
        evaluate_check_review_admission,
    )

    verdict = evaluate_check_review_admission(
        role,
        model,
        api_role_with_cursor_on_api_profile=True,
    )
    return isinstance(verdict, CheckReviewAdmissionReject) and verdict.code == (
        "profile_mismatch"
    )


CURSOR_MODEL_CAPABILITIES: Final[dict[str, ModelCapability]] = {
    "composer-2.5": ModelCapability(
        knobs={
            "fast": KnobSpec(accepted=("false", "true"), default="true"),
        },
        default_variant={"fast": "true"},
        instruction_profile="mechanical",
        # Operator-verified 2026-09-12 21:50 PT.
        context_window_tokens=200_000,
        # Live ListModels probe 2026-10-01.
        probed_at="2026-10-01",
    ),
    "claude-opus-5": ModelCapability(
        knobs={
            "thinking": KnobSpec(accepted=("false", "true"), default="true"),
            "context": KnobSpec(accepted=("300k", "1m"), default="1m"),
            "effort": KnobSpec(accepted=_FULL_EFFORT),
            "fast": KnobSpec(accepted=("false", "true")),
        },
        fixed_params={"cyber": "false"},
        default_variant={
            "cyber": "false",
            "thinking": "true",
            "context": "1m",
            "effort": "high",
            "fast": "false",
        },
        instruction_profile="reasoner",
        # Live ListModels probe 2026-10-03.
        probed_at="2026-10-03",
    ),
    # Opus 5.5 — live catalog GET :8091/api/v1/cursor/catalog 2026-11-16:
    # context, effort, fast (no thinking knob on wire).
    "claude-opus-5-5": ModelCapability(
        knobs={
            "context": KnobSpec(accepted=("300k", "1m"), default="1m"),
            "effort": KnobSpec(accepted=_FULL_EFFORT),
            "fast": KnobSpec(accepted=("false", "true")),
        },
        fixed_params={"cyber": "false"},
        default_variant={
            "cyber": "false",
            "context": "1m",
            "effort": "medium",
            "fast": "false",
        },
        instruction_profile="reasoner",
        probed_at="2026-11-16",
    ),
    "claude-opus-4-8": ModelCapability(
        knobs={
            "thinking": KnobSpec(accepted=("false", "true"), default="true"),
            "context": KnobSpec(accepted=("300k", "1m"), default="1m"),
            "effort": KnobSpec(accepted=_FULL_EFFORT),
            "fast": KnobSpec(accepted=("false", "true")),
        },
        fixed_params={"cyber": "false"},
        default_variant={
            "cyber": "false",
            "thinking": "true",
            "context": "1m",
            "effort": "high",
            "fast": "false",
        },
        instruction_profile="reasoner",
        # Knob surface aligned with claude-opus-5 family; stamp for cursor-sdk admit.
        probed_at="2026-10-03",
    ),
    "claude-sonnet-5": ModelCapability(
        knobs={
            "thinking": KnobSpec(accepted=("false", "true"), default="true"),
            "context": KnobSpec(accepted=("300k", "1m"), default="1m"),
            "effort": KnobSpec(accepted=_FULL_EFFORT),
        },
        default_variant={
            "thinking": "true",
            "context": "1m",
            "effort": "high",
        },
        instruction_profile="reasoner",
        # Live ListModels probe 2026-07-14 — same knob surface as claude-fable-5.
        probed_at="2026-07-14",
    ),
    # Sonnet 5.5 — live catalog GET :8091/api/v1/cursor/catalog 2026-11-16:
    # context, reasoning_effort (no thinking knob on wire).
    "claude-sonnet-5-5": ModelCapability(
        knobs={
            "context": KnobSpec(accepted=("300k", "1m"), default="1m"),
            "effort": KnobSpec(accepted=_FULL_EFFORT),
        },
        default_variant={
            "context": "1m",
            "effort": "high",
        },
        instruction_profile="reasoner",
        probed_at="2026-11-16",
    ),
    # Live ListModels probe 2026-07-14 — same knob surface as claude-sonnet-5
    # (thinking/context/effort; no fast; no cyber fixed_param).
    "claude-fable-5": ModelCapability(
        knobs={
            "thinking": KnobSpec(accepted=("false", "true"), default="true"),
            "context": KnobSpec(accepted=("300k", "1m"), default="1m"),
            "effort": KnobSpec(accepted=_FULL_EFFORT),
        },
        default_variant={
            "thinking": "true",
            "context": "1m",
            "effort": "high",
        },
        instruction_profile="reasoner",
        probed_at="2026-07-14",
    ),
    # Fable 5.1 (Anthropic launch 2026-09-01, API id claude-fable-5-1) — same
    # knob surface as claude-fable-5; headline $/M unchanged (cache reads only).
    "claude-fable-5-1": ModelCapability(
        knobs={
            "thinking": KnobSpec(accepted=("false", "true"), default="true"),
            "context": KnobSpec(accepted=("300k", "1m"), default="1m"),
            "effort": KnobSpec(accepted=_FULL_EFFORT),
        },
        default_variant={
            "thinking": "true",
            "context": "1m",
            "effort": "high",
        },
        instruction_profile="reasoner",
        # Live ListModels probe 2026-10-03.
        probed_at="2026-10-03",
    ),
    # Fable 5.2 — live catalog GET :8091/api/v1/cursor/catalog 2026-11-16:
    # context, effort, fast (no thinking knob on wire).
    "claude-fable-5-2": ModelCapability(
        knobs={
            "context": KnobSpec(accepted=("300k", "1m"), default="1m"),
            "effort": KnobSpec(accepted=_FULL_EFFORT, default="high"),
            "fast": KnobSpec(accepted=("false", "true")),
        },
        default_variant={
            "context": "1m",
            "effort": "high",
            "fast": "false",
        },
        instruction_profile="reasoner",
        probed_at="2026-11-16",
    ),
    # Routed-but-untrusted consult models (team_dispatch reviewer/skeptic/cheap-recon
    # targets) promoted into the trusted dispatch allowlist. Allowlist = trust/route
    # boundary, not a catalog mirror — narrow set wins on reversibility + trust hygiene
    # (thread 3765 Task B; decision:cursor-sdk-018-feature-uptake).
    "gpt-5.5": ModelCapability(
        knobs={
            "context": KnobSpec(accepted=("272k", "1m"), default="272k"),
            "reasoning": KnobSpec(
                accepted=("none", "low", "medium", "high", "extra-high")
            ),
            "fast": KnobSpec(accepted=("false", "true")),
        },
        default_variant={"context": "272k", "reasoning": "medium", "fast": "false"},
        instruction_profile="reasoner",
        probed_at="2026-10-16",
    ),
    # GPT-5.6 family (GA 2026-07-09) — knobs mirrored from gpt-5.5 until live
    # ListModels widens accepted sets. Prefer explicit tier ids; bare gpt-5.6 → Sol.
    "gpt-5.6-sol": ModelCapability(
        knobs={
            "context": KnobSpec(accepted=("272k", "1m"), default="272k"),
            "reasoning": KnobSpec(
                accepted=("none", "low", "medium", "high", "xhigh", "max")
            ),
            "fast": KnobSpec(accepted=("false", "true")),
        },
        default_variant={"context": "272k", "reasoning": "medium", "fast": "false"},
        instruction_profile="reasoner",
        probed_at="2026-10-16",
    ),
    "gpt-5.6-terra": ModelCapability(
        knobs={
            "context": KnobSpec(accepted=("272k", "1m"), default="272k"),
            "reasoning": KnobSpec(
                accepted=("none", "low", "medium", "high", "xhigh", "max")
            ),
            "fast": KnobSpec(accepted=("false", "true")),
        },
        default_variant={"context": "272k", "reasoning": "medium", "fast": "false"},
        instruction_profile="reasoner",
        probed_at="2026-10-16",
    ),
    "gpt-5.6-luna": ModelCapability(
        knobs={
            "context": KnobSpec(accepted=("272k", "1m"), default="272k"),
            "reasoning": KnobSpec(
                accepted=("none", "low", "medium", "high", "xhigh", "max")
            ),
            "fast": KnobSpec(accepted=("false", "true")),
        },
        default_variant={"context": "272k", "reasoning": "medium", "fast": "false"},
        instruction_profile="reasoner",
        probed_at="2026-10-16",
    ),
    # GPT-6.2 only — live ListModels GET :8091/api/v1/cursor/catalog 2026-12-03.
    # Older GPT-6 / 6.1 tiers stay in Cursor's catalog but are not carded; admit
    # is blocked via route_policy model_bans (operator 2026-12-04).
    "gpt-6.2-astra": ModelCapability(
        knobs={
            "context": KnobSpec(accepted=("272k", "1m"), default="1m"),
            "reasoning": KnobSpec(accepted=("low", "medium", "high", "xhigh", "max")),
            "fast": KnobSpec(accepted=("false", "true")),
        },
        default_variant={"context": "1m", "reasoning": "high", "fast": "false"},
        instruction_profile="reasoner",
        probed_at="2026-12-03",
    ),
    "gpt-6.2-sol": ModelCapability(
        knobs={
            "context": KnobSpec(accepted=("272k", "1m"), default="1m"),
            "reasoning": KnobSpec(accepted=("low", "medium", "high", "xhigh", "max")),
            "fast": KnobSpec(accepted=("false", "true")),
        },
        default_variant={"context": "1m", "reasoning": "high", "fast": "false"},
        instruction_profile="reasoner",
        probed_at="2026-12-03",
    ),
    # Meta Muse Spark 1.3 (Cursor GA 2026-09-09) — first Meta provider model.
    # Knobs seeded from cursor.com/docs/models/muse-spark-1-3 (six effort levels,
    # 300k default / 1m Max Mode at the same rates); no live ListModels probe yet.
    "muse-spark-1.3": ModelCapability(
        knobs={
            "context": KnobSpec(accepted=("300k", "1m"), default="1m"),
            "effort": KnobSpec(
                accepted=("minimal", "low", "medium", "high", "xhigh", "max"),
                default="high",
            ),
        },
        default_variant={"context": "1m", "effort": "high"},
        instruction_profile="reasoner",
        probed_at="2026-10-16",
    ),
    # Meta Muse Wonder 1.0. Wire knob reasoning_effort (card ``effort``). The
    # ``1m`` context label is 1M tokens (Max Mode); card pins 300k standard
    # window for omit-path dispatch (same pattern as grok-4.7 vs 500k live).
    "muse-wonder-1.0": ModelCapability(
        knobs={
            "context": KnobSpec(accepted=("300k", "1m"), default="300k"),
            "effort": KnobSpec(
                accepted=("minimal", "low", "medium", "high", "xhigh", "max"),
                default="xhigh",
            ),
        },
        default_variant={"context": "300k", "effort": "xhigh"},
        instruction_profile="reasoner",
        context_window_tokens=300_000,
        probed_at="2026-10-16",
    ),
    # Cursor Grok 4.5. Live catalog GET :8091/api/v1/cursor/catalog 2026-11-21:
    # effort low|medium|high (no xhigh), fast; no context knob. Cursor docs +
    # forum: fixed 256k window (not the native xAI 500k). ListModels and
    # team_dispatch omit-path both default fast=true (card default, a:44605).
    # Effort default high per cursor.com/docs/models/grok-4-5. Callers that
    # want Standard set model_knobs.fast=false (judgment hops already do).
    "grok-4.5": ModelCapability(
        knobs={
            "effort": KnobSpec(accepted=("low", "medium", "high"), default="high"),
            "fast": KnobSpec(accepted=("false", "true"), default="true"),
        },
        default_variant={
            "effort": "high",
            "fast": "true",
        },
        instruction_profile="reasoner",
        context_window_tokens=256_000,
        probed_at="2026-11-21",
    ),
    # Cursor Grok 4.7. ListModels accepts context=256k|500k and its default
    # variant is 500k (long-context, 2× the standard rate). team_dispatch
    # defaults context to 256k unless the caller sets context=500k. Fast
    # omit-path default is true (card default, a:44605); callers set
    # model_knobs.fast=false for Standard. Effort's live parameter id is
    # reasoning_effort (see cursor_models). context_window_tokens is the
    # default window; the context knob is the two-window card.
    "grok-4.7": ModelCapability(
        knobs={
            "context": KnobSpec(accepted=("256k", "500k"), default="256k"),
            "effort": KnobSpec(
                accepted=("low", "medium", "high", "xhigh"), default="high"
            ),
            "fast": KnobSpec(accepted=("false", "true"), default="true"),
        },
        default_variant={
            "context": "256k",
            "effort": "high",
            "fast": "true",
        },
        instruction_profile="reasoner",
        context_window_tokens=256_000,
        # Live ListModels probe 2026-10-01.
        probed_at="2026-10-01",
    ),
    "gemini-3.5-flash": ModelCapability(
        knobs={},
        default_variant={},
        instruction_profile="mechanical",
        probed_at="2026-10-17",
    ),
    # GA 2026-07-21 — successor to gemini-3.5-flash; effort knob includes minimal
    # (capability subset — not WIRE_LADDER vocabulary).
    "gemini-3.6-flash": ModelCapability(
        knobs={
            "effort": KnobSpec(
                accepted=("minimal", "low", "medium", "high"), default="high"
            ),
        },
        default_variant={"effort": "high"},
        instruction_profile="mechanical",
        probed_at="2026-10-17",
    ),
    # Live ListModels probe 2026-10-17 (dispatch 3dedf4295603-0581f0b9)
    "gemini-3.7-flash": ModelCapability(
        knobs={
            "effort": KnobSpec(accepted=("low", "medium", "high"), default="high"),
        },
        default_variant={"effort": "high"},
        instruction_profile="mechanical",
        probed_at="2026-10-17",
    ),
    # Gemini 4 Argon (Google frontier, Cursor GA 2026-10-13). Live ListModels
    # probe 2026-10-14: id=gemini-4-argon, single parameter reasoning_effort
    # accepted=(low, medium, high), default_variant={reasoning_effort: medium},
    # no context parameter knob (Cursor standard Agent harness compacts at 200k).
    "gemini-4-argon": ModelCapability(
        knobs={
            "effort": KnobSpec(
                accepted=("low", "medium", "high"),
                default="medium",
            ),
        },
        default_variant={"effort": "medium"},
        instruction_profile="reasoner",
        context_window_tokens=200_000,
        probed_at="2026-10-14",
    ),
    # Gemini 4 Carbon (Google frontier). Live ListModels probe 2026-11-12:
    # id=gemini-4-carbon, parameter reasoning_effort accepted=(low, medium, high),
    # default_variant={reasoning_effort: medium}. Carbon follows Argon with more
    # thinking per task; context omitted (probe reports no context knob).
    "gemini-4-carbon": ModelCapability(
        knobs={
            "effort": KnobSpec(
                accepted=("low", "medium", "high"),
                default="medium",
            ),
        },
        default_variant={"effort": "medium"},
        instruction_profile="reasoner",
        probed_at="2026-11-12",
    ),
    # Gemini 4 Hydrogen (Google frontier, fast tier). Live ListModels probe
    # 2026-11-15: id=gemini-4-hydrogen, parameter reasoning_effort
    # accepted=(low, medium, high, xhigh), default_variant={reasoning_effort: high};
    # no context parameter knob (same pattern as Carbon).
    "gemini-4-hydrogen": ModelCapability(
        knobs={
            "effort": KnobSpec(
                accepted=("low", "medium", "high", "xhigh"),
                default="high",
            ),
        },
        default_variant={"effort": "high"},
        instruction_profile="reasoner",
        probed_at="2026-11-15",
    ),
    # Gemini 4 Neon (Google frontier, everyday agentic tier). Cursor docs
    # 2026-11-19: successor to Hydrogen. Knob surface mirrors Hydrogen until
    # a live ListModels probe re-stamps this card (cursor.com/docs/models/gemini-4-neon).
    "gemini-4-neon": ModelCapability(
        knobs={
            "effort": KnobSpec(
                accepted=("low", "medium", "high", "xhigh"),
                default="high",
            ),
        },
        default_variant={"effort": "high"},
        instruction_profile="reasoner",
        probed_at="2026-11-19",
    ),
    "glm-5.2": ModelCapability(
        knobs={
            "reasoning": KnobSpec(accepted=("high", "max"), default="high"),
        },
        default_variant={"reasoning": "high"},
        instruction_profile="reasoner",
        probed_at="2026-10-16",
    ),
    "kimi-k2.7-code": ModelCapability(
        knobs={},
        default_variant={},
        instruction_profile="mechanical",
        probed_at="2026-10-16",
    ),
    "claude-haiku-4-5": ModelCapability(
        knobs={
            "thinking": KnobSpec(accepted=("false", "true"), default="true"),
        },
        default_variant={"thinking": "true"},
        instruction_profile="mechanical",
        probed_at="2026-10-01",
    ),
    # Cursor Auto. ListModels id is ``default`` (no parameters). Card id is
    # ``auto`` so ``cursor/auto`` admits. ``fast`` and ``effort`` are absent:
    # Cursor picks the tier; callers must not send those knobs.
    # Live ListModels probe 2026-10-02: id=default, knobs=[], default variant [].
    "auto": ModelCapability(
        knobs={},
        default_variant={},
        instruction_profile="mechanical",
        probed_at="2026-10-02",
    ),
}

# Card id → ListModels id when they differ.
CARD_TO_LIVE_MODEL_ID: Final[dict[str, str]] = {"auto": "default"}

# Spelling aliases → CURSOR_MODEL_CAPABILITIES keys. Applied after cursor/
# strip + lowercase. Hyphen and dotted vendor slugs both fold.
CURSOR_BARE_ALIASES: Final[dict[str, str]] = {
    # cursor/fable-5-2: explicit model= pin only (never omit-model default). Hardest
    # ULG-host / grok-build-harness work; effort defaults high (Kaywan 2026-12-06).
    "fable-5-2": "claude-fable-5-2",
    "fable-5.2": "claude-fable-5-2",
    "fable-5.1": "claude-fable-5-1",
    "fable-5": "claude-fable-5",
    "opus-5": "claude-opus-5",
    "opus-5.5": "claude-opus-5-5",
    "opus-5-5": "claude-opus-5-5",
    "sonnet-5": "claude-sonnet-5",
    "sonnet-5.5": "claude-sonnet-5-5",
    "haiku-4.5": "claude-haiku-4-5",
}


def fold_cursor_bare_id(bare: str) -> str:
    """Map a lowercase bare id through ``CURSOR_BARE_ALIASES`` (identity if absent)."""
    lowered = bare.lower()
    if lowered.startswith("cursor/"):
        lowered = lowered.removeprefix("cursor/")
    return CURSOR_BARE_ALIASES.get(lowered, lowered)


def live_model_id(card_id: str) -> str:
    """ListModels id for a capability-card id (identity when unmapped)."""
    return CARD_TO_LIVE_MODEL_ID.get(card_id, card_id)


def canonical_cursor_bare_id(model: str) -> str:
    """Normalize a bare or ``cursor/``-prefixed id to lowercase bare wire id."""
    from model_id import ModelId

    parsed = ModelId.parse(model)
    if parsed.provider is not None and parsed.provider != "cursor":
        raise ValueError(
            f"model {parsed.original!r} has provider {parsed.provider!r}; "
            f"cursor canonicalization accepts bare ids or 'cursor/' prefix only"
        )
    return fold_cursor_bare_id(parsed.api_model_id.lower())


def is_cursor_model_denied(model: str) -> bool:
    """True when *model* canonicalizes to a member of ``CURSOR_DENIED_MODELS``."""
    bare = canonical_cursor_bare_id(model)
    return bare in {denied.lower() for denied in CURSOR_DENIED_MODELS}


def supported_knobs(model_id: str) -> Mapping[str, KnobSpec]:
    """Return knob specs for a canonical Cursor wire model id."""
    cap = CURSOR_MODEL_CAPABILITIES.get(fold_cursor_bare_id(model_id))
    if cap is None:
        return {}
    return cap.knobs


def default_variant(model_id: str) -> Mapping[str, str]:
    """Return the catalog default variant for a canonical Cursor wire model id."""
    cap = CURSOR_MODEL_CAPABILITIES.get(fold_cursor_bare_id(model_id))
    if cap is None:
        return {}
    return cap.default_variant


def context_window_tokens(model: str) -> int | None:
    """Verified context window for a bare or ``cursor/``-prefixed id; ``None`` when
    the card carries none or the id is not a Cursor model."""
    try:
        bare = canonical_cursor_bare_id(model)
    except ValueError:
        return None
    cap = CURSOR_MODEL_CAPABILITIES.get(bare)
    return cap.context_window_tokens if cap else None


def effort_knob_name(model_id: str) -> str | None:
    """Prefer ``effort`` then ``reasoning`` when the descriptor exposes either."""
    knobs = supported_knobs(model_id)
    if "effort" in knobs:
        return "effort"
    if "reasoning" in knobs:
        return "reasoning"
    return None


def effective_knobs(
    model_id: str,
    overrides: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Return aligned overrides plus descriptor omit-path defaults for event stamps.

    Used for ``model_knobs_requested`` on SDK queued/dispatched/completed events so
    the dispatch board folds bridge truth (``build_model_selection`` omit-path),
    not caller wire alone.
    """
    bare = canonical_cursor_bare_id(model_id)
    knob_specs = supported_knobs(bare)
    if not knob_specs:
        return dict(overrides or {})
    result: dict[str, str] = {}
    override_map = dict(overrides or {})
    for name, spec in knob_specs.items():
        if name in override_map:
            value = override_map[name]
            if value in spec.accepted:
                result[name] = value
            else:
                used = spec.default if spec.default is not None else "absent"
                logger.warning(
                    "%s knob %s=%s dropped (not in accepted); using %s",
                    bare,
                    name,
                    value,
                    used,
                )
        elif spec.default is not None:
            result[name] = spec.default
    for name, value in override_map.items():
        if name not in knob_specs:
            logger.warning(
                "%s knob %s=%s dropped (no such knob on model); using absent",
                bare,
                name,
                value,
            )
    return result


def suggest_effort_knobs(model_id: str, requested: str) -> dict[str, str]:
    """Remedy dict for callers: map *requested* onto the model's effort-like knob.

    Returns empty when the model has no effort-like knob or *requested* is not
    in that knob's accepted set. Never mutates aligned admission knobs.
    """
    name = effort_knob_name(model_id)
    if name is None:
        return {}
    spec = supported_knobs(model_id).get(name)
    if spec is None or requested not in spec.accepted:
        return {}
    return {name: requested}
