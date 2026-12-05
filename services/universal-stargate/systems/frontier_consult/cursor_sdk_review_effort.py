"""Map review-class cursor-sdk effort onto card ``model_knobs`` (not ``reasoning_effort``)."""

from __future__ import annotations

from cursor_capabilities import suggest_effort_knobs, supported_knobs

REVIEW_EFFORT_JOBS = frozenset({"check-review", "code-review", "delivery-review"})


def _bare_model_id(resolved_model: str) -> str:
    if resolved_model.startswith("cursor/"):
        return resolved_model.removeprefix("cursor/")
    return resolved_model


def apply_review_path_effort_knobs(
    *,
    resolved_model: str,
    contract: str,
    model_knobs: dict[str, str] | None,
    reasoning_effort: str | None,
) -> tuple[dict[str, str] | None, str | None]:
    """Fold review effort into ``model_knobs.effort`` and clear top-level ``reasoning_effort``.

    Only mutates on review-class jobs. For ``grok-4.5``, defaults effort to ``high``
    when no effort-like knob is present. Other models: remap mistaken
    ``model_knobs['reasoning_effort']`` only; omit auto-high.
    """
    job = (contract or "").strip().lower()
    if job not in REVIEW_EFFORT_JOBS:
        return model_knobs, reasoning_effort

    bare = _bare_model_id(resolved_model)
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

    if bare == "grok-4.5" and "effort" not in merged and "effort" in supported_knobs(bare):
        merged.update(suggest_effort_knobs(bare, "high"))

    if not merged:
        return model_knobs if model_knobs else None, reasoning_effort
    return merged, reasoning_effort