"""Rollback dispatch links when GIW refuses after bus dispatch-admit."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest

from .cursor_sdk_generate import _finish_prepared_dispatch
from .cursor_sdk_prepared_handle import PreparedCursorSdkHandle


def _handle(**overrides: object) -> PreparedCursorSdkHandle:
    base = {
        "request_id": "req-1",
        "execution_id": "exec-1",
        "dispatch_id": "disp-1",
        "thread_id": "11794",
        "resolved_model": "composer-2.5",
        "role": "cursor-sdk",
        "family": "cursor",
        "platform": "cursor",
        "to_agent": "cursor-sdk",
        "handoff_contract": "conductor",
        "packet_path": "/tmp/packet.md",
        "message": None,
        "caller_agent": "conductor-hop",
        "read_only": True,
        "aligned_knobs": None,
        "prompt_preamble": None,
        "thread_subject": "nested",
        "pointer_body": "go",
        "effective_bus_lifecycle": "ephemeral",
        "parent_dispatch_thread_id": "11788",
        "dispatch_thread_id": "11788",
        "density_triage": None,
        "review_opt_out_reason_code": None,
        "auto_review_child": False,
        "auto_review_defaulted": False,
        "claimed_via_atomic": False,
        "admitted": True,
        "alignment_warnings": (),
        "knob_resolution": (),
        "lane": "B",
    }
    base.update(overrides)
    return PreparedCursorSdkHandle(**base)


@pytest.mark.asyncio
async def test_worker_refusal_rolls_back_worker_and_parent_links() -> None:
    handle = _handle()
    worker_detail = {
        "status_code": 422,
        "code": "CURSOR_LANE_B_READ_ONLY",
        "message": "read_only=true is incompatible with lane='B'",
    }
    from .admission import FrontierEndpointError

    with (
        patch(
            "systems.frontier_consult.cursor_sdk_generate.dispatch_cursor_sdk_worker",
            new=AsyncMock(return_value=(False, worker_detail)),
        ),
        patch(
            "systems.frontier_consult.cursor_sdk_generate.rollback_admitted_dispatch_links",
            new=AsyncMock(),
        ) as rollback,
        patch(
            "systems.frontier_consult.cursor_sdk_generate.emit_sdk_worker_outcome",
        ),
        pytest.raises(FrontierEndpointError),
    ):
        await _finish_prepared_dispatch(handle)

    rollback.assert_awaited_once_with(
        request_id="req-1",
        worker_thread_id="11794",
        execution_id="exec-1",
        parent_dispatch_thread_id="11788",
    )


_LANE_A_FIX_HINT = (
    'Pass lane="B". Lane A is refused at admit. '
    "In-repo work and empty files_expected use a lane-B worktree. "
    "cortex:// paths and paths outside the repo remain 422 "
    "CURSOR_LANE_B_SCOPE_REFUSED."
)


def test_generate_body_sdk_mode_extra_forbidden() -> None:
    from pydantic import ValidationError

    from .route import TeamDispatchGenerateBody

    with pytest.raises(ValidationError):
        TeamDispatchGenerateBody(
            op="generate",
            seat="cursor-sdk",
            dispatch_thread_id="1",
            job="freeform",
            sdk_mode="plan",  # type: ignore[call-arg]
        )


@pytest.mark.asyncio
async def test_giw_plan_disabled_propagates_without_residue() -> None:
    handle = _handle(read_only=False)
    worker_detail = {
        "status_code": 422,
        "code": "CURSOR_SDK_MODE_PLAN_DISABLED",
        "message": "sdk_mode=plan is disabled for new admits (a:46294)",
        "data": {
            "plan_signal_source": "packet_frontmatter",
            "validation_stage": "pre_admission",
        },
    }
    from .admission import FrontierEndpointError

    with (
        patch(
            "systems.frontier_consult.cursor_sdk_generate.dispatch_cursor_sdk_worker",
            new=AsyncMock(return_value=(False, worker_detail)),
        ),
        patch(
            "systems.frontier_consult.cursor_sdk_generate.rollback_admitted_dispatch_links",
            new=AsyncMock(),
        ) as rollback,
        patch(
            "systems.frontier_consult.cursor_sdk_generate.emit_sdk_worker_outcome",
        ),
        pytest.raises(FrontierEndpointError) as exc_info,
    ):
        await _finish_prepared_dispatch(handle)

    rollback.assert_awaited_once()
    assert exc_info.value.code == "CURSOR_SDK_MODE_PLAN_DISABLED"


def test_worker_dispatch_error_projects_drain_refusal_fields() -> None:
    """Worker refusal data keys land on FrontierEndpointError.details."""
    from .admission import FrontierEndpointError
    from .cursor_sdk_generate import _worker_dispatch_error

    with pytest.raises(FrontierEndpointError) as exc:
        _worker_dispatch_error(
            request_id="req-drain",
            detail={
                "status_code": 503,
                "code": "GIT_WORKER_DRAINING",
                "message": "draining",
                "queued": False,
                "reason_code": "giw_draining",
                "retry_after_s": 5,
                "resubmit": "safe",
                "dispatch_id": "disp-x",
            },
        )
    details = exc.value.details or {}
    assert details["queued"] is False
    assert details["reason_code"] == "giw_draining"
    assert details["retry_after_s"] == 5
    assert details["resubmit"] == "safe"
    assert details["dispatch_id"] == "disp-x"


def test_worker_dispatch_error_projects_fix_hint() -> None:
    """Worker data.fix_hint is copied onto FrontierEndpointError.details."""
    from .admission import FrontierEndpointError
    from .cursor_sdk_generate import _worker_dispatch_error

    with pytest.raises(FrontierEndpointError) as exc:
        _worker_dispatch_error(
            request_id="req-fix-hint",
            detail={
                "status_code": 422,
                "code": "CURSOR_LANE_A_REFUSED",
                "message": "lane='A' is refused at admit",
                "data": {"fix_hint": _LANE_A_FIX_HINT},
            },
        )
    err = exc.value
    assert err.details is not None
    assert err.details["fix_hint"] == _LANE_A_FIX_HINT
    assert err.to_dict()["details"]["fix_hint"] == _LANE_A_FIX_HINT
    print(
        "AC2 stargate details.fix_hint="
        + json.dumps(err.to_dict()["details"]["fix_hint"])
    )
