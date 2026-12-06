"""Tests for breadth-recon Explore-default closeout verification."""

from __future__ import annotations

import json

import pytest
from implement_admission.closeout_models import (
    EffectEntry,
    EffectsManifest,
    SurfaceSection,
)

from services.git_integration_worker.cursor_sdk_breadth_recon import (
    amend_breadth_recon_gaps,
    breadth_recon_deviation,
    packet_owes_breadth_recon,
)
from services.git_integration_worker.cursor_sdk_packet import (
    TIER_B_MAX_IN_SEAT_READ_TOOL_CALLS,
    TIER_B_MAX_TOTAL_TOOL_CALLS,
    resolve_prompt_preamble,
)
from services.git_integration_worker.cursor_sdk_subagent_capture import (
    SUBAGENTS_SURFACE,
)


def test_packet_preamble_includes_breadth_recon_block() -> None:
    preamble = resolve_prompt_preamble(
        handoff_contract="investigate",
        prompt_preamble=None,
        inferred_contract=None,
    )
    assert "BREADTH RECON — IN-SEAT / DISPATCH DEFAULT" in preamble
    assert "PROHIBITED on cursor-sdk" in preamble
    assert 'Task(subagent_type="explore"' not in preamble
    assert "recon_method:" in preamble
    assert "TIER-B READ/TOOL-CALL BUDGET" in preamble
    assert str(TIER_B_MAX_IN_SEAT_READ_TOOL_CALLS) in preamble
    assert str(TIER_B_MAX_TOTAL_TOOL_CALLS) in preamble


def test_packet_preamble_implement_omits_breadth_recon_block() -> None:
    preamble = resolve_prompt_preamble(
        handoff_contract="implement",
        prompt_preamble=None,
        inferred_contract=None,
        resolved_model="cursor/composer-2.5",
        lane="B",
    )
    assert "BREADTH RECON — IN-SEAT / DISPATCH DEFAULT" not in preamble
    assert "LEAF EXECUTION INVARIANT" in preamble


_TIER_C_TASK_PROHIBITION = (
    "Native Cursor Task subagents (explore, generalPurpose, shell, etc.) are "
    "PROHIBITED on cursor-sdk — use bounded in-seat Grep/Read/Glob instead."
)


@pytest.mark.offline
def test_tier_c_assembled_packet_includes_task_subagent_prohibition() -> None:
    """Tier-C leaf preamble must surface in assembled text, not only in the constant."""
    preamble = resolve_prompt_preamble(
        handoff_contract="implement",
        prompt_preamble=None,
        inferred_contract="implement",
        lane="B",
        lane_worktree="/tmp/lane-worktree",
        delegation_tier="C",
        existing_text="contract: implement\nDo the thing.\n",
    )
    assert _TIER_C_TASK_PROHIBITION in preamble
    assert "BREADTH RECON — IN-SEAT / DISPATCH DEFAULT" not in preamble
    assert "team_dispatch(seat=cursor-sdk" not in preamble


@pytest.mark.offline
def test_non_tier_c_still_includes_breadth_recon_not_leaf_task_line() -> None:
    preamble = resolve_prompt_preamble(
        handoff_contract="investigate",
        prompt_preamble=None,
        inferred_contract=None,
        delegation_tier="B",
    )
    assert "BREADTH RECON — IN-SEAT / DISPATCH DEFAULT" in preamble
    assert _TIER_C_TASK_PROHIBITION not in preamble


def test_packet_preamble_none_is_freeform() -> None:
    """``contract=freeform``: no harness stack; posture slash is the judgment floor."""
    preamble = resolve_prompt_preamble(
        handoff_contract="freeform",
        prompt_preamble=None,
        inferred_contract=None,
        lane="B",
        lane_branch="cursor-sdk/lane-11651",
    )
    assert preamble.startswith("/reasoning-posture")
    assert "Use the `reasoning-posture` skill" in preamble
    assert "BREADTH RECON — IN-SEAT / DISPATCH DEFAULT" not in preamble
    assert "DURABLE DELIVERABLE ROUTING" not in preamble
    assert "LANE-B BRANCH CONTRACT" not in preamble


@pytest.mark.parametrize(
    ("contract", "expected"),
    [
        ("investigate", True),
        ("none", True),
        ("implement", False),
        ("pure-mechanical", False),
    ],
)
def test_packet_owes_breadth_recon_by_contract(contract: str, expected: bool) -> None:
    assert packet_owes_breadth_recon(contract=contract) is expected


def test_breadth_recon_deviation_when_investigate_without_explore() -> None:
    wrapper = json.dumps(
        {
            "contract": "investigate",
            "effects_manifest": {
                "dispatch_id": "d1",
                "thread_id": "t1",
                "surfaces": {
                    SUBAGENTS_SURFACE: {
                        "surface": SUBAGENTS_SURFACE,
                        "source": "stream",
                        "entries": [],
                        "authority_class": "observed",
                        "absence_semantics": "absence=zero",
                    }
                },
            },
        }
    )
    assert (
        breadth_recon_deviation(
            body="status: complete\nac_verdict: done",
            wrapper_text=wrapper,
        )
        == "recon:breadth_explore_not_used"
    )


def test_breadth_recon_suppressed_when_explore_used() -> None:
    manifest = EffectsManifest(
        dispatch_id="d1",
        thread_id="t1",
        surfaces={
            SUBAGENTS_SURFACE: SurfaceSection(
                surface=SUBAGENTS_SURFACE,
                source="stream",
                entries=[
                    EffectEntry(op="Task", target="explore", identity="c1"),
                ],
                authority_class="observed",
                absence_semantics="absence=zero",
            )
        },
    )
    wrapper = json.dumps(
        {"contract": "investigate", "effects_manifest": manifest.model_dump()}
    )
    assert (
        breadth_recon_deviation(body="status: complete", wrapper_text=wrapper) is None
    )


def test_breadth_recon_suppressed_when_recon_method_documented() -> None:
    wrapper = json.dumps({"contract": "investigate", "effects_manifest": {}})
    body = "status: complete\nrecon_method: in-seat — loci known from packet path list"
    assert breadth_recon_deviation(body=body, wrapper_text=wrapper) is None


def test_amend_breadth_recon_is_advisory_does_not_clamp_status() -> None:
    wrapper = json.dumps({"contract": "investigate", "effects_manifest": {}})
    payload = amend_breadth_recon_gaps(
        "status: complete",
        status="complete",
        source="section2_bus",
        wrapper_text=wrapper,
    )
    assert payload.status == "complete"
    assert "recon:breadth_explore_not_used" in payload.body


