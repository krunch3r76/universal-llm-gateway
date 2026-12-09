"""Resolve cursor-sdk ``AgentOptions.mode`` (agent vs plan) at admit and closeout."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Literal

from implement_admission.spec import CloseoutStatus, WorkOutcome

from services.git_integration_worker.cursor_sdk_packet import (
    extract_sdk_mode_from_packet,
)
from services.git_integration_worker.models.cursor_api import CursorDispatchRequest

SdkMode = Literal["agent", "plan"]
PlanSignalSource = Literal["wire", "packet_frontmatter", "resume_parent"]

# ``mechanical`` is the admitted rename of ``pure-mechanical``. The retired
# token stays in the set so a stray pre-rename body still refuses plan mode.
_IMPLEMENT_CLASS_JOBS = frozenset(
    {"implement", "mechanical", "pure-mechanical", "conductor"}
)
_PLAN_CLOSEOUT_VERDICT = "plan:closeout_verdict"
_PLAN_DISABLED_DETAIL = "sdk_mode=plan is disabled for new admits (a:46294)"
PLAN_DISABLED_FIX_HINT = (
    "Omit sdk_mode; agent is the default. "
    "sdk_mode=plan is disabled for new admits (a:46294)."
)


@dataclass(frozen=True, slots=True)
class ResolvedSdkMode:
    """Admission-time mode resolution with plan-signal provenance."""

    mode: SdkMode
    plan_signal_source: PlanSignalSource | None


def explicit_sdk_mode(req: CursorDispatchRequest) -> SdkMode | None:
    """Return caller-supplied mode when ``sdk_mode`` was set on the wire body."""
    if "sdk_mode" in req.model_fields_set and req.sdk_mode is not None:
        return req.sdk_mode
    return None


def resolve_sdk_mode(
    req: CursorDispatchRequest,
    *,
    contract: str,
    packet_text: str,
    effective_read_only: bool,
    resume_parent_mode: SdkMode | None = None,
) -> ResolvedSdkMode:
    """Admission-time mode resolution (v1 rules)."""
    del effective_read_only  # retained for call-site stability; plan no longer forces RO
    plan_signal_source: PlanSignalSource | None = None
    if resume_parent_mode == "plan":
        plan_signal_source = "resume_parent"

    explicit = explicit_sdk_mode(req)
    packet_mode = extract_sdk_mode_from_packet(packet_text)

    if explicit == "plan" and plan_signal_source is None:
        plan_signal_source = "wire"
    if packet_mode == "plan" and plan_signal_source is None:
        plan_signal_source = "packet_frontmatter"

    if explicit is not None:
        mode: SdkMode = explicit
    elif packet_mode is not None:
        mode = packet_mode
    else:
        del contract
        mode = "agent"
    return ResolvedSdkMode(mode=mode, plan_signal_source=plan_signal_source)


def plan_admit_refusal(resolved: ResolvedSdkMode) -> str | None:
    """Return a pre-admission detail when any plan signal is present."""
    if resolved.plan_signal_source is not None:
        return _PLAN_DISABLED_DETAIL
    return None


def sdk_mode_from_record_json(record_json: str | None) -> SdkMode | None:
    """Read resolved ``sdk_mode`` stamped at admit."""
    if not record_json:
        return None
    try:
        data = json.loads(record_json)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    raw = data.get("sdk_mode")
    if raw in ("agent", "plan"):
        return raw
    return None


def sdk_mode_for_dispatch(dispatch_id: str) -> SdkMode | None:
    from services.git_integration_worker.cursor_dispatch_ledger import (
        CursorDispatchLedger,
    )

    with CursorDispatchLedger.instance()._connect() as conn:
        row = conn.execute(
            "SELECT record_json FROM cursor_sdk_dispatches WHERE dispatch_id=?",
            (dispatch_id,),
        ).fetchone()
    if row is None:
        return None
    return sdk_mode_from_record_json(str(row["record_json"] or ""))


@dataclass(frozen=True, slots=True)
class PlanCloseoutPredicate:
    """Inputs for R1 §5 PLAN_COMPLETE conjuncts."""

    has_artifacts: bool
    open_forks_key_present: bool
    open_forks: list[Any]
    spec_sha256: str | None
    dense_spec_valid: bool | None
    files_expected: list[str] | None
    acceptance_criteria: list[str] | None


def plan_closeout_verdict(inputs: PlanCloseoutPredicate) -> str:
    """Return PLAN_COMPLETE or PARTIAL per six §5 conjuncts."""
    if not inputs.open_forks_key_present:
        return "PARTIAL"
    complete = (
        inputs.has_artifacts
        and inputs.open_forks == []
        and bool(inputs.spec_sha256)
        and inputs.dense_spec_valid is True
        and bool(inputs.files_expected)
        and bool(inputs.acceptance_criteria)
    )
    return "PLAN_COMPLETE" if complete else "PARTIAL"


def apply_plan_mode_closeout_gate(
    *,
    sdk_mode: SdkMode | None,
    status: CloseoutStatus,
    work_outcome: WorkOutcome | None,
    landed: bool | None,
    deviations: list[str] | None,
    artifact_paths: list[str],
    offgit_deliverable_uris: list[str] | None,
    open_forks: list[dict[str, Any]] | None = ...,
    spec_sha256: str | None = None,
    dense_spec_valid: bool | None = None,
    files_expected: list[str] | None = None,
    acceptance_criteria: list[str] | None = None,
) -> tuple[CloseoutStatus, WorkOutcome | None, bool | None, list[str], str | None]:
    """Plan dispatches never land; verdict is PLAN_COMPLETE or PARTIAL only."""
    if sdk_mode != "plan":
        return status, work_outcome, landed, list(deviations or []), None

    out_devs = list(deviations or [])
    if landed:
        if "plan:land_claim_forbidden" not in out_devs:
            out_devs.append("plan:land_claim_forbidden")

    if status == CloseoutStatus.COMPLETE:
        status = CloseoutStatus.PARTIAL
    if work_outcome == WorkOutcome.SHIPPED:
        work_outcome = WorkOutcome.UNVERIFIED

    open_forks_key_present = open_forks is not ...
    forks_list = [] if open_forks is ... else list(open_forks or [])
    has_artifacts = bool(artifact_paths or offgit_deliverable_uris)
    verdict = plan_closeout_verdict(
        PlanCloseoutPredicate(
            has_artifacts=has_artifacts,
            open_forks_key_present=open_forks_key_present,
            open_forks=forks_list,
            spec_sha256=spec_sha256,
            dense_spec_valid=dense_spec_valid,
            files_expected=files_expected,
            acceptance_criteria=acceptance_criteria,
        )
    )
    if f"{_PLAN_CLOSEOUT_VERDICT}={verdict}" not in out_devs:
        out_devs.append(f"{_PLAN_CLOSEOUT_VERDICT}={verdict}")

    return status, work_outcome, None, out_devs, verdict


__all__ = [
    "PLAN_DISABLED_FIX_HINT",
    "PlanCloseoutPredicate",
    "PlanSignalSource",
    "ResolvedSdkMode",
    "SdkMode",
    "apply_plan_mode_closeout_gate",
    "explicit_sdk_mode",
    "plan_admit_refusal",
    "plan_closeout_verdict",
    "resolve_sdk_mode",
    "sdk_mode_for_dispatch",
    "sdk_mode_from_record_json",
]