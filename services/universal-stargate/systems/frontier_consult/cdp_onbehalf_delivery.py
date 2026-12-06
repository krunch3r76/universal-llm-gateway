"""CDP on-behalf success delivery — oversized harvest spill to cortex pointer."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from typing import Any

from bus_compact_pointer import (
    BodyMode,
    build_section_map,
    compact_pointer_body,
    extract_verdict_line,
)
from claude_bundles.cdp_model_endpoint import CdpGenerateResult
from services.git_integration_worker.cursor_sdk_closeout_harvest import _fenced_spans
from universal_logging import get_logger

from .cdp_onbehalf_route import OnbehalfDeliveryRoute

logger = get_logger(__name__)

BUS_MAX_BODY_CHARS = 64_000
_POST_RETRY_SLEEP_S = 0.5
_EVENT_ERROR_MAX_CHARS = 300
NO_POST_ATTEMPTED = "no_post_attempted"
_DEGRADED_SIDECAR_WARNING = (
    "WARNING: sidecar write failed; reply delivered inline (no sidecar_ref/sha256)"
)


def degraded_sidecar_delivery_body(body: str) -> bool:
    """True when ok=True delivery fell back after cortex sidecar write failure."""
    return body.startswith(_DEGRADED_SIDECAR_WARNING)


def build_cdp_degraded_inline_body(*, format_metadata: str, harvest: str) -> str:
    """Inline ok=True body when compact sidecar persistence failed."""
    meta = format_metadata.strip()
    text = harvest if harvest else "_empty harvest_"
    if meta:
        return f"{_DEGRADED_SIDECAR_WARNING}\n{meta}\n\n{text}"
    return f"{_DEGRADED_SIDECAR_WARNING}\n\n{text}"


def _bounded_degraded_fallback(full_body: str) -> str:
    """Truncate degraded inline for allow_long_body after spill refusal."""
    if len(full_body) <= BUS_MAX_BODY_CHARS:
        return full_body
    trimmed = full_body[:BUS_MAX_BODY_CHARS].rstrip()
    for _ in range(32):
        dropped = len(full_body) - len(trimmed)
        note = (
            f"\n… truncated {dropped} chars "
            "(sidecar write failed; allow_long_body fallback)"
        )
        candidate = trimmed + note
        if len(candidate) <= BUS_MAX_BODY_CHARS:
            return candidate
        over = len(candidate) - BUS_MAX_BODY_CHARS
        trimmed = full_body[: max(0, len(trimmed) - over)].rstrip()
    return full_body[: max(0, BUS_MAX_BODY_CHARS - 80)].rstrip() + note


# Same shape as master_review_owed.CANONICAL_VERDICT_RE (binder contract).
_CANONICAL_VERDICT_RE = re.compile(
    r"(?im)^VERDICT:[ \t]+(APPROVE|REQUEST_CHANGES)[ \t]+"
    r"range=([0-9a-f]{40})\.\.([0-9a-f]{40})[ \t]+head=\3"
    r"(?:[ \t]+fixes=([0-9a-f]{40}))?[ \t]*$"
)


def collapse_identical_unfenced_canonical_verdicts(harvest: str) -> str:
    """Drop repeat unfenced canonical VERDICT lines; keep first; fences unchanged."""
    if not harvest:
        return harvest
    spans = _fenced_spans(harvest)
    seen: set[str] = set()
    kept: list[str] = []
    offset = 0
    for line in harvest.splitlines(keepends=True):
        in_fence = any(start <= offset < end for start, end in spans)
        stripped = line.rstrip("\r\n")
        if (
            not in_fence
            and _CANONICAL_VERDICT_RE.fullmatch(stripped) is not None
            and stripped in seen
        ):
            offset += len(line)
            continue
        if not in_fence and _CANONICAL_VERDICT_RE.fullmatch(stripped) is not None:
            seen.add(stripped)
        kept.append(line)
        offset += len(line)
    return "".join(kept)


@dataclass(frozen=True)
class SidecarResult:
    uri: str
    sha256: str
    body_chars: int


def extract_pointer_summary(content: str, *, max_chars: int = 300) -> str | None:
    """First heading + sentence for relocation pointer preview."""
    body = content.lstrip()
    if body.startswith("---"):
        end = body.find("\n---", 3)
        if end != -1:
            body = body[end + 4 :].lstrip()
    if not body:
        return None
    lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
    heading = None
    for ln in lines:
        if ln.startswith("#"):
            heading = ln.lstrip("#").strip()
            break
    prose = next(
        (ln for ln in lines if not ln.startswith(("#", "```", "|", "-", "*"))),
        "",
    )
    sentence = prose.split(". ")[0].strip()
    out = " — ".join(p for p in (heading, sentence) if p) or body
    return out[:max_chars].rstrip()


def _metadata_protected_lines(format_metadata: str) -> list[str]:
    return [ln.strip() for ln in format_metadata.splitlines() if ln.strip()]


def build_relocation_pointer(
    result: CdpGenerateResult,
    *,
    sidecar_uri: str,
    sha256: str,
    body_chars: int,
    summary: str | None,
    sidecar_markdown: str | None = None,
    format_metadata: str = "",
) -> str:
    """Compact bus turn body citing durable harvest archive."""
    text = sidecar_markdown or ""
    section_map, hidden = build_section_map(text) if text else ([], 0)
    original_rows = len(section_map) + hidden
    tail: str | None = None
    if hidden:
        rel = sidecar_uri.removeprefix("cortex://")
        tail = f"+{hidden} more (md_list {rel})"
    verdict = extract_verdict_line(text) if text else None
    if verdict is None:
        verdict = "RELOCATED"
    context: list[str] = [
        f"harvest_chars: {body_chars}",
        f"picker: {result.picker_model}",
    ]
    if summary:
        context.append(summary[:240])
    return compact_pointer_body(
        verdict=verdict,
        execution_id=result.execution_id,
        satellite_execution_id=result.satellite_execution_id,
        archive_uri=result.archive_uri,
        content_proof_uri=result.content_proof_uri,
        protected_lines=_metadata_protected_lines(format_metadata),
        sidecar_uri=sidecar_uri,
        sidecar_sha256=sha256,
        section_map=section_map,
        context_lines=context,
        section_tail=tail,
        section_map_source_rows=original_rows if text else 0,
    )


async def write_cdp_harvest_sidecar(
    *,
    result: CdpGenerateResult,
    thread_id: str,
    subject: str,
    content: str,
    oversized: bool,
) -> SidecarResult | None:
    """Persist harvest to cortex thread sidecar before pointer post."""
    from systems.pipeline.core.handlers.thread_persistence.events import cx_async

    try:
        sidecar_result = await cx_async(
            "thread_sidecar_write",
            {
                "thread": thread_id,
                "subject": subject,
                "content": content,
                "from_agent": "web-anthropic",
                "execution_id": result.execution_id,
                "oversized": oversized,
            },
        )
    except Exception as exc:
        logger.error(
            "CDP on-behalf sidecar write failed: execution_id=%s thread=%s error=%s",
            result.execution_id,
            thread_id,
            exc,
        )
        return None
    if "error" in sidecar_result:
        logger.error(
            "CDP on-behalf sidecar write failed: execution_id=%s thread=%s error=%s",
            result.execution_id,
            thread_id,
            sidecar_result.get("error"),
        )
        return None
    sha = sidecar_result.get("sha256")
    uri = sidecar_result.get("uri")
    body_chars = sidecar_result.get("body_chars")
    if not sha or not uri or body_chars is None:
        logger.error(
            "CDP on-behalf sidecar write incomplete: execution_id=%s thread=%s keys=%s",
            result.execution_id,
            thread_id,
            sorted(sidecar_result.keys()),
        )
        return None
    return SidecarResult(
        uri=str(uri),
        sha256=str(sha),
        body_chars=int(body_chars),
    )


async def build_cdp_success_delivery_body(
    *,
    result: CdpGenerateResult,
    thread_id: str,
    subject: str,
    format_metadata: str,
    pointer_only: bool = False,
    body_mode: BodyMode = "compact",
) -> str | None:
    """Build ok=True delivery body; degraded inline when sidecar write failed.

    ``body_mode=compact`` (default) always sidecars harvest and posts a compact
      pointer. ``inline`` preserves legacy inline harvest up to ``BUS_MAX_BODY_CHARS``.
      ``pointer_only`` keeps the legacy minimal pointer (no section map / summary).
    """
    if pointer_only and body_mode == "compact":
        body_mode = "pointer_only"
    raw_harvest = result.body
    harvest = (
        collapse_identical_unfenced_canonical_verdicts(raw_harvest)
        if raw_harvest
        else "_empty harvest_"
    )
    if body_mode == "inline":
        inline_body = f"{format_metadata}\n\n{harvest}"
        if len(inline_body) <= BUS_MAX_BODY_CHARS:
            return inline_body
        body_mode = "compact"

    if body_mode in ("compact", "pointer_only"):
        body_chars = len(result.body or "")
        store_content = harvest
        sidecar_uri: str
        sidecar_sha: str
        map_source = store_content
        if result.archive_uri and result.content_proof_sha256:
            sidecar_uri = result.archive_uri
            sidecar_sha = result.content_proof_sha256
            map_source = store_content
        else:
            sidecar = await write_cdp_harvest_sidecar(
                result=result,
                thread_id=thread_id,
                subject=subject,
                content=store_content,
                oversized=body_mode == "compact",
            )
            if sidecar is None:
                logger.warning(
                    "CDP on-behalf sidecar write failed; delivering inline harvest: "
                    "execution_id=%s thread=%s",
                    result.execution_id,
                    thread_id,
                )
                return build_cdp_degraded_inline_body(
                    format_metadata=format_metadata,
                    harvest=harvest,
                )
            sidecar_uri = sidecar.uri
            sidecar_sha = sidecar.sha256
            map_source = store_content

        meta_lines = _metadata_protected_lines(format_metadata)

        if body_mode == "pointer_only":
            return build_relocation_pointer(
                result,
                sidecar_uri=sidecar_uri,
                sha256=sidecar_sha,
                body_chars=body_chars,
                summary=None,
                sidecar_markdown=None,
                format_metadata=format_metadata,
            )

        section_map, hidden = build_section_map(map_source) if map_source else ([], 0)
        original_rows = len(section_map) + hidden
        tail: str | None = None
        if hidden:
            rel = sidecar_uri.removeprefix("cortex://")
            tail = f"+{hidden} more (md_list {rel})"
        verdict = extract_verdict_line(store_content) or "OK"
        context = [
            f"picker: {result.picker_model}",
            f"harvest_chars: {body_chars}",
        ]
        pointer = compact_pointer_body(
            verdict=verdict,
            execution_id=result.execution_id,
            satellite_execution_id=result.satellite_execution_id,
            archive_uri=result.archive_uri,
            content_proof_uri=result.content_proof_uri,
            protected_lines=meta_lines,
            sidecar_uri=sidecar_uri,
            sidecar_sha256=sidecar_sha,
            section_map=section_map,
            context_lines=context,
            section_tail=tail,
            section_map_source_rows=original_rows,
        )
        return pointer

    return None


def _post_extra_for_body(body: str) -> dict[str, Any]:
    """``allow_long_body`` for inline/failure posts (not compact sidecar pointers)."""
    if "sidecar_ref:" in body:
        return {}
    if len(body) > 1500:
        return {"allow_long_body": True}
    return {}


def _capped(text: str, max_len: int) -> str:
    """Cap ``text`` at ``max_len`` chars; an ellipsis marks the cut."""
    if len(text) <= max_len:
        return text
    return text[: max(0, max_len - 1)].rstrip() + "…"


def _outcome_reason(outcome: Any) -> str | None:
    """Reason one failed POST outcome carries: refusal code first, else preview."""
    code = getattr(outcome, "refusal_code", None)
    msg = getattr(outcome, "refusal_message", None)
    if code and msg:
        return f"{code}: {msg}"
    if code:
        return str(code)
    preview = getattr(outcome, "detail_preview", None)
    return str(preview) if preview else None


def _delivery_failure_error(
    route: OnbehalfDeliveryRoute,
    outcome: Any,
    *,
    fallback_stall: str,
    notice: Any = None,
) -> str:
    """Bounded ``error`` text for ``cdp.generate.delivery_failed``.

    Leads with the failure that ended the result attempt (``outcome``). A house
    paste-lane refusal recorded earlier in the same delivery, and a DELIVERY
    FAILED notice that also failed, are appended as context and never replace
    it. The whole string stays within ``_EVENT_ERROR_MAX_CHARS``; the context
    suffix is kept and the leading reason is the part that gets cut.
    """
    context = ""
    if route.house_refused and not getattr(outcome, "paste_lane_refusal", False):
        code = _capped(str(route.refusal_code), 64)
        lane = _capped(str(route.paste_lane_id or "none"), 24)
        context += f"; house_refusal={code} paste_lane={lane}"
    if notice is not None and not notice.ok:
        context += f"; notice_post_failed http_status={notice.http_status}"
    reason = _outcome_reason(outcome) or fallback_stall
    return _capped(reason, _EVENT_ERROR_MAX_CHARS - len(context)) + context


async def _post_degraded_ok_body(
    route: OnbehalfDeliveryRoute,
    *,
    to_agent: str,
    subject: str,
    full_body: str,
    request_id: str,
    pointer_turn: int,
    enable_bounded_fallback: bool = True,
    allow_repeat: bool = False,
):
    """Post degraded ok=True body; bus auto-spill handles bodies > brief limit."""
    primary = await route.post(
        body_kind="degraded_full",
        to_agent=to_agent,
        subject=subject,
        body=full_body,
        request_id=request_id,
        pointer_turn=pointer_turn,
        allow_repeat=allow_repeat,
    )
    if primary.ok or not enable_bounded_fallback:
        return primary
    if route.house_closed() and route.paste_lane_id is None:
        return primary
    bounded = _bounded_degraded_fallback(full_body)
    return await route.post(
        body_kind="degraded_bounded",
        to_agent=to_agent,
        subject=subject,
        body=bounded,
        request_id=request_id,
        pointer_turn=pointer_turn,
        post_extra={"allow_long_body": True},
    )


async def deliver_cdp_result_turn(
    *,
    result: CdpGenerateResult,
    thread_id: str,
    to_agent: str,
    request_id: str,
    pointer_turn: int = 1,
    pointer_only: bool = False,
    body_mode: BodyMode = "compact",
) -> bool:
    """Post CDP result with spill/pointer for oversized ok=True harvests."""
    from .cdp_events import CdpGenerateDeliveryFailed, publish_cdp_kwargs
    from .cdp_generate_worker import (
        ONBEHALF_POST_FAILED_STALL,
        PostOutcome,
        cdp_result_subject,
        format_cdp_result_body,
        format_onbehalf_delivery_failed_body,
    )

    route = OnbehalfDeliveryRoute(house_thread_id=thread_id)
    last_outcome: Any = None
    subject = cdp_result_subject(result)

    def _emit_delivery_failed(outcome: Any, *, notice: Any = None) -> None:
        err = _delivery_failure_error(
            route,
            outcome,
            fallback_stall=ONBEHALF_POST_FAILED_STALL,
            notice=notice,
        )
        publish_cdp_kwargs(
            CdpGenerateDeliveryFailed,
            request_id=request_id,
            execution_id=result.execution_id,
            thread_id=thread_id,
            stall_stage=ONBEHALF_POST_FAILED_STALL,
            http_status=outcome.http_status,
            detail_preview=outcome.detail_preview,
            error=err,
            archive_uri=result.archive_uri,
        )

    if result.ok:
        metadata = format_cdp_result_body(result)
        body = await build_cdp_success_delivery_body(
            result=result,
            thread_id=thread_id,
            subject=subject,
            format_metadata=metadata,
            pointer_only=pointer_only,
            body_mode=body_mode,
        )
        if body is not None and degraded_sidecar_delivery_body(body):
            last_outcome = await _post_degraded_ok_body(
                route,
                to_agent=to_agent,
                subject=subject,
                full_body=body,
                request_id=request_id,
                pointer_turn=pointer_turn,
                enable_bounded_fallback=True,
            )
            if last_outcome.ok:
                return True
            if not route.house_closed() and not last_outcome.ok:
                await asyncio.sleep(_POST_RETRY_SLEEP_S)
                last_outcome = await _post_degraded_ok_body(
                    route,
                    to_agent=to_agent,
                    subject=subject,
                    full_body=body,
                    request_id=request_id,
                    pointer_turn=pointer_turn,
                    enable_bounded_fallback=False,
                    allow_repeat=True,
                )
                if last_outcome.ok:
                    return True
            body = None
        elif body is not None:
            compact_extra = _post_extra_for_body(body)
            last_outcome = await route.post(
                body_kind="compact",
                to_agent=to_agent,
                subject=subject,
                body=body,
                request_id=request_id,
                pointer_turn=pointer_turn,
                post_extra=compact_extra,
            )
            if last_outcome.ok:
                return True
            if not route.house_closed() and not last_outcome.ok:
                await asyncio.sleep(_POST_RETRY_SLEEP_S)
                last_outcome = await route.post(
                    body_kind="compact",
                    to_agent=to_agent,
                    subject=subject,
                    body=body,
                    request_id=request_id,
                    pointer_turn=pointer_turn,
                    post_extra=compact_extra,
                    allow_repeat=True,
                )
                if last_outcome.ok:
                    return True
        if last_outcome is not None and last_outcome.ok:
            return True
        if last_outcome is None:
            # No result body was built, so nothing was posted. Say exactly that;
            # never report a bus refusal the bus did not send.
            last_outcome = PostOutcome(
                ok=False,
                detail_preview=(
                    f"{NO_POST_ATTEMPTED}: body_not_built "
                    f"body_mode={_capped(str(body_mode), 40)!r}"
                ),
            )
        if route.house_closed() and route.paste_lane_id is None:
            _emit_delivery_failed(last_outcome)
            return False
        fail_subject = f"cdp DELIVERY FAILED — {result.execution_id[:8]}"
        fail_body = format_onbehalf_delivery_failed_body(result)
        final = await route.post(
            body_kind="delivery_failed",
            to_agent=to_agent,
            subject=fail_subject,
            body=fail_body,
            request_id=request_id,
            pointer_turn=pointer_turn,
        )
        if not final.ok:
            logger.critical(
                "cdp on-behalf DELIVERY FAILED post also failed "
                "(bus unreachable residual): thread=%s execution_id=%s "
                "stall_stage=%s request_id=%s",
                thread_id,
                result.execution_id,
                ONBEHALF_POST_FAILED_STALL,
                request_id,
            )
        _emit_delivery_failed(last_outcome, notice=final)
        return False

    body = format_cdp_result_body(result)
    compact_pointer = "sidecar_ref:" in body
    allow_long = not compact_pointer and len(body) > 1500
    post_extra = {"allow_long_body": True} if allow_long else {}
    last_outcome = await route.post(
        body_kind="result",
        to_agent=to_agent,
        subject=subject,
        body=body,
        request_id=request_id,
        pointer_turn=pointer_turn,
        post_extra=post_extra,
    )
    if last_outcome.ok:
        return True
    if route.house_closed() and route.paste_lane_id is None:
        _emit_delivery_failed(last_outcome)
        return False
    if not route.house_closed() and not last_outcome.ok:
        await asyncio.sleep(_POST_RETRY_SLEEP_S)
        last_outcome = await route.post(
            body_kind="result",
            to_agent=to_agent,
            subject=subject,
            body=body,
            request_id=request_id,
            pointer_turn=pointer_turn,
            post_extra=post_extra,
            allow_repeat=True,
        )
        if last_outcome.ok:
            return True
    fail_subject = f"cdp DELIVERY FAILED — {result.execution_id[:8]}"
    fail_body = format_onbehalf_delivery_failed_body(result)
    final = await route.post(
        body_kind="delivery_failed",
        to_agent=to_agent,
        subject=fail_subject,
        body=fail_body,
        request_id=request_id,
        pointer_turn=pointer_turn,
    )
    if not final.ok:
        logger.critical(
            "cdp on-behalf DELIVERY FAILED post also failed "
            "(bus unreachable residual): thread=%s execution_id=%s "
            "stall_stage=%s request_id=%s",
            thread_id,
            result.execution_id,
            ONBEHALF_POST_FAILED_STALL,
            request_id,
        )
    _emit_delivery_failed(last_outcome, notice=final)
    return False
