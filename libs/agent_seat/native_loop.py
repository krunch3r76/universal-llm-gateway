"""Provider-native tool-use loop — transport-agnostic.

Runs a bounded multi-turn conversation against a provider-native endpoint
(Anthropic messages, OpenAI/xAI responses, Google generateContent), where
the model can request tool calls that this loop executes locally (via
``libs/agent_seat/executor.execute_tool``) and appends to the conversation
via the adapter's ``append_tool_round``.

Key design: the HTTP transport is injected via ``send_native`` so the same
loop serves both in-process (Stargate pipeline handler) and HTTP-hop (MCP
team_dispatch relay, tests) callers. The provider-native path string is
resolved via ``NATIVE_PATHS`` and passed to ``send_native``; the caller
decides what URL that path maps to.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from llm_adapters import (
    FrontierRequest,
    effective_provider_for_model,
    resolve_llm_adapter,
)
from model_id import ModelId
from universal_logging import get_logger

from agent_seat.context import bind_active_role, reset_active_role
from agent_seat.tool_friction import ToolFrictionTracker

logger = get_logger(__name__)


NATIVE_PATHS: dict[str, str] = {
    "anthropic": "/api/v1/providers/anthropic/messages",
    "xai": "/api/v1/providers/xai/responses",
    "openai": "/api/v1/providers/openai/responses",
    "chatgpt": "/api/v1/providers/openai/responses",
    "google": "/api/v1/providers/google/generateContent",
}


# Advisory text shown to the model when the tool-loop budget exhausts and the
# synthesis round fires. Designed to be neutral about WHY exhaustion happened
# (could be max_turns OR friction-tracker stop) and to signal clearly that no
# further tool calls are available — the model should now summarize from
# already-loaded context.
_EXHAUSTION_ADVISORY_TEXT = (
    "[Tool budget exhausted] Your client-side tool-call budget for this "
    "dispatch has been reached, and tool access is now disabled — no further "
    "tool calls will be available on this turn. Synthesize the best possible "
    "final answer from the information you have already gathered above. If "
    "the work is incomplete, say so explicitly and state what the next step "
    "would have been; do not request additional tools."
)


SendNativeFn = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]
ToolEventFn = Callable[[str, dict[str, Any]], None]
CancelCheckFn = Callable[[], bool]


@dataclass(slots=True)
class NativeToolCall:
    """One tool call executed inside the native loop."""

    turn: int
    name: str
    arguments: dict[str, Any]
    result: str
    ok: bool
    elapsed_ms: float


@dataclass(frozen=True)
class NativeLoopError:
    """Typed terminal error attached to a :class:`NativeLoopResult`.

    A non-None ``error`` is not by itself a step failure: credit-cap codes
    (``code`` in ``anthropic_credit.policy.CREDIT_REFUSAL_429_CODES``) ride on
    a result that still completes with its partial content. Other codes
    (notably ``anthropic_refusal``) are refusals that callers typically raise
    on. ``retryable=True`` means the condition is transient
    (``anthropic_mcp_serialized`` clears when the open MCP reservation ends);
    ``retryable=False`` means it is not transient within a sensible retry
    horizon. Pipeline retry policy may still ignore this flag (see
    RetryPolicy.should_retry).
    """

    code: str
    retryable: bool
    provider: str
    message: str
    stop_details: dict | None = None


@dataclass(slots=True)
class NativeLoopResult:
    """Terminal state of a native tool loop.

    Anthropic ``stop_reason=refusal`` (HTTP 200) terminates as
    ``finish_reason=\"refusal\"`` with ``block_reason=\"anthropic_refusal\"``.
    ``content`` is the refusal notice only — provider partial text is not
    presented as an answer. Applies to both in-loop turns and the post-
    exhaustion synthesis round (synthesis refusals keep ``exhausted=True``).
    """

    content: str
    reasoning: Any = None
    tool_calls: list[NativeToolCall] = field(default_factory=list)
    turns_used: int = 0
    exhausted: bool = False
    cancelled: bool = False
    usage: dict[str, Any] = field(default_factory=dict)
    finish_reason: str | None = None
    block_reason: str | None = None
    provider: str = ""
    raw: dict[str, Any] | None = None
    exhaustion_summary: dict[str, Any] | None = None
    synthesized: bool = False
    """True iff a synthesis round fired after tool-loop exhaustion and
    produced non-empty content. Lets downstream callers/telemetry tell
    apart ``exhausted-with-content`` (synthesis succeeded) from
    ``exhausted-with-content`` (model produced final text on the last
    in-budget turn). When True, ``content`` came from the synthesis
    round; otherwise ``content`` came from the last in-loop turn.
    Refusal on the synthesis round does not set this True."""
    error: NativeLoopError | None = None
    """``error is None`` on a returned Anthropic result means no in-loop
    refusal and no in-loop credit cap from turn 2 onward. A credit cap on
    turn 1 raises instead of returning, and a credit cap on the synthesis
    round is swallowed into an exhausted result with ``error=None``. Empty
    or exhausted results also return ``error=None``."""

    @property
    def tool_calls_made(self) -> int:
        return len(self.tool_calls)


def _anthropic_refusal_loop_result(
    *,
    result: dict[str, Any],
    raw: dict[str, Any] | None,
    captured: list[NativeToolCall],
    turns_used: int,
    usage_acc: dict[str, Any],
    provider: str,
    exhausted: bool,
) -> NativeLoopResult:
    """Build the terminal NativeLoopResult for Anthropic stop_reason=refusal.

    Shared by the in-loop branch and the post-exhaustion synthesis branch so
    both paths return the notice + ``block_reason=\"anthropic_refusal\"`` and
    never surface provider partial text as the answer.
    """
    stop_details = None
    if "stop_details" in result:
        stop_details = result.get("stop_details")
    elif isinstance(raw, dict) and "stop_details" in raw:
        stop_details = raw.get("stop_details")
    notice = (
        "[Anthropic refusal] The model refused this request "
        "(block_reason=anthropic_refusal)."
    )
    if stop_details is not None:
        notice = f"{notice} stop_details={json.dumps(stop_details)}"
    return NativeLoopResult(
        content=notice,
        reasoning=result.get("reasoning") or result.get("thinking"),
        tool_calls=captured,
        turns_used=turns_used,
        exhausted=exhausted,
        cancelled=False,
        usage=usage_acc,
        finish_reason="refusal",
        block_reason="anthropic_refusal",
        provider=provider,
        raw=raw if isinstance(raw, dict) else None,
        error=NativeLoopError(
            code="anthropic_refusal",
            retryable=False,
            provider=provider,
            message=notice,
            stop_details=stop_details if isinstance(stop_details, dict) else None,
        ),
    )


def _mcp_result_text(block: dict[str, Any]) -> str:
    """Extract plain text from an Anthropic mcp_tool_result content block for traces."""
    content = block.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
        return "".join(parts)
    return json.dumps(block) if block else ""


def _capture_remote_mcp_tool_calls(
    raw: dict[str, Any], *, turn: int
) -> list[NativeToolCall]:
    """Record Anthropic server-executed MCP tool_use/result pairs for dispatch traces."""
    blocks = raw.get("content") or []
    if not isinstance(blocks, list):
        return []
    results: dict[str, tuple[str, bool]] = {}
    for block in blocks:
        if not isinstance(block, dict) or block.get("type") != "mcp_tool_result":
            continue
        tid = str(block.get("tool_use_id") or "")
        results[tid] = (_mcp_result_text(block), not bool(block.get("is_error")))
    captured: list[NativeToolCall] = []
    for block in blocks:
        if not isinstance(block, dict) or block.get("type") != "mcp_tool_use":
            continue
        tid = str(block.get("id") or "")
        inp = block.get("input")
        args = inp if isinstance(inp, dict) else {}
        result_text, ok = results.get(tid, ("", True))
        captured.append(
            NativeToolCall(
                turn=turn,
                name=str(block.get("name") or ""),
                arguments=args,
                result=result_text,
                ok=ok,
                elapsed_ms=0.0,
            )
        )
    return captured


async def run_native_tool_loop(
    *,
    model: str,
    req: FrontierRequest,
    send_native: SendNativeFn,
    agent: str | None = None,
    max_turns: int = 10,
    on_tool_event: ToolEventFn | None = None,
    cancel_check: CancelCheckFn | None = None,
) -> NativeLoopResult:
    """Run a bounded native-endpoint tool-use loop.

    Args:
        model: Full model id (e.g. ``openai/gpt-5.4``, ``anthropic/claude-opus-4-7``).
        req: ``FrontierRequest`` carrying messages, system, reasoning knobs, tools.
        send_native: Async ``(path, json_body) -> raw_response`` callable.
            Pipeline handler injects in-process ``CloudProxyClient``; MCP
            and tests inject httpx-based callables.
        agent: Dispatched role/seat slug (e.g. ``gatherer``). When set, nested
            ``agent_bus`` post/reply calls that omit ``from`` inherit this value.
        max_turns: Upper bound on model+tool rounds. ``exhausted=True`` in
            result if hit without terminal content.
        on_tool_event: Optional per-tool-call observability hook invoked as
            ``on_tool_event(signal, payload)``. Signals:
            ``pipeline.frontier.dispatch.tool.called`` (ok),
            ``pipeline.frontier.dispatch.tool.failed`` (error envelope).
        cancel_check: Optional ``() -> bool`` checked at each turn boundary.
            Returning True sets ``result.cancelled = True`` and terminates
            the loop gracefully.

    Returns:
        ``NativeLoopResult`` with terminal content, captured tool trace,
        usage, reasoning, raw response. Anthropic ``stop_reason=refusal``
        yields ``finish_reason=\"refusal\"``, ``block_reason=\"anthropic_refusal\"``,
        and a notice in ``content`` (in-loop or synthesis); other providers'
        ``finish_reason=\"refusal\"`` (if any) are not remapped.

    Raises:
        ValueError if provider has no native path or no API key configured.
        SubstrateCapabilityUnimplementedError for ``cursor/`` / ``cdp/`` models.
    """
    from model_id import (
        require_cloud_api_backend,
        resolve_wire_model_id,
    )

    resolution = require_cloud_api_backend(
        resolve_wire_model_id(model, require_cloud=True),
        capability="native_loop",
    )
    model = resolution.wire_id
    parsed = ModelId.parse(model)
    provider = effective_provider_for_model(parsed.provider, model=model)
    path = NATIVE_PATHS.get(provider)
    if not path:
        raise ValueError(
            f"No native path for provider {provider!r} (model={model!r}). "
            f"Known: {sorted(NATIVE_PATHS)}"
        )
    adapter = resolve_llm_adapter(parsed.provider)
    if adapter is None:
        raise ValueError(f"Provider {provider!r} not configured (missing API key).")
    if not hasattr(adapter, "build_frontier_request"):
        raise ValueError(
            f"Provider {provider!r} adapter does not support frontier requests."
        )

    _url, _headers, json_body = adapter.build_frontier_request(req)

    captured: list[NativeToolCall] = []
    result: dict[str, Any] = {}
    raw: dict[str, Any] | None = None
    exhausted = False
    cancelled = False
    turns_used = 0
    friction = ToolFrictionTracker()
    # When the loop terminates via friction.should_stop, the most recent
    # tool round (assistant tool_use + executed tool_results) was NOT yet
    # appended to ``json_body`` — append_tool_round only runs after the
    # should_stop check. We stash the (raw, tool_results) pair here so the
    # synthesis round (below) can finish appending the round before
    # stripping tools and asking the model for a final summary. When the
    # loop terminates via max_turns (the for-else branch), the last
    # iteration's append_tool_round already ran and this stays None.
    pending_round: tuple[dict[str, Any], list[dict[str, Any]]] | None = None

    role_token = bind_active_role(agent)
    try:
        return await _run_native_tool_loop_body(
            model=model,
            req=req,
            send_native=send_native,
            max_turns=max_turns,
            on_tool_event=on_tool_event,
            cancel_check=cancel_check,
            adapter=adapter,
            path=path,
            provider=provider,
            json_body=json_body,
            captured=captured,
            result=result,
            raw=raw,
            exhausted=exhausted,
            cancelled=cancelled,
            turns_used=turns_used,
            friction=friction,
            pending_round=pending_round,
        )
    finally:
        reset_active_role(role_token)


async def _run_native_tool_loop_body(
    *,
    model: str,
    req: FrontierRequest,
    send_native: SendNativeFn,
    max_turns: int,
    on_tool_event: ToolEventFn | None,
    cancel_check: CancelCheckFn | None,
    adapter: Any,
    path: str,
    provider: str,
    json_body: dict[str, Any],
    captured: list[NativeToolCall],
    result: dict[str, Any],
    raw: dict[str, Any] | None,
    exhausted: bool,
    cancelled: bool,
    turns_used: int,
    friction: ToolFrictionTracker,
    pending_round: tuple[dict[str, Any], list[dict[str, Any]]] | None,
) -> NativeLoopResult:
    from agent_seat.native_loop_tools import (
        accumulate_usage as _accumulate_usage,
    )
    from agent_seat.native_loop_tools import (
        execute_tool_calls as _execute_tool_calls,
    )

    google_malformed_retried = False
    usage_acc: dict[str, Any] = {}
    pause_turn_text_segments: list[str] = []
    for turn_idx in range(max_turns):
        turns_used = turn_idx + 1

        if cancel_check is not None and cancel_check():
            cancelled = True
            break

        try:
            raw = await send_native(path, json_body)
        except Exception as exc:
            if turn_idx == 0:
                raise
            from anthropic_credit.loop_refusal import (
                credit_cap_notice,
                emit_loop_refused,
                parse_credit_refusal_detail,
                parse_credit_refusal_type,
            )
            from anthropic_credit.policy import CREDIT_REFUSAL_429_CODES

            refusal_code = parse_credit_refusal_type(exc)
            if refusal_code not in CREDIT_REFUSAL_429_CODES:
                raise
            emit_loop_refused(turns_used)
            refusal_detail = parse_credit_refusal_detail(exc)
            notice = credit_cap_notice(code=refusal_code, detail=refusal_detail)
            prior_content = (
                result.get("content", "") if isinstance(result, dict) else ""
            )
            content = (
                f"{prior_content}\n\n{notice}".strip() if prior_content else notice
            )
            return NativeLoopResult(
                content=content,
                reasoning=(
                    result.get("reasoning") or result.get("thinking")
                    if isinstance(result, dict)
                    else None
                ),
                tool_calls=captured,
                turns_used=turns_used,
                exhausted=False,
                cancelled=False,
                usage=usage_acc,
                finish_reason="credit_cap",
                block_reason=refusal_code,
                provider=provider,
                raw=raw,
                error=NativeLoopError(
                    code=refusal_code,
                    retryable=(refusal_code == "anthropic_mcp_serialized"),
                    provider=provider,
                    message=notice,
                    stop_details=None,
                ),
            )
        if not isinstance(raw, dict):
            raise ValueError(
                f"send_native returned non-dict response: {type(raw).__name__}"
            )

        result = adapter.parse_frontier_response(raw)
        _accumulate_usage(
            usage_acc, result.get("usage") if isinstance(result, dict) else None
        )
        tool_calls = result.get("tool_calls")

        if req.remote_mcp and isinstance(raw, dict) and provider == "anthropic":
            remote_captured = _capture_remote_mcp_tool_calls(raw, turn=turns_used)
            captured.extend(remote_captured)
            if on_tool_event is not None:
                for tc in remote_captured:
                    try:
                        signal = (
                            "pipeline.frontier.dispatch.tool.called"
                            if tc.ok
                            else "pipeline.frontier.dispatch.tool.failed"
                        )
                        on_tool_event(
                            signal,
                            {
                                "tool_name": tc.name,
                                "turn": turns_used,
                                "ok": tc.ok,
                                "elapsed_ms": round(tc.elapsed_ms, 1),
                                "provider": provider,
                                "arguments": tc.arguments,
                                "full_error": (
                                    {"message": tc.result} if not tc.ok else None
                                ),
                                "retry_count": 0,
                            },
                        )
                    except Exception as cb_exc:
                        logger.warning("on_tool_event callback failed: %s", cb_exc)

        if (
            provider == "google"
            and result.get("finish_reason") == "MALFORMED_FUNCTION_CALL"
            and not tool_calls
            and not captured
            and not google_malformed_retried
        ):
            google_malformed_retried = True
            gen_cfg = dict(json_body.get("generationConfig") or {})
            # Gemini 3.x requires temperature at its 1.0 default — lowering it is
            # contra-indicated and can induce the looping the retry tries to fix.
            model_lower = str(json_body.get("model", "")).lower()
            if not model_lower.startswith("gemini-3"):
                temp = gen_cfg.get("temperature", 1.0)
                if isinstance(temp, (int, float)) and temp > 0.7:
                    gen_cfg["temperature"] = 0.7
            json_body["generationConfig"] = gen_cfg
            allowed: list[str] = []
            for group in json_body.get("tools") or []:
                if not isinstance(group, dict):
                    continue
                for decl in group.get("functionDeclarations") or []:
                    if isinstance(decl, dict) and decl.get("name"):
                        allowed.append(str(decl["name"]))
            fn_cfg: dict[str, Any] = {"mode": "ANY"}
            if allowed:
                fn_cfg["allowedFunctionNames"] = allowed[:20]
            json_body["toolConfig"] = {"functionCallingConfig": fn_cfg}
            raw = await send_native(path, json_body)
            if not isinstance(raw, dict):
                raise ValueError(
                    f"send_native returned non-dict response: {type(raw).__name__}"
                )
            result = adapter.parse_frontier_response(raw)
            _accumulate_usage(
                usage_acc, result.get("usage") if isinstance(result, dict) else None
            )
            tool_calls = result.get("tool_calls")

        if (
            provider == "anthropic"
            and isinstance(result, dict)
            and result.get("finish_reason") == "refusal"
        ):
            # Anthropic HTTP 200 + stop_reason=refusal is a terminal policy stop,
            # not a successful completion. Do not retry, do not fall through to
            # the empty-tool-calls break (callers would treat partial text as a
            # finished answer), and do not continue the tool loop.
            return _anthropic_refusal_loop_result(
                result=result,
                raw=raw if isinstance(raw, dict) else None,
                captured=captured,
                turns_used=turns_used,
                usage_acc=usage_acc,
                provider=provider,
                exhausted=False,
            )

        if (
            provider == "anthropic"
            and result.get("finish_reason") == "pause_turn"
            and isinstance(raw, dict)
            and hasattr(adapter, "append_pause_turn_continuation")
        ):
            adapter.append_pause_turn_continuation(json_body, raw)
            segment = str(result.get("content") or "").strip()
            if segment:
                pause_turn_text_segments.append(segment)
            continue

        if not tool_calls or not req.mcp_tool_loop:
            break

        tool_results, executed = await _execute_tool_calls(
            tool_calls,
            provider,
            turns_used,
            on_tool_event,
            friction=friction,
            max_turns=max_turns,
        )
        captured.extend(executed)
        if friction.should_stop:
            exhausted = True
            pending_round = (raw, tool_results)
            break

        if not hasattr(adapter, "append_tool_round"):
            logger.warning(
                "Adapter %s lacks append_tool_round; stopping tool loop",
                provider,
            )
            break

        adapter.append_tool_round(json_body, raw, tool_results)
    else:
        exhausted = True

    # ------------------------------------------------------------------
    # Synthesis round (provider-history-withholding recovery).
    #
    # When the loop exhausts WITHOUT terminal content, the caller-visible
    # NativeLoopResult.tool_calls still holds every executed round (captured
    # is extended before the break), but the JSON body the provider sees on
    # its NEXT turn is missing the most recent round (friction path) or has
    # no remaining tool turns (max_turns path). Either way, the model
    # never got to summarize.
    #
    # The synthesis round fixes this: append the last round if pending,
    # strip the tool inventory, append an exhaustion advisory, and send one
    # final no-tools request. This turn does NOT count against max_turns
    # (it's outside the for loop). If the adapter doesn't implement the
    # two synthesis hooks, or the synth request itself fails, we fall
    # back to the previous exhausted-with-empty-content behavior.
    # ------------------------------------------------------------------
    synthesized = False
    if (
        exhausted
        and not cancelled
        and hasattr(adapter, "strip_tools")
        and hasattr(adapter, "append_exhaustion_advisory")
    ):
        try:
            if pending_round is not None and hasattr(adapter, "append_tool_round"):
                last_raw, last_results = pending_round
                adapter.append_tool_round(json_body, last_raw, last_results)
            adapter.strip_tools(json_body)
            adapter.append_exhaustion_advisory(json_body, _EXHAUSTION_ADVISORY_TEXT)

            if cancel_check is not None and cancel_check():
                cancelled = True
            else:
                synth_raw = await send_native(path, json_body)
                if isinstance(synth_raw, dict):
                    synth_result = adapter.parse_frontier_response(synth_raw)
                    _accumulate_usage(
                        usage_acc,
                        synth_result.get("usage")
                        if isinstance(synth_result, dict)
                        else None,
                    )
                    if (
                        provider == "anthropic"
                        and isinstance(synth_result, dict)
                        and synth_result.get("finish_reason") == "refusal"
                    ):
                        # Same terminal as in-loop refusal: notice + block_reason,
                        # keep exhausted=True and usage that includes this synth call.
                        return _anthropic_refusal_loop_result(
                            result=synth_result,
                            raw=synth_raw,
                            captured=captured,
                            turns_used=turns_used,
                            usage_acc=usage_acc,
                            provider=provider,
                            exhausted=True,
                        )
                    synth_content = (
                        synth_result.get("content", "")
                        if isinstance(synth_result, dict)
                        else ""
                    )
                    if synth_content:
                        logger.info(
                            "native_loop synthesis round produced %d chars "
                            "after exhaustion (provider=%s, turns_used=%d)",
                            len(synth_content),
                            provider,
                            turns_used,
                        )
                        result = synth_result
                        raw = synth_raw
                        synthesized = True
                    else:
                        logger.info(
                            "native_loop synthesis round returned empty "
                            "content after exhaustion "
                            "(provider=%s, turns_used=%d)",
                            provider,
                            turns_used,
                        )
        except Exception as exc:  # noqa: BLE001 — fall back to prior behavior
            logger.warning(
                "native_loop synthesis round failed "
                "(provider=%s, turns_used=%d): %s. "
                "Falling back to exhausted-empty-content behavior.",
                provider,
                turns_used,
                exc,
            )

    final_content = result.get("content", "") if isinstance(result, dict) else ""
    if pause_turn_text_segments and isinstance(result, dict):
        trailing = str(final_content or "").strip()
        parts = [*pause_turn_text_segments]
        if trailing:
            parts.append(trailing)
        final_content = "\n\n".join(parts)
        result = {**result, "content": final_content}

    return NativeLoopResult(
        content=final_content,
        # Prefer "reasoning" (populated by ResponsesAPIAdapter for xAI grok-4
        # built-in reasoning) over "thinking". This ensures the field is populated
        # when the adapter fallback triggers.
        reasoning=(
            result.get("reasoning") or result.get("thinking")
            if isinstance(result, dict)
            else None
        ),
        tool_calls=captured,
        turns_used=turns_used,
        exhausted=exhausted,
        cancelled=cancelled,
        usage=usage_acc,
        finish_reason=(
            result.get("finish_reason") if isinstance(result, dict) else None
        ),
        block_reason=(result.get("block_reason") if isinstance(result, dict) else None),
        provider=provider,
        raw=raw,
        exhaustion_summary=(
            friction.build_summary(
                execution_id=None,
                turns_used=turns_used,
                tool_calls=captured,
            )
            if exhausted
            else None
        ),
        synthesized=synthesized,
    )
