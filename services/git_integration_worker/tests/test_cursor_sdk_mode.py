"""Tests for cursor-sdk sdk_mode resolution and plan closeout gate."""

from __future__ import annotations

import pytest
from implement_admission.spec import CloseoutStatus, WorkOutcome

from services.git_integration_worker.cursor_sdk_mode import (
    ResolvedSdkMode,
    apply_plan_mode_closeout_gate,
    plan_admit_refusal,
    resolve_sdk_mode,
)
from services.git_integration_worker.models.cursor_api import CursorDispatchRequest


def _req(**overrides: object) -> CursorDispatchRequest:
    base = {
        "thread_id": "1",
        "model": "cursor/composer-2.5",
        "dispatch_id": "d1",
        "execution_id": "e1",
        "message": "hello",
    }
    base.update(overrides)
    return CursorDispatchRequest(**base)


def test_resolve_reports_plan_signal_source_wire() -> None:
    req = _req(sdk_mode="plan")
    resolved = resolve_sdk_mode(
        req, contract="consult", packet_text="", effective_read_only=False
    )
    assert resolved == ResolvedSdkMode(mode="plan", plan_signal_source="wire")


def test_resolve_reports_plan_signal_source_packet_frontmatter() -> None:
    req = _req(message="---\nsdk_mode: plan\n---\nbody")
    resolved = resolve_sdk_mode(
        req, contract="none", packet_text=req.message, effective_read_only=False
    )
    assert resolved.plan_signal_source == "packet_frontmatter"
    assert resolved.mode == "plan"


def test_resolve_reports_resume_parent_source() -> None:
    req = _req(message="---\nsdk_mode: plan\n---\nbody")
    resolved = resolve_sdk_mode(
        req,
        contract="none",
        packet_text=req.message,
        effective_read_only=False,
        resume_parent_mode="plan",
    )
    assert resolved.plan_signal_source == "resume_parent"


def test_resolve_wire_agent_with_frontmatter_plan_reports_packet_source() -> None:
    req = _req(sdk_mode="agent", message="---\nsdk_mode: plan\n---\nbody")
    resolved = resolve_sdk_mode(
        req, contract="none", packet_text=req.message, effective_read_only=False
    )
    assert resolved.plan_signal_source == "packet_frontmatter"
    assert resolved.mode == "agent"


def test_plan_admit_refusal_when_plan_signal() -> None:
    resolved = ResolvedSdkMode(mode="plan", plan_signal_source="wire")
    assert plan_admit_refusal(resolved) is not None
    assert plan_admit_refusal(
        ResolvedSdkMode(mode="agent", plan_signal_source=None)
    ) is None


def test_resolve_sdk_mode_recon_without_plan_defaults_agent() -> None:
    req = _req()
    resolved = resolve_sdk_mode(
        req, contract="recon", packet_text="", effective_read_only=False
    )
    assert resolved.mode == "agent"
    assert resolved.plan_signal_source is None


def test_resolve_sdk_mode_implement_class_defaults_agent() -> None:
    req = _req()
    resolved = resolve_sdk_mode(
        req, contract="implement", packet_text="", effective_read_only=False
    )
    assert resolved.mode == "agent"
    assert resolved.plan_signal_source is None


def test_apply_plan_mode_closeout_gate_plan_complete() -> None:
    status, work_outcome, landed, deviations, verdict = apply_plan_mode_closeout_gate(
        sdk_mode="plan",
        status=CloseoutStatus.COMPLETE,
        work_outcome=WorkOutcome.SHIPPED,
        landed=True,
        deviations=[],
        artifact_paths=["cortex://notes/spec.md"],
        offgit_deliverable_uris=None,
        open_forks=[],
        spec_sha256="deadbeef",
        dense_spec_valid=True,
        files_expected=["a.py"],
        acceptance_criteria=["AC1"],
    )
    assert status == CloseoutStatus.PARTIAL
    assert work_outcome == WorkOutcome.UNVERIFIED
    assert landed is None
    assert verdict == "PLAN_COMPLETE"
    assert "plan:land_claim_forbidden" in deviations