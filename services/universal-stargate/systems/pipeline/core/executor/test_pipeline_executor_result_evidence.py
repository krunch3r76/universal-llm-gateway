"""Result-evidence check in ``execute_async`` (verb-layer I4)."""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from admission_common.result_evidence import ResultEvidenceResult

from systems.pipeline.core.execution.async_tracker import PipelineExecutionTracker
from systems.pipeline.core.execution.outcome import PipelineExecutionOutcome
from systems.pipeline.core.executor.pipeline_executor import (
    PipelineExecutor,
    _check_result_evidence,
)
from systems.pipeline.core.executor.prepared import PreparedPipelineExecution
from systems.pipeline.core.handlers.registry import HandlerRegistry
from systems.pipeline.core.schemas import PipelineSpec, StepConfig

pytestmark = pytest.mark.offline

_PROJECT_ROOT = Path(__file__).resolve().parents[6]
_SYSTEMS_ROOT = _PROJECT_ROOT / "services" / "universal-stargate" / "systems"
_FIXTURE_STEP = "result_evidence_i4_fixture_v1"
_CONFORMING_STEP = "result_evidence_i4_conforming_fixture_v1"


class _BareOkResult(ResultEvidenceResult):
    """Accepts only structured evidence; raw ``ok`` drives schema_violation tests."""


class _BareOkHandler:
    step_type = _FIXTURE_STEP
    mutates = "read"
    result_model = _BareOkResult


class _ConformingMemberResult(ResultEvidenceResult):
    pass


class _ConformingHandler:
    step_type = _CONFORMING_STEP
    mutates = "read"
    result_model = _ConformingMemberResult


def _unregister_fixture_handler(step_type: str) -> None:
    from systems.pipeline.core.domain_router import get_domain_router

    HandlerRegistry._generic_handler_classes.pop(step_type, None)
    get_domain_router()._generic_handler_classes.pop(step_type, None)


@pytest.fixture
def _registered_handlers() -> Generator[None, None, None]:
    HandlerRegistry.register_class(_BareOkHandler)
    HandlerRegistry.register_class(_ConformingHandler)
    yield
    _unregister_fixture_handler(_FIXTURE_STEP)
    _unregister_fixture_handler(_CONFORMING_STEP)


def _valid_evidence_payload() -> dict[str, object]:
    return {
        "evidence": {
            "requested": {"member": "probe"},
            "observed": {
                "registered": {
                    "state": "observed",
                    "value": True,
                    "source": "test:surface",
                    "as_of": "2026-12-09T00:00:00Z",
                }
            },
        }
    }


def _prepared_for(
    *,
    step_type: str,
    pipeline_id: str = "member-fixture",
    terminal_json: dict | None,
) -> tuple[PreparedPipelineExecution, PipelineExecutionOutcome]:
    pipeline = PipelineSpec(
        id=pipeline_id,
        version="1",
        type="test",
        category="test",
        steps=[StepConfig(id="only", type=step_type)],
        output="only",
    )
    context = MagicMock()
    context.execution_id = "exec-re"
    prepared = PreparedPipelineExecution(
        pipeline=pipeline,
        pipeline_context=context,
        nodes={},
        steps=pipeline.steps,
        output_aliases={},
        text="",
        execution_id="exec-re",
        dag_executor=MagicMock(),
        recorder=MagicMock(),
    )
    outcome = PipelineExecutionOutcome(
        execution_id="exec-re",
        content="answer",
        model="test",
        usage=None,
        duration_s=0.1,
        step_outputs={},
        backtranslation=None,
        execution_order=["only"],
        terminal_json=terminal_json,
    )
    return prepared, outcome


def test_check_undeclared_member_returns_none_pair(
    _registered_handlers: None,
) -> None:
    pipeline = PipelineSpec(
        id="undeclared",
        version="1",
        type="test",
        category="test",
        steps=[StepConfig(id="only", type="select_winner")],
        output="only",
    )
    prepared = PreparedPipelineExecution(
        pipeline=pipeline,
        pipeline_context=MagicMock(),
        nodes={},
        steps=pipeline.steps,
        output_aliases={},
        text="",
        execution_id="exec-u",
        dag_executor=MagicMock(),
        recorder=MagicMock(),
    )
    outcome = PipelineExecutionOutcome(
        execution_id="exec-u",
        content="x",
        model="m",
        usage=None,
        duration_s=0.0,
        step_outputs={},
        backtranslation=None,
        execution_order=["only"],
        terminal_json={"ok": True},
    )
    assert _check_result_evidence(prepared, outcome) == (None, None)


def test_check_no_structured_result(
    _registered_handlers: None,
) -> None:
    prepared, outcome = _prepared_for(step_type=_FIXTURE_STEP, terminal_json=None)
    data, failure = _check_result_evidence(prepared, outcome)
    assert data is None
    assert failure is not None
    assert failure["reason"] == "no_structured_result"
    assert failure["errors"] == []
    assert failure["member"] == "member-fixture"
    assert len(failure["declaration_sha256"]) == 64


def test_check_schema_violation_ok_true(
    _registered_handlers: None,
) -> None:
    prepared, outcome = _prepared_for(
        step_type=_FIXTURE_STEP, terminal_json={"ok": True}
    )
    data, failure = _check_result_evidence(prepared, outcome)
    assert data is None
    assert failure is not None
    assert failure["reason"] == "schema_violation"
    assert failure["errors"]


def test_check_success_returns_validated_dump(
    _registered_handlers: None,
) -> None:
    payload = _valid_evidence_payload()
    prepared, outcome = _prepared_for(step_type=_CONFORMING_STEP, terminal_json=payload)
    data, failure = _check_result_evidence(prepared, outcome)
    assert failure is None
    expected = _ConformingMemberResult.model_validate(payload).model_dump(mode="json")
    assert data == expected


def _capture_publish(executor: PipelineExecutor) -> list[object]:
    published: list[object] = []

    def _publish(context: object, event: object) -> None:
        published.append(event)

    executor._publish_event = _publish  # type: ignore[method-assign]
    return published


@pytest.mark.asyncio
async def test_execute_async_nonconforming_emits_event_once_and_fails(
    _registered_handlers: None,
) -> None:
    prepared, outcome = _prepared_for(step_type=_FIXTURE_STEP, terminal_json=None)
    executor = PipelineExecutor(
        registry=MagicMock(),
        request_executor=MagicMock(),
        proxy=MagicMock(),
    )
    published = _capture_publish(executor)
    executor.prepare_execution = MagicMock(return_value=prepared)  # type: ignore[method-assign]
    executor._run_prepared_execution = AsyncMock(return_value=outcome)  # type: ignore[method-assign]

    tracker = PipelineExecutionTracker()
    tracker.register_execution(
        execution_id="exec-re",
        pipeline="member-fixture",
        started_at="2026-12-09T00:00:00Z",
    )
    await executor.execute_async(
        MagicMock(),
        execution_id="exec-re",
        started_at="2026-12-09T00:00:00Z",
        tracker=tracker,
    )
    body = tracker.get("exec-re").to_dict()  # type: ignore[union-attr]
    assert body["status"] == "failed"
    assert body["error"]["code"] == "result_evidence_nonconforming"
    assert body["error"]["data"]["reason"] == "no_structured_result"
    assert body["error"]["data"]["member_completed"] is True
    assert body["result"] is None
    assert len(published) == 1
    assert published[0].signal == "pipeline.result_evidence.nonconforming"  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_execute_async_conforming_passes_data_to_complete(
    _registered_handlers: None,
) -> None:
    payload = _valid_evidence_payload()
    prepared, outcome = _prepared_for(step_type=_CONFORMING_STEP, terminal_json=payload)
    executor = PipelineExecutor(
        registry=MagicMock(),
        request_executor=MagicMock(),
        proxy=MagicMock(),
    )
    _capture_publish(executor)
    executor.prepare_execution = MagicMock(return_value=prepared)  # type: ignore[method-assign]
    executor._run_prepared_execution = AsyncMock(return_value=outcome)  # type: ignore[method-assign]

    tracker = PipelineExecutionTracker()
    tracker.register_execution(
        execution_id="exec-re",
        pipeline="member-fixture",
        started_at="2026-12-09T00:00:00Z",
    )
    await executor.execute_async(
        MagicMock(),
        execution_id="exec-re",
        started_at="2026-12-09T00:00:00Z",
        tracker=tracker,
    )
    body = tracker.get("exec-re").to_dict()  # type: ignore[union-attr]
    assert body["status"] == "completed"
    expected = _ConformingMemberResult.model_validate(payload).model_dump(mode="json")
    assert body["result"]["data"] == expected


def test_exactly_one_tracker_complete_execution_call_outside_async_tracker() -> None:
    """AC9: single production ``tracker.complete_execution(`` site in systems/."""
    count = 0
    for path in _SYSTEMS_ROOT.rglob("*.py"):
        if "async_tracker" in path.parts or path.name.startswith("test_"):
            continue
        text = path.read_text(encoding="utf-8")
        count += text.count("tracker.complete_execution(")
    assert count == 1
