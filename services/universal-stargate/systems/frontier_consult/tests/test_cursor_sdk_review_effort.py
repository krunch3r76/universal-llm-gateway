"""Review-path cursor-sdk effort maps to card ``model_knobs.effort``."""

from __future__ import annotations

import pytest

from systems.frontier_consult.admission import FrontierEndpointError
from systems.frontier_consult.cursor_sdk_reasoning_effort_reject import (
    reject_nonempty_reasoning_effort,
)
from systems.frontier_consult.cursor_sdk_review_effort import (
    apply_review_path_effort_knobs,
)


def test_remaps_reasoning_effort_in_model_knobs_for_grok45_check_review() -> None:
    knobs, effort = apply_review_path_effort_knobs(
        resolved_model="cursor/grok-4.5",
        contract="check-review",
        model_knobs={"reasoning_effort": "high"},
        reasoning_effort=None,
    )
    assert effort is None
    assert knobs == {"effort": "high"}


def test_folds_top_level_reasoning_effort_low_on_grok45_code_review() -> None:
    knobs, effort = apply_review_path_effort_knobs(
        resolved_model="cursor/grok-4.5",
        contract="code-review",
        model_knobs=None,
        reasoning_effort="low",
    )
    assert effort is None
    assert knobs == {"effort": "low"}


def test_grok45_review_xhigh_still_reaches_reject_guard() -> None:
    knobs, effort = apply_review_path_effort_knobs(
        resolved_model="cursor/grok-4.5",
        contract="code-review",
        model_knobs=None,
        reasoning_effort="xhigh",
    )
    assert effort == "xhigh"
    with pytest.raises(FrontierEndpointError) as exc_info:
        reject_nonempty_reasoning_effort(
            request_id="r1",
            resolved_model="cursor/grok-4.5",
            reasoning_effort=effort,
        )
    err = exc_info.value
    assert err.status_code == 422
    assert err.code == "reasoning_effort_not_supported"
    assert err.field == "reasoning_effort"
    assert err.details is not None
    assert err.details["suggested_model_knobs"] == {}
    assert err.details["supported"] == ["low", "medium", "high"]
    assert knobs is not None and knobs.get("effort") == "high"


def test_folds_top_level_reasoning_effort_on_code_review() -> None:
    knobs, effort = apply_review_path_effort_knobs(
        resolved_model="cursor/grok-4.5",
        contract="code-review",
        model_knobs=None,
        reasoning_effort="high",
    )
    assert effort is None
    assert knobs == {"effort": "high"}


def test_non_review_job_unchanged() -> None:
    knobs, effort = apply_review_path_effort_knobs(
        resolved_model="cursor/grok-4.5",
        contract="implement",
        model_knobs={"reasoning_effort": "high"},
        reasoning_effort="high",
    )
    assert knobs == {"reasoning_effort": "high"}
    assert effort == "high"


def test_fable_52_check_review_defaults_effort_high() -> None:
    knobs, effort = apply_review_path_effort_knobs(
        resolved_model="cursor/fable-5-2",
        contract="check-review",
        model_knobs=None,
        reasoning_effort=None,
    )
    assert effort is None
    assert knobs == {"effort": "high"}


def test_grok45_check_review_align_knob_resolution_accepted_high() -> None:
    from systems.frontier_consult.cursor_sdk_alignment import align_cursor_knobs

    knobs, effort = apply_review_path_effort_knobs(
        resolved_model="cursor/grok-4.5",
        contract="check-review",
        model_knobs=None,
        reasoning_effort="high",
    )
    assert effort is None
    result = align_cursor_knobs(
        resolved_model="cursor/grok-4.5",
        contract="check-review",
        model_knobs=knobs,
    )
    resolution = result.knob_resolution_as_dicts()["effort"]
    assert resolution["status"] == "accepted"
    assert resolution["forwarded"] == "high"
    assert result.aligned_knobs["effort"] == "high"
