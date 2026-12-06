"""Background worker + on-behalf delivery for CDP generate."""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from cdp_ask.unverifiable import is_unverifiable_stall, model_select_status_lines
from claude_bundles.cdp_model_endpoint import (
    CDP_REPLY_FROM,
    DEFAULT_MAX_WALL_S,
    UPSTREAM_OVERLOADED,
    CdpGenerateResult,
    run_cdp_generate,
)
from g6_review_class import (
    adopt_review_fallback,
    fallback_wall_s,
    review_fallback_model,
)
from transport_utils import DEFAULT_AGENT_BUS_URL, DEFAULT_CORTEX_URL, make_async_client
from ulg_routing_headers.client import internal_dispatch_headers
from universal_logging import get_logger

from .cdp_events import (
    CdpGenerateAdmitted,
    CdpGenerateSeated,
    CdpGenerateSubmitted,
    publish_cdp_kwargs,
)

logger = get_logger(__name__)


def rebase_review_fallback(
    fallback: CdpGenerateResult,
    *,
    original_execution_id: str,
    original_model_id: str,
    fallback_model: str,
    primary_satellite_execution_id: str | None,
) -> CdpGenerateResult:
    """Return *fallback* addressed to the Opus execution the conductor is polling.

    The harvest wait is bound to the original ``execution_id``. The fable leg
    runs under a distinct staging id; the terminal turn uses the original.
    """
    extras = dict(fallback.extras)
    extras["review_fallback_from"] = original_model_id
    extras["review_fallback_model"] = fallback_model
    extras["review_fallback_execution_id"] = fallback.execution_id
    if primary_satellite_execution_id:
        extras["review_primary_satellite_execution_id"] = primary_satellite_execution_id
    return replace(
        fallback,
        execution_id=original_execution_id,
        extras=extras,
    )


def note_unadopted_review_fallback(
    primary: CdpGenerateResult,
    *,
    fallback_model: str,
    fallback_execution_id: str,
    stall_stage: str | None,
) -> CdpGenerateResult:
    """Keep the Opus diagnostic and record that fable did not supply a body."""
    extras = dict(primary.extras)
    extras["review_fallback_attempted"] = True
    extras["review_fallback_model"] = fallback_model
    extras["review_fallback_execution_id"] = fallback_execution_id
    extras["review_fallback_stall_stage"] = stall_stage
    return replace(primary, extras=extras)


_UPSTREAM_OVERLOAD_FRICTION_EMITTED: set[str] = set()
_CORTEX_FRICTION_TIMEOUT_S = 10.0


def _upstream_overloaded(result: CdpGenerateResult) -> bool:
    """True when adapter stamped upstream overload on the result carrier."""
    if result.stall_stage == UPSTREAM_OVERLOADED:
        return True
    return (result.extras or {}).get("reason") == UPSTREAM_OVERLOADED


def cdp_result_unverified(result: CdpGenerateResult) -> bool:
    """True when the envelope is observer-unverifiable, not CSE death."""
    return (not result.ok) and is_unverifiable_stall(
        result.stall_stage,
        result.error,
        url=(result.extras or {}).get("chat_url"),
        satellite_execution_id=result.satellite_execution_id,
    )


def cdp_result_subject(result: CdpGenerateResult) -> str:
    """On-behalf bus subject for a generate result."""
    short = result.execution_id[:8]
    if result.ok:
        return f"cdp reply — {short}"
    if cdp_result_unverified(result):
        return f"cdp UNVERIFIED — {short}"
    return f"cdp FAILED — {short}"


def _agent_bus_token() -> str:
    return os.getenv("AGENT_BUS_TOKEN", "").strip()


def format_cdp_result_body(
    result: CdpGenerateResult,
    *,
    thread_id: str | None = None,
    pointer_turn: int | None = None,
    dispatch_link: str | None = None,
) -> str:
    """Render on-behalf turn body from adapter result."""
    extras = result.extras or {}
    thread_id = thread_id or extras.get("thread_id")
    if pointer_turn is None:
        pointer_turn = extras.get("pointer_turn")
    dispatch_link = dispatch_link or extras.get("dispatch_link")
    if result.ok:
        lines = [
            f"# CDP generate result ({result.picker_model})",
            "",
            f"- execution_id: `{result.execution_id}`",
            f"- satellite_execution_id: `{result.satellite_execution_id}`",
            f"- substrate: `{result.substrate}`",
            f"- cost_source: `{result.cost_source}`",
        ]
        if result.archive_uri:
            lines.append(f"- archive_uri: `{result.archive_uri}`")
        if result.content_proof_uri:
            lines.append(f"- content_proof_uri: `{result.content_proof_uri}`")
        return "\n".join(lines)
    heading = "UNVERIFIED" if cdp_result_unverified(result) else "FAILED"
    lines = [
        f"# CDP generate {heading} ({result.picker_model})",
        "",
        f"- execution_id: `{result.execution_id}`",
        f"- satellite_execution_id: `{result.satellite_execution_id}`",
        f"- stall_stage: `{result.stall_stage}`",
        f"- error: {result.error}",
        f"- body_len: {len(result.body or '')}",
        f"- substrate: `{result.substrate}`",
        f"- cost_source: `{result.cost_source}`",
    ]
    if thread_id is not None:
        lines.append(f"- thread_id: `{thread_id}`")
    if pointer_turn is not None:
        lines.append(f"- pointer_turn: `{pointer_turn}`")
    if dispatch_link:
        lines.append(f"- dispatch_link: {dispatch_link}")
    registration_id = extras.get("registration_id")
    chat_url = extras.get("chat_url")
    registry_status = extras.get("registry_status")
    if registration_id or chat_url:
        parts = []
        if registration_id:
            parts.append(str(registration_id))
        if chat_url:
            parts.append(str(chat_url))
        if registry_status:
            parts.append(str(registry_status))
        lines.append(f"- cse: {' · '.join(parts)} (seat fact)")
    else:
        lines.append("- cse: none for this execution")
    if result.archive_uri:
        lines.append(f"- archive_uri: `{result.archive_uri}`")
    if result.content_proof_uri:
        lines.append(f"- content_proof_uri: `{result.content_proof_uri}`")
    if extras.get("deliverable_present_unproven"):
        lines.append("- deliverable_present_unproven: true")
        recovery = extras.get("recovery")
        if recovery:
            lines.append(f"- recovery: {recovery}")
    lines.extend(model_select_status_lines(result.error))
    if _upstream_overloaded(result):
        lines.extend(
            [
                "",
                "status:failed reason=upstream_overloaded",
                f"- reason: `{UPSTREAM_OVERLOADED}`",
            ]
        )
    return "\n".join(lines)


@dataclass(frozen=True)
class PostOutcome:
    """Result of one on-behalf POST /turns attempt."""

    ok: bool
    http_status: int | None = None
    detail_preview: str | None = None
    paste_lane_refusal: bool = False
    paste_lane_retry_thread_id: str | None = None
    paste_lane_redirect_attempted: bool = False
    house_paste_lane_retry_thread_id: str | None = None
    refusal_code: str | None = None
    refusal_message: str | None = None


def paste_lane_422_fields_from_response_text(
    text: str,
) -> tuple[bool, str | None, str | None, str | None]:
    """Parse full HTTP body for K115 paste-lane refusal (before log truncation).

    Returns ``(is_paste_refusal, paste_lane_thread_id, code, message)``.
    """
    if not text:
        return False, None, None, None
    try:
        envelope = json.loads(text)
    except json.JSONDecodeError:
        return False, None, None, None
    if not isinstance(envelope, dict):
        return False, None, None, None
    detail = envelope.get("detail")
    if not isinstance(detail, dict):
        return False, None, None, None
    from agent_bus_store.house_paste_lane_gate import PASTE_LANE_REFUSED_CODE

    if detail.get("code") != PASTE_LANE_REFUSED_CODE:
        return False, None, None, None
    paste_id = detail.get("paste_lane_thread_id")
    paste_s: str | None = None
    if paste_id is not None:
        paste_s = str(paste_id).strip() or None
    code = str(detail.get("code") or PASTE_LANE_REFUSED_CODE)
    message = detail.get("message")
    msg_s = str(message).strip() if message is not None else None
    return True, paste_s, code, msg_s


def parse_paste_lane_retry_thread_id(outcome: PostOutcome) -> str | None:
    """Paste-lane thread from HTTP 422 ``house_chat_turn_requires_paste_lane``."""
    if outcome.ok or outcome.http_status != 422:
        return None
    if outcome.paste_lane_refusal:
        return outcome.paste_lane_retry_thread_id
    raw = outcome.detail_preview
    if not raw:
        return None
    refusal, paste_id, _code, _msg = paste_lane_422_fields_from_response_text(raw)
    if not refusal:
        return None
    return paste_id


async def _mark_pointer_turn_read(
    client: Any,
    *,
    thread_id: str,
    pointer_turn: int,
    headers: dict[str, str],
) -> None:
    """Mark read only the admit pointer turn (exact turn_number)."""
    turn_number = max(1, int(pointer_turn))
    mark = await client.patch(
        f"/threads/{thread_id}/turns/read-state",
        json={"turn_numbers": [turn_number]},
        headers=headers,
    )
    if mark.status_code >= 300:
        logger.warning(
            "cdp mark_read pointer before post: thread=%s turn=%s status=%s body=%s",
            thread_id,
            turn_number,
            mark.status_code,
            mark.text[:200],
        )


async def post_cdp_turn(
    *,
    thread_id: str,
    to_agent: str,
    subject: str,
    body: str,
    request_id: str,
    pointer_turn: int = 1,
    allow_long_body: bool = False,
) -> PostOutcome:
    """Post on-behalf bus turn as ``from=web-anthropic`` (endpoint address).

    Marks only the admit pointer turn read, then posts with ``on_behalf: true``
    so the poster inbox gate is bypassed. CDP substrate is carried by
    ``execution_id`` / ``web-anthropic-cdp``, not a separate bus seat.
    """
    token = _agent_bus_token()
    allow_unset = os.getenv("ALLOW_UNSET_AGENT_BUS_TOKEN", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )
    if not token and not allow_unset:
        logger.warning("cdp on-behalf post skipped: AGENT_BUS_TOKEN unset")
        return PostOutcome(ok=False, http_status=None, detail_preview="token_unset")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    through = max(1, int(pointer_turn))
    try:
        async with make_async_client(DEFAULT_AGENT_BUS_URL, timeout=30.0) as client:
            await _mark_pointer_turn_read(
                client,
                thread_id=thread_id,
                pointer_turn=through,
                headers=headers,
            )
            payload: dict[str, Any] = {
                "thread": thread_id,
                "from": CDP_REPLY_FROM,
                "to": to_agent,
                "subject": subject,
                "body": body,
                "status": "open",
                "after_turn": 0,
                "on_behalf": True,
            }
            if allow_long_body:
                payload["allow_long_body"] = True
            resp = await client.post("/turns", json=payload, headers=headers)
            if resp.status_code < 300:
                return PostOutcome(ok=True, http_status=resp.status_code)
            preview = resp.text[:300]
            paste_refusal = False
            paste_lane_id: str | None = None
            refusal_code: str | None = None
            refusal_message: str | None = None
            if resp.status_code == 422:
                (
                    paste_refusal,
                    paste_lane_id,
                    refusal_code,
                    refusal_message,
                ) = paste_lane_422_fields_from_response_text(resp.text)
            logger.warning(
                "cdp on-behalf post failed: thread=%s status=%s body=%s",
                thread_id,
                resp.status_code,
                preview,
            )
            return PostOutcome(
                ok=False,
                http_status=resp.status_code,
                detail_preview=preview,
                paste_lane_refusal=paste_refusal,
                paste_lane_retry_thread_id=paste_lane_id,
                refusal_code=refusal_code,
                refusal_message=refusal_message,
            )
    except Exception as exc:  # noqa: BLE001 — delivery best-effort
        logger.warning(
            "cdp on-behalf post transport error: thread=%s err=%s request_id=%s",
            thread_id,
            exc,
            request_id,
        )
        return PostOutcome(
            ok=False,
            http_status=None,
            detail_preview=str(exc)[:300],
        )


_POST_RETRY_SLEEP_S = 0.5
ONBEHALF_POST_FAILED_STALL = "onbehalf_post_failed"


def format_onbehalf_delivery_failed_body(result: CdpGenerateResult) -> str:
    """Terminal body when harvest exists but on-behalf bus post failed."""
    prior_stall = result.stall_stage
    prior_reason = (result.extras or {}).get("reason")
    merged_extras = dict(result.extras or {})
    fail = CdpGenerateResult(
        ok=False,
        body=result.body or "",
        execution_id=result.execution_id,
        satellite_execution_id=result.satellite_execution_id,
        prompt_uri=result.prompt_uri,
        picker_model=result.picker_model,
        archive_uri=result.archive_uri,
        content_proof_uri=result.content_proof_uri,
        content_proof_sha256=result.content_proof_sha256,
        stall_stage=ONBEHALF_POST_FAILED_STALL,
        error=result.error or "on-behalf bus post failed after retry",
        substrate=result.substrate,
        cost_source=result.cost_source,
        extras=merged_extras,
    )
    lines = [format_cdp_result_body(fail)]
    if prior_stall and prior_stall != ONBEHALF_POST_FAILED_STALL:
        lines.append(f"- prior_stall_stage: `{prior_stall}`")
    if prior_reason:
        lines.append(f"- prior_reason: `{prior_reason}`")
    if result.archive_uri:
        lines.append(f"- prior_archive_uri: `{result.archive_uri}`")
    if result.content_proof_uri:
        lines.append(f"- prior_content_proof_uri: `{result.content_proof_uri}`")
    return "\n".join(lines)


from .cdp_onbehalf_delivery import deliver_cdp_result_turn  # noqa: E402, F401


async def _emit_upstream_overload_friction(
    *,
    execution_id: str,
    thread_id: str,
    result: CdpGenerateResult,
) -> None:
    """Best-effort cortex friction row when upstream overload exhausts (deduped)."""
    if execution_id in _UPSTREAM_OVERLOAD_FRICTION_EMITTED:
        return
    _UPSTREAM_OVERLOAD_FRICTION_EMITTED.add(execution_id)
    status_code = (result.extras or {}).get("status_code")
    note = (
        f"CDP generate upstream overload exhaust "
        f"execution_id={execution_id} thread_id={thread_id} "
        f"status_code={status_code} attempt=exhaust"
    )
    payload = {
        "tool": "friction",
        "arguments": json.dumps(
            {
                "owner": "service:universal-stargate",
                "category": "tool_error",
                "agent": "cdp-generate-worker",
                "actionable": True,
                "note": note,
            }
        ),
    }
    headers = internal_dispatch_headers(
        surface="code",
        seat="stargate",
        caller="cdp_generate_worker",
    )
    try:
        async with make_async_client(
            DEFAULT_CORTEX_URL, timeout=_CORTEX_FRICTION_TIMEOUT_S
        ) as client:
            resp = await client.post("/dispatch", json=payload, headers=headers)
        if resp.status_code >= 300:
            logger.warning(
                "cdp upstream overload friction failed: "
                "execution_id=%s status=%s body=%s",
                execution_id,
                resp.status_code,
                resp.text[:200],
            )
    except Exception as exc:  # noqa: BLE001 — friction is best-effort
        logger.warning(
            "cdp upstream overload friction transport error: execution_id=%s err=%s",
            execution_id,
            exc,
        )


async def run_cdp_worker(
    *,
    execution_id: str,
    model_id: str,
    thread_id: str,
    caller_agent: str,
    prompt_uri: str,
    request_id: str,
    pointer_turn: int = 1,
    max_wall_s: float | None = None,
    harvest_source: str = "auto",
    expected_size: str = "auto",
    download_output: bool = False,
    purpose: str | None = None,
    mission_kind: str | None = None,
    parent_thread: str | None = None,
    predecessor_registration_id: str | None = None,
    topic: str | None = None,
    project_uuid: str | None = None,
    claude_project_name: str | None = None,
    contract: str | None = None,
    impresario_role: str | None = None,
    claude_surface: str | None = None,
    mailbox_thread: str | None = None,
    client_platform: str | None = None,
    attested_by: str | None = None,
) -> None:
    """Stage already done at admit; run adapter and post proof/failure turn."""
    from .cdp_generate_reconcile import (
        attach_satellite_execution_id,
        finalize_cdp_generate,
    )

    to_agent = caller_agent
    from .cdp_cursor_reroute import REROUTE_ADMIT_SUBSTRATE, resolve_cdp_reroute

    reroute = resolve_cdp_reroute(model_id, impresario_role=impresario_role)
    admit_substrate = REROUTE_ADMIT_SUBSTRATE if reroute is not None else None
    publish_cdp_kwargs(
        CdpGenerateAdmitted,
        request_id=request_id,
        execution_id=execution_id,
        model=model_id,
        thread_id=thread_id,
        topic=topic,
        substrate=admit_substrate,
    )
    wall = float(max_wall_s) if max_wall_s is not None else DEFAULT_MAX_WALL_S
    loop = asyncio.get_running_loop()

    leg_satellite_id: list[str | None] = [None]

    def _on_submitted(satellite_execution_id: str) -> None:
        logger.debug(
            "cdp.generate.submitted.callback request_id=%s execution_id=%s "
            "satellite_execution_id=%s",
            request_id,
            execution_id,
            satellite_execution_id,
        )
        leg_satellite_id[0] = satellite_execution_id

        def _publish() -> None:
            attach_satellite_execution_id(
                execution_id=execution_id,
                satellite_execution_id=satellite_execution_id,
            )
            publish_cdp_kwargs(
                CdpGenerateSubmitted,
                request_id=request_id,
                execution_id=execution_id,
                satellite_execution_id=satellite_execution_id,
                model=model_id,
            )

        loop.call_soon_threadsafe(_publish)

    def _on_url_bound(
        chat_url: str,
        registration_id: str | None,
        seating_ordinal: int,
    ) -> None:
        def _publish() -> None:
            from agent_bus_store.db.threads_atomic import update_dispatch_link_chat_url

            from .cdp_hop_cse_bind import associate_hop_seated_cse

            publish_cdp_kwargs(
                CdpGenerateSeated,
                request_id=request_id,
                execution_id=execution_id,
                satellite_execution_id=leg_satellite_id[0],
                registration_id=registration_id,
                chat_url=chat_url,
                seating_ordinal=seating_ordinal,
                observed_at=datetime.now(UTC).isoformat(),
                terminal=False,
            )
            update_dispatch_link_chat_url(
                thread_id=thread_id,
                execution_id=execution_id,
                chat_url=chat_url,
            )
            associate_hop_seated_cse(
                mission_kind=mission_kind,
                thread_id=thread_id,
                parent_thread=parent_thread,
                chat_url=chat_url,
                registration_id=registration_id,
                execution_id=execution_id,
                prompt_uri=prompt_uri,
                purpose=purpose,
                mailbox_thread=mailbox_thread,
                client_platform=client_platform,
                attested_by=attested_by,
            )

        loop.call_soon_threadsafe(_publish)

    try:
        from .prompt_expand_prelude import maybe_expand_cdp_prompt

        prompt_uri = await asyncio.to_thread(
            maybe_expand_cdp_prompt,
            prompt_uri=prompt_uri,
            execution_id=execution_id,
            thread_id=thread_id,
            parent_thread=parent_thread,
            caller_agent=caller_agent,
            contract=contract,
            model_id=model_id,
        )
        from .cdp_cursor_reroute import run_cdp_reroute_via_cursor_sdk

        if reroute is not None:
            result = await run_cdp_reroute_via_cursor_sdk(
                execution_id=execution_id,
                prompt_uri=prompt_uri,
                model_id=model_id,
                thread_id=thread_id,
                caller_agent=caller_agent,
                max_wall_s=wall,
                impresario_role=impresario_role,
            )
            await finalize_cdp_generate(
                result=result,
                request_id=request_id,
                thread_id=thread_id,
                to_agent=to_agent,
                pointer_turn=pointer_turn,
                via="worker",
            )
            return
        from .cdp_pre_paste_context import build_pre_paste_retry_context

        pre_paste = build_pre_paste_retry_context(
            thread_id=thread_id,
            execution_id=execution_id,
            request_id=request_id,
            purpose=purpose,
        )
        result = await asyncio.to_thread(
            run_cdp_generate,
            execution_id=execution_id,
            model_id=model_id,
            prompt_uri=prompt_uri,
            max_wall_s=wall,
            harvest_source=harvest_source,  # type: ignore[arg-type]
            expected_size=expected_size,  # type: ignore[arg-type]
            download_output=download_output,
            purpose=purpose,
            mission_kind=mission_kind,
            parent_thread=parent_thread,
            predecessor_registration_id=predecessor_registration_id,
            project_uuid=project_uuid,
            claude_project_name=claude_project_name,
            contract=contract,
            on_submitted=_on_submitted,
            on_url_bound=_on_url_bound,
            claude_surface=claude_surface,  # type: ignore[arg-type]
            pre_paste_retry=pre_paste,
        )
    except asyncio.CancelledError:
        leg_satellite: str | None = None
        from .cdp_generate_reconcile import read_inflight_leg

        leg = read_inflight_leg(execution_id)
        if leg is not None:
            leg_satellite = leg.satellite_execution_id
        cancelled = CdpGenerateResult(
            ok=False,
            body="",
            execution_id=execution_id,
            satellite_execution_id=leg_satellite,
            prompt_uri=prompt_uri,
            picker_model=model_id.split("/", 1)[-1],
            stall_stage="worker_cancelled",
            error="CDP worker task cancelled",
        )
        await finalize_cdp_generate(
            result=cancelled,
            request_id=request_id,
            thread_id=thread_id,
            to_agent=to_agent,
            pointer_turn=pointer_turn,
            via="worker",
        )
        raise
    except Exception as exc:  # noqa: BLE001
        logger.exception("cdp worker crashed: execution_id=%s", execution_id)
        result = CdpGenerateResult(
            ok=False,
            body="",
            execution_id=execution_id,
            satellite_execution_id=None,
            prompt_uri=prompt_uri,
            picker_model=model_id.split("/", 1)[-1],
            error=f"worker_crash: {exc}",
        )

    fallback_model = review_fallback_model(
        contract=contract,
        model_id=model_id,
        stall_stage=result.stall_stage,
    )
    if fallback_model is not None:
        from .cdp_generate_inflight_ledger import upsert_inflight_leg

        fallback_execution_id = f"{execution_id}:fable"
        fallback_wall = fallback_wall_s(wall)
        upsert_inflight_leg(
            execution_id=execution_id,
            request_id=request_id,
            thread_id=thread_id,
            pointer_turn=pointer_turn,
            caller_agent=caller_agent,
            prompt_uri=prompt_uri,
            model_id=fallback_model,
            max_wall_s=fallback_wall,
            purpose=purpose,
        )
        try:
            fallback = await asyncio.to_thread(
                run_cdp_generate,
                execution_id=fallback_execution_id,
                model_id=fallback_model,
                prompt_uri=prompt_uri,
                max_wall_s=fallback_wall,
                harvest_source=harvest_source,  # type: ignore[arg-type]
                expected_size=expected_size,  # type: ignore[arg-type]
                download_output=download_output,
                purpose=purpose,
                mission_kind=mission_kind,
                parent_thread=parent_thread,
                project_uuid=project_uuid,
                claude_project_name=claude_project_name,
                contract=contract,
                on_submitted=_on_submitted,
                on_url_bound=_on_url_bound,
            )
        except asyncio.CancelledError:
            cancelled = CdpGenerateResult(
                ok=False,
                body="",
                execution_id=execution_id,
                satellite_execution_id=leg_satellite_id[0],
                prompt_uri=prompt_uri,
                picker_model=fallback_model.split("/", 1)[-1],
                stall_stage="worker_cancelled",
                error="CDP review fallback cancelled",
            )
            await finalize_cdp_generate(
                result=cancelled,
                request_id=request_id,
                thread_id=thread_id,
                to_agent=to_agent,
                pointer_turn=pointer_turn,
                via="worker",
            )
            raise
        except Exception:
            logger.exception(
                "cdp review fallback crashed: execution_id=%s model=%s",
                execution_id,
                fallback_model,
            )
            result = note_unadopted_review_fallback(
                result,
                fallback_model=fallback_model,
                fallback_execution_id=fallback_execution_id,
                stall_stage="worker_crash",
            )
        else:
            if adopt_review_fallback(ok=fallback.ok, body=fallback.body):
                result = rebase_review_fallback(
                    fallback,
                    original_execution_id=execution_id,
                    original_model_id=model_id,
                    fallback_model=fallback_model,
                    primary_satellite_execution_id=result.satellite_execution_id,
                )
            else:
                result = note_unadopted_review_fallback(
                    result,
                    fallback_model=fallback_model,
                    fallback_execution_id=fallback.execution_id,
                    stall_stage=fallback.stall_stage,
                )

    await finalize_cdp_generate(
        result=result,
        request_id=request_id,
        thread_id=thread_id,
        to_agent=to_agent,
        pointer_turn=pointer_turn,
        via="worker",
    )
