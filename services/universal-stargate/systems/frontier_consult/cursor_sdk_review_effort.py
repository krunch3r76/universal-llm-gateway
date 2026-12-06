"""Map review-class cursor-sdk effort onto card ``model_knobs`` (not ``reasoning_effort``)."""

from __future__ import annotations

from cursor_capabilities import canonical_cursor_bare_id, suggest_effort_knobs, supported_knobs

REVIEW_EFFORT_JOBS = frozenset({"check-review", "code-review", "delivery-review"})
_REVIEW_DEFAULT_HIGH_EFFORT_BARE = frozenset({"grok-4.5", "claude-fable-5-2"})


def apply_review_path_effort_knobs(
    *,
    resolved_model: str,
    contract: str,
    model_knobs: dict[str, str] | None,
    reasoning_effort: str | None,
) -> tuple[dict[str, str] | None, str | None]:
    """Fold review effort into ``model_knobs.effort`` and clear top-level ``reasoning_effort``.

    Only mutates on review-class jobs. For pair-admitted judgment models
    (``grok-4.5``, ``claude-fable-5-2``), defaults effort to ``high`` when no
    effort-like knob is present. Other models: remap mistaken
    ``model_knobs['reasoning_effort']`` only; omit auto-high.
    """
    job = (contract or "").strip().lower()
    if job not in REVIEW_EFFORT_JOBS:
        return model_knobs, reasoning_effort

    bare = canonical_cursor_bare_id(resolved_model)
    merged: dict[str, str] = dict(model_knobs or {})

    mistaken = merged.get("reasoning_effort")
    if mistaken and "effort" not in merged:
        suggested = suggest_effort_knobs(bare, mistaken)
        if suggested:
            del merged["reasoning_effort"]
            merged.update(suggested)

    top = (reasoning_effort or "").strip()
    if top and "effort" not in merged:
        suggested = suggest_effort_knobs(bare, top)
        if suggested:
            merged.update(suggested)
            reasoning_effort = None

    if (
        bare in _REVIEW_DEFAULT_HIGH_EFFORT_BARE
        and "effort" not in merged
        and "effort" in supported_knobs(bare)
    ):
        merged.update(suggest_effort_knobs(bare, "high"))

    if not merged:
        return model_knobs if model_knobs else None, reasoning_effort
    return merged, reasoning_effort