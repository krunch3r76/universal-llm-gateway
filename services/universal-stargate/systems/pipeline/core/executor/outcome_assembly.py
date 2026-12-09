"""Assemble a ``PipelineExecutionOutcome`` from a completed DAG run.

Extracted from ``execution_loop.run_prepared_execution_inner`` so the
lifecycle-event try/except surface and the post-success aggregation
(token totals, reasoning walk, hints, model_entity_id, final text) live
in separate modules under the 300-SLOC ceiling.

Pure post-DAG read of ``pipeline_context.outputs`` and
``dag_executor.execution_order``; no events, no side effects beyond a
single completion log emission on the shared ``execution_logger``.
"""

from __future__ import annotations

from typing import Any

from ..execution.outcome import PipelineExecutionOutcome, extract_model_entity_id
from ..handlers import StepOutput
from ..schemas import StepConfig
from .output_resolution import (
    content_when_output_skipped,
    extract_backtranslation_data,
    extract_output_hints,
    get_final_result,
)
from .prepared import PreparedPipelineExecution, execution_logger


def _extract_archive_uri_and_tool_errors(
    pipeline_context: Any,
    steps: list[StepConfig],
    execution_order: list[str],
) -> tuple[str | None, list[dict[str, Any]]]:
    """Read ``artifact_uri`` and failed dispatch tool calls from DAG step outputs."""
    step_type_by_id = {step.name: step.type for step in steps}
    archive_uri: str | None = None
    tool_errors: list[dict[str, Any]] = []

    for step_id in execution_order:
        out = pipeline_context.outputs.get(step_id)
        if not isinstance(out, StepOutput) or not isinstance(out.json, dict):
            continue
        step_type = step_type_by_id.get(step_id, "")
        if step_type == "archive_assistant_turn_v1" or step_id == "archive_assistant":
            uri = out.json.get("artifact_uri")
            if isinstance(uri, str) and uri.strip():
                archive_uri = uri.strip()
        if step_type == "frontier_dispatch_v1" or step_id == "respond":
            for tc in out.json.get("tool_calls") or []:
                if isinstance(tc, dict) and not tc.get("ok", True):
                    tool_errors.append(tc)
    return archive_uri, tool_errors


def _aggregate_optional_step_int(
    pipeline_context: Any,
    field: str,
) -> int | None:
    """Sum ``field`` across StepOutputs; None when every step omitted the field."""
    from ..execution.map_reduce.collection import MapOutputCollection

    values: list[int | None] = []
    for out in pipeline_context.outputs.values():
        if isinstance(out, MapOutputCollection):
            for inner in out.all_outputs():
                values.append(getattr(inner, field, None))
        elif isinstance(out, StepOutput):
            values.append(getattr(out, field, None))
    if not values or all(v is None for v in values):
        return None
    return sum(v or 0 for v in values)


def assemble_outcome(
    prepared: PreparedPipelineExecution,
    duration: float,
) -> PipelineExecutionOutcome:
    """Build the outcome carrier from the just-finished DAG.

    Walks ``pipeline_context.outputs`` for token totals (including
    ``MapOutputCollection`` aggregation), reverse-walks ``execution_order``
    for the terminal reasoning trace, resolves the final text via
    ``get_final_result``, and packages everything plus structured hints
    and the canonical Cortex model entity id.
    """
    pipeline = prepared.pipeline
    pipeline_context = prepared.pipeline_context
    dag_executor = prepared.dag_executor

    skipped_content = content_when_output_skipped(
        pipeline,
        pipeline_context,
        dag_executor.nodes,
        stop_step_id=dag_executor.stop_step_id,
        output_aliases=prepared.output_aliases,
    )
    final_result = (
        skipped_content
        if skipped_content is not None
        else get_final_result(pipeline, pipeline_context, prepared.output_aliases)
    )

    step_outputs = {
        step_id: output.text
        for step_id, output in pipeline_context.outputs.items()
        if isinstance(output, StepOutput)
    }

    backtranslation_data = extract_backtranslation_data(
        prepared.steps, pipeline_context
    )

    prompt_tokens = 0
    completion_tokens = 0
    reasoning_tokens = 0
    for out in pipeline_context.outputs.values():
        from ..execution.map_reduce.collection import MapOutputCollection

        if isinstance(out, MapOutputCollection):
            prompt_tokens += sum(inner.prompt_tokens for inner in out.all_outputs())
            completion_tokens += sum(
                inner.completion_tokens for inner in out.all_outputs()
            )
            reasoning_tokens += sum(
                getattr(inner, "reasoning_tokens", 0) for inner in out.all_outputs()
            )
        elif isinstance(out, StepOutput):
            prompt_tokens += out.prompt_tokens
            completion_tokens += out.completion_tokens
            reasoning_tokens += getattr(out, "reasoning_tokens", 0)

    cached_tokens = _aggregate_optional_step_int(pipeline_context, "cached_tokens")
    cache_write_tokens = _aggregate_optional_step_int(
        pipeline_context, "cache_write_tokens"
    )

    # Reasoning is a final-step concern, not aggregatable. Walk execution
    # order in reverse and take the first StepOutput with a non-None
    # reasoning value — mirrors how ``final_result`` selects terminal text.
    reasoning: Any = None
    for step_id in reversed(dag_executor.execution_order):
        out = pipeline_context.outputs.get(step_id)
        if isinstance(out, StepOutput) and out.reasoning is not None:
            reasoning = out.reasoning
            break

    execution_logger.info(
        f"Pipeline execution completed: pipeline={pipeline.id}, "
        f"execution_id={pipeline_context.execution_id}, "
        f"duration={duration:.2f}s, steps={len(pipeline_context.outputs)}"
    )

    hints = extract_output_hints(pipeline, pipeline_context, prepared.output_aliases)
    model_entity_id = extract_model_entity_id(
        pipeline_context,
        list(dag_executor.execution_order),
    )

    archive_uri, tool_errors = _extract_archive_uri_and_tool_errors(
        pipeline_context,
        prepared.steps,
        list(dag_executor.execution_order),
    )

    terminal_out = pipeline_context.outputs.get(pipeline.output)
    terminal_json: dict[str, Any] | None = None
    if isinstance(terminal_out, StepOutput) and isinstance(terminal_out.json, dict):
        terminal_json = terminal_out.json

    return PipelineExecutionOutcome(
        execution_id=pipeline_context.execution_id,
        content=final_result,
        model=pipeline.id,
        usage={
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
            # Subset of completion_tokens; surfaced separately so consumers
            # can distinguish reasoning spend from visible output.
            "reasoning_tokens": reasoning_tokens,
            "cached_tokens": cached_tokens,
            "cache_write_tokens": cache_write_tokens,
        },
        duration_s=duration,
        step_outputs=step_outputs,
        backtranslation=backtranslation_data,
        execution_order=list(dag_executor.execution_order),
        reasoning=reasoning,
        model_entity_id=model_entity_id,
        hints=hints,
        stop=dag_executor.stop,
        archive_uri=archive_uri,
        tool_errors=tool_errors or None,
        terminal_json=terminal_json,
    )
