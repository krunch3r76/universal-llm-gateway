"""POST git_integration_worker cursor-sdk dispatch after handoff thread creation."""

from __future__ import annotations

import os
import uuid
from pathlib import Path
from typing import Any, Literal

import httpx
from agent_bus_store.close_on_read import CloseContract, append_close_on_read_marker
from agent_bus_store.disposition import append_bus_lifecycle_tags
from giw_endpoint import git_integration_worker_base_url
from transport_utils import DEFAULT_AGENT_BUS_URL, make_async_client
from universal_logging import get_logger

logger = get_logger(__name__)

# Explicit Turn-0 inject budget for packet-named invariants (not unbounded paste).
_DISPATCH_PREAMBLE_INJECT_BUDGET_BYTES = 16_384
_DEFAULT_SOURCE_REPO = Path(
    os.environ.get(
        "GIT_INTEGRATION_SOURCE_REPO",
        "/mnt/torus/projects/universal-llm-gateway",
    )
)


def _plugin_census_mount_slugs(packet_ids: tuple[str, ...]) -> frozenset[str]:
    """Slugs already on every non-bare dispatch HOME via the plugin census copy."""
    from agent_seat.guidance_entity import entity_slug_from_id

    plugin_skills = (
        _DEFAULT_SOURCE_REPO.expanduser()
        / "cursor-plugins"
        / "ulg-ecosystem"
        / "skills"
    )
    mounts: set[str] = set()
    for entity_id in packet_ids:
        slug = entity_slug_from_id(entity_id)
        if (plugin_skills / slug / "SKILL.md").is_file():
            mounts.add(slug)
    return frozenset(mounts)


def _worker_read_timeout_s() -> float:
    """Friction 23001: read timeout on the worker admission POST.

    Env-configurable; default 60s. The worker now responds fast (baseline
    capture deferred off the request path), but headroom prevents
    false-negative 599s — which the caller may retry, duplicating execution
    (friction 23002) — if admission ever slows again.
    """
    raw = os.environ.get("CURSOR_SDK_WORKER_READ_TIMEOUT_S", "60")
    try:
        return float(raw)
    except ValueError:
        return 60.0


_WORKER_TIMEOUT = httpx.Timeout(
    connect=5.0, read=_worker_read_timeout_s(), write=10.0, pool=5.0
)


def resolve_close_contract_bus_lifecycle(
    close_contract: CloseContract | None,
) -> Literal["persistent", "ephemeral"] | None:
    """Map close-contract to lifecycle; ``lead`` reserves closure for adjudication."""
    if close_contract == "lead":
        return "persistent"
    return None


def assemble_cursor_sdk_generate_tags(
    base_tags: list[str],
    *,
    close_contract: CloseContract = "auto",
    bus_lifecycle: Literal["persistent", "ephemeral"] | None = None,
) -> list[str]:
    """Apply bus lifecycle + close-on-read marker for cursor-sdk generate threads."""
    effective_lifecycle: Literal["persistent", "ephemeral"] = (
        resolve_close_contract_bus_lifecycle(close_contract)
        or bus_lifecycle
        or "ephemeral"
    )
    tagged = append_bus_lifecycle_tags(base_tags, bus_lifecycle=effective_lifecycle)
    return append_close_on_read_marker(
        tagged,
        bus_lifecycle=effective_lifecycle,
        close_contract=close_contract,
    )


def _classify_transport_error(exc: httpx.HTTPError) -> str:
    if isinstance(exc, httpx.TimeoutException):
        return "timeout"
    if isinstance(exc, httpx.RemoteProtocolError | httpx.DecodingError):
        return "bad_response"
    if isinstance(exc, httpx.ConnectError):
        err_str = str(exc).lower()
        if any(
            token in err_str
            for token in ("getaddrinfo", "name or service not known", "nodename")
        ):
            return "dns"
        if any(token in err_str for token in ("ssl", "tls", "certificate")):
            return "tls"
        return "connect_refused"
    return "unknown"


def _transport_failure_detail(
    *,
    dispatch_id: str,
    exc: httpx.HTTPError,
) -> dict[str, Any]:
    worker_code = "CURSOR_WORKER_UNREACHABLE"
    return {
        "status_code": 599,
        "http_status": None,
        "code": worker_code,
        "worker_error_code": worker_code,
        "message": str(exc),
        "failure_layer": "transport",
        "transport_error_kind": _classify_transport_error(exc),
        "dispatch_id": dispatch_id,
        "detail_summary": str(exc),
    }


def worker_base_url() -> str:
    """Base URL for the git-integration-worker HTTP admit the SDK poster calls.

    ``GIT_INTEGRATION_WORKER_URL`` wins, else HOST/PORT; see giw_endpoint.
    """
    return git_integration_worker_base_url()


def derive_cursor_sdk_prompt_preamble(
    *,
    handoff_contract: str,
    pointer: str,
    packet_text: str = "",
) -> str | None:
    """Implement paragraph, plus packet-named invariant bodies.

    ``contract=bare`` skips the implement paragraph. It does not skip
    invariant injection: ids in the packet ``<invariants>`` block are
    explicit, and bare has removed the plugin census that would otherwise
    make those bodies discoverable. Returns ``None`` when bare has nothing
    to inject. Other contracts return the implement paragraph, the injected
    section, or both. No I/O beyond the inject-registry body lookup.
    """
    is_bare = (handoff_contract or "").strip().lower() == "bare"
    preamble: str | None = None
    if not is_bare and handoff_contract == "implement":
        for line in pointer.splitlines():
            stripped = line.strip()
            if stripped.startswith("Contract:"):
                preamble = (
                    f"{stripped} Execute this task NOW using your tools. Make the "
                    "code/file changes the packet specifies. If you are blocked, "
                    "reply with `status: blocked` and the specific reason. Do NOT "
                    "reply with an acknowledgement-only message."
                )
                break
    if not packet_text:
        return None if is_bare else preamble
    from agent_seat.inject_registry import (
        parse_packet_invariant_skill_ids,
        resolve_injected_bodies,
    )

    packet_ids = parse_packet_invariant_skill_ids(packet_text)
    if not packet_ids:
        return None if is_bare else preamble
    provider_mount_slugs = (
        frozenset() if is_bare else _plugin_census_mount_slugs(packet_ids)
    )
    already_present = "\n".join(part for part in (pointer, preamble or "") if part)
    resolution = resolve_injected_bodies(
        "",
        role="cursor-sdk",
        platform="cursor",
        inject_profile="dispatch",
        packet_invariant_ids=packet_ids,
        budget_bytes=_DISPATCH_PREAMBLE_INJECT_BUDGET_BYTES,
        already_present=already_present,
        provider_mount_slugs=provider_mount_slugs,
    )
    if not resolution.block_md:
        return None if is_bare else preamble
    injected_section = f"## Injected invariant bodies\n{resolution.block_md.strip()}\n"
    if is_bare or not preamble:
        return injected_section.strip()
    return f"{injected_section}\n{preamble}"


_WORKER_REFUSAL_DATA_KEYS = (
    "queued",
    "admitted",
    "reason_code",
    "retry_after_s",
    "resubmit",
    "dispatch_id",
    "fix_hint",
)


def _parse_worker_error(resp: httpx.Response, *, dispatch_id: str) -> dict[str, Any]:
    try:
        body = resp.json()
    except ValueError:
        body = {"message": resp.text[:500]}
    if not isinstance(body, dict):
        body = {"message": str(body)}
    code = body.get("code") or "CURSOR_DISPATCH_REJECTED"
    message = body.get("message") or resp.text[:500]
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    blocking = data.get("blocking_dispatch_id")
    resume_reason = data.get("reason")
    failure_layer = data.get("failure_layer") or body.get("failure_layer")
    if not failure_layer and data.get("validation_stage") == "pre_admission":
        failure_layer = "admission"
    detail: dict[str, Any] = {
        "status_code": resp.status_code,
        "http_status": resp.status_code,
        "code": str(code),
        "worker_error_code": str(code),
        "message": str(message),
        "blocking_dispatch_id": blocking,
        "failure_layer": failure_layer or "http",
        "validation_stage": data.get("validation_stage"),
        "dispatch_id": dispatch_id,
        "detail_summary": str(message),
        "source": body.get("source"),
        "retryable": body.get("retryable"),
        "data": data,
        "envelope": body,
    }
    if resume_reason is not None:
        detail["resume_reason"] = resume_reason
    for key in _WORKER_REFUSAL_DATA_KEYS:
        if key in data and data[key] is not None:
            detail[key] = data[key]
    if data.get("queued") is not True:
        detail["queued"] = False
    return detail


def _parse_worker_success(resp: httpx.Response) -> dict[str, Any]:
    try:
        body = resp.json()
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    detail: dict[str, Any] = {
        "status_code": resp.status_code,
        "ticket": body,
    }
    if isinstance(body, dict) and body.get("dispatch_id"):
        detail["dispatch_id"] = str(body["dispatch_id"])
    if resp.status_code == 202 or body.get("status") == "queued":
        detail["queued"] = True
    return detail


async def dispatch_cursor_sdk_worker(
    *,
    request_id: str,
    thread_id: str,
    model: str,
    execution_id: str,
    packet_path: str,
    handoff_contract: str,
    caller_agent: str | None = None,
    prompt_preamble: str | None = None,
    model_knobs: dict[str, str] | None = None,
    read_only: bool | None = None,
    close_contract: CloseContract = "auto",
    dispatch_id: str | None = None,
    nest_under: str | None = None,
    lane: Literal["A", "B"] | None = None,
    workspace: str | None = None,
    refuse_if_lease_held: bool = False,
    hop_from: str | None = None,
    hop_seq: int | None = None,
    hop_reason: str | None = None,
    resume_of: str | None = None,
    caller_dispatch_id: str | None = None,
    continuity_root_thread_id: str | None = None,
    skills: tuple[str, ...] | list[str] | None = None,
    work_key: str | None = None,
    source_ref: str | None = None,
    force: bool = False,
    force_reason: str | None = None,
    hop_park_release: bool = False,
    claim_id: str | None = None,
    impresario_envelope: dict[str, Any] | None = None,
    caller_transcript_id: str | None = None,
    bus_lifecycle: Literal["persistent", "ephemeral"] | None = None,
    wake_lane: str | None = None,
    parent_dispatch_thread_id: str | None = None,
    ban_override: bool = False,
    ban_override_reason: str | None = None,
    model_ban_override_event_id: str | None = None,
) -> tuple[bool, dict[str, Any]]:
    """POST ``/api/v1/cursor/dispatch``; return structured ``(ok, detail)``.

    When ``dispatch_id`` is supplied (prepared-handle path), reuse it so
    retries share the ledger idempotency key. Legacy/unprepared callers
    still mint ``{request_id}-{uuid8}``.

    ``nest_under`` parks the named parent write-lease holder so this child can
    admit under limit=1 (PARK-RESTORE-DUAL).
    """
    effective_dispatch_id = dispatch_id or f"{request_id}-{uuid.uuid4().hex[:8]}"
    payload: dict[str, object] = {
        "thread_id": thread_id,
        "model": model,
        "packet_path": packet_path,
        "dispatch_id": effective_dispatch_id,
        "request_id": request_id,
        "execution_id": execution_id,
        "handoff_contract": handoff_contract,
        "prompt_preamble": prompt_preamble,
    }
    if caller_agent is not None:
        payload["caller_agent"] = caller_agent
    if model_knobs:
        payload["model_knobs"] = model_knobs
    if read_only is not None:
        payload["read_only"] = read_only
    if close_contract != "auto":
        payload["close_contract"] = close_contract
    if nest_under:
        payload["nest_under"] = nest_under
    if lane:
        payload["lane"] = lane
    if workspace:
        payload["workspace"] = workspace
    if refuse_if_lease_held:
        payload["refuse_if_lease_held"] = True
    if hop_from is not None and hop_seq is not None and hop_reason is not None:
        payload["hop_from"] = hop_from
        payload["hop_seq"] = hop_seq
        payload["hop_reason"] = hop_reason
    if resume_of:
        payload["resume_of"] = resume_of
    if caller_dispatch_id:
        payload["caller_dispatch_id"] = caller_dispatch_id
    if continuity_root_thread_id:
        payload["continuity_root_thread_id"] = continuity_root_thread_id
    if skills:
        payload["skills"] = list(skills)
    if work_key:
        payload["work_key"] = work_key
    if source_ref:
        payload["source_ref"] = source_ref
    if force:
        payload["force"] = True
    if force_reason:
        payload["force_reason"] = force_reason
    if hop_park_release:
        payload["hop_park_release"] = True
    if claim_id:
        payload["claim_id"] = claim_id
    if impresario_envelope:
        payload["generation_options"] = {"impresario": impresario_envelope}
    if caller_transcript_id:
        payload["caller_transcript_id"] = caller_transcript_id
    if wake_lane:
        payload["wake_lane"] = wake_lane
    if parent_dispatch_thread_id:
        payload["parent_dispatch_thread_id"] = parent_dispatch_thread_id
    if ban_override:
        payload["ban_override"] = True
    if ban_override_reason:
        payload["ban_override_reason"] = ban_override_reason
    if model_ban_override_event_id:
        payload["model_ban_override_event_id"] = model_ban_override_event_id
    # bus_lifecycle stays on the bus thread (append_bus_lifecycle_tags).
    # Running GIW extra=forbid rejects the field until that process reloads
    # models/cursor_api.py (422 extra_forbidden — 11834 play hop 2853894a).
    try:
        async with make_async_client(
            worker_base_url(), timeout=_WORKER_TIMEOUT
        ) as client:
            resp = await client.post("/api/v1/cursor/dispatch", json=payload)
    except httpx.HTTPError as exc:
        logger.warning(
            "cursor-sdk worker unreachable: request_id=%s thread=%s err=%s",
            request_id,
            thread_id,
            exc,
        )
        return False, _transport_failure_detail(
            dispatch_id=effective_dispatch_id, exc=exc
        )
    if resp.status_code in (200, 202):
        logger.info(
            "cursor-sdk worker admit: request_id=%s status=%s body=%s",
            request_id,
            resp.status_code,
            resp.text[:300],
        )
        detail = _parse_worker_success(resp)
        detail.setdefault("dispatch_id", effective_dispatch_id)
        return True, detail
    logger.warning(
        "cursor-sdk worker rejected dispatch: request_id=%s status=%s body=%s",
        request_id,
        resp.status_code,
        resp.text[:200],
    )
    return False, _parse_worker_error(resp, dispatch_id=effective_dispatch_id)


async def dispatch_cursor_sdk_worker_message(
    *,
    request_id: str,
    thread_id: str,
    model: str,
    message: str,
    execution_id: str,
    handoff_contract: str,
    caller_agent: str | None = None,
    model_knobs: dict[str, str] | None = None,
    read_only: bool | None = None,
    dispatch_id: str | None = None,
    nest_under: str | None = None,
    lane: Literal["A", "B"] | None = None,
    workspace: str | None = None,
    refuse_if_lease_held: bool = False,
    hop_from: str | None = None,
    hop_seq: int | None = None,
    hop_reason: str | None = None,
    resume_of: str | None = None,
    caller_dispatch_id: str | None = None,
    continuity_root_thread_id: str | None = None,
    skills: tuple[str, ...] | list[str] | None = None,
    work_key: str | None = None,
    source_ref: str | None = None,
    force: bool = False,
    force_reason: str | None = None,
    hop_park_release: bool = False,
    claim_id: str | None = None,
    impresario_envelope: dict[str, Any] | None = None,
    caller_transcript_id: str | None = None,
    bus_lifecycle: Literal["persistent", "ephemeral"] | None = None,
    wake_lane: str | None = None,
    parent_dispatch_thread_id: str | None = None,
    ban_override: bool = False,
    ban_override_reason: str | None = None,
    model_ban_override_event_id: str | None = None,
) -> tuple[bool, dict[str, Any]]:
    """POST ``/api/v1/cursor/dispatch`` with ``message`` (prompt= path)."""
    effective_dispatch_id = dispatch_id or f"{request_id}-{uuid.uuid4().hex[:8]}"
    payload = {
        "thread_id": thread_id,
        "model": model,
        "message": message,
        "dispatch_id": effective_dispatch_id,
        "request_id": request_id,
        "execution_id": execution_id,
        "handoff_contract": handoff_contract,
    }
    if caller_agent is not None:
        payload["caller_agent"] = caller_agent
    if model_knobs:
        payload["model_knobs"] = model_knobs
    if read_only is not None:
        payload["read_only"] = read_only
    if nest_under:
        payload["nest_under"] = nest_under
    if lane:
        payload["lane"] = lane
    if workspace:
        payload["workspace"] = workspace
    if refuse_if_lease_held:
        payload["refuse_if_lease_held"] = True
    if hop_from is not None and hop_seq is not None and hop_reason is not None:
        payload["hop_from"] = hop_from
        payload["hop_seq"] = hop_seq
        payload["hop_reason"] = hop_reason
    if resume_of:
        payload["resume_of"] = resume_of
    if caller_dispatch_id:
        payload["caller_dispatch_id"] = caller_dispatch_id
    if continuity_root_thread_id:
        payload["continuity_root_thread_id"] = continuity_root_thread_id
    if skills:
        payload["skills"] = list(skills)
    if work_key:
        payload["work_key"] = work_key
    if source_ref:
        payload["source_ref"] = source_ref
    if force:
        payload["force"] = True
    if force_reason:
        payload["force_reason"] = force_reason
    if hop_park_release:
        payload["hop_park_release"] = True
    if claim_id:
        payload["claim_id"] = claim_id
    if impresario_envelope:
        payload["generation_options"] = {"impresario": impresario_envelope}
    if caller_transcript_id:
        payload["caller_transcript_id"] = caller_transcript_id
    if wake_lane:
        payload["wake_lane"] = wake_lane
    if parent_dispatch_thread_id:
        payload["parent_dispatch_thread_id"] = parent_dispatch_thread_id
    if ban_override:
        payload["ban_override"] = True
    if ban_override_reason:
        payload["ban_override_reason"] = ban_override_reason
    if model_ban_override_event_id:
        payload["model_ban_override_event_id"] = model_ban_override_event_id
    try:
        async with make_async_client(
            worker_base_url(), timeout=_WORKER_TIMEOUT
        ) as client:
            resp = await client.post("/api/v1/cursor/dispatch", json=payload)
    except httpx.HTTPError as exc:
        logger.warning(
            "cursor-sdk worker unreachable (message): request_id=%s err=%s",
            request_id,
            exc,
        )
        return False, _transport_failure_detail(
            dispatch_id=effective_dispatch_id, exc=exc
        )
    if resp.status_code in (200, 202):
        detail = _parse_worker_success(resp)
        detail.setdefault("dispatch_id", effective_dispatch_id)
        return True, detail
    return False, _parse_worker_error(resp, dispatch_id=effective_dispatch_id)


def _emit_refusal_turn_unposted(
    *,
    thread_id: str,
    dispatch_id: str | None,
    reason: str,
) -> None:
    from .cursor_sdk_generate_signals import emit_sdk_refusal_turn_unposted

    emit_sdk_refusal_turn_unposted(
        thread_id=thread_id,
        dispatch_id=dispatch_id,
        reason=reason,
    )


async def post_worker_failure_turn(
    *,
    thread_id: str,
    request_id: str,
    to_agent: str = "cursor-sdk",
    execution_id: str | None = None,
    dispatch_id: str | None = None,
    worker_detail: dict[str, Any] | None = None,
    supersedes_turn: int | None = None,
) -> None:
    """Best-effort failure turn when worker dispatch does not admit."""
    token = os.getenv("AGENT_BUS_TOKEN", "").strip()
    allow_unset = os.getenv("ALLOW_UNSET_AGENT_BUS_TOKEN", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )
    detail = worker_detail or {}
    disp_part = str(dispatch_id or detail.get("dispatch_id") or "unknown")
    if not token and not allow_unset:
        logger.warning(
            "cursor-sdk refusal turn not posted (no bus token): "
            "thread=%s dispatch_id=%s",
            thread_id,
            disp_part,
        )
        _emit_refusal_turn_unposted(
            thread_id=thread_id,
            dispatch_id=disp_part if disp_part != "unknown" else None,
            reason="agent_bus_token_unset",
        )
        return
    code = str(detail.get("code") or "CURSOR_WORKER_DISPATCH_FAILED")
    message = str(detail.get("message") or "worker dispatch failed")
    exec_part = execution_id or "unknown"
    data = detail.get("data")
    retry_after_s = detail.get("retry_after_s")
    if retry_after_s is None and isinstance(data, dict):
        retry_after_s = data.get("retry_after_s")
    if str(code) == "GIT_WORKER_DRAINING":
        retry_s = retry_after_s if retry_after_s is not None else "?"
        subject = (
            f"REFUSED|queued=false|code=GIT_WORKER_DRAINING|retry_after_s={retry_s}|"
            f"execution_id={exec_part}|dispatch_id={disp_part}"
        )
        body = (
            "Refused, not queued. Nothing will run for this execution_id/dispatch_id. "
            f"Safe to resubmit after {retry_s}s."
        )
    else:
        queued_false = "|queued=false" if detail.get("queued") is not True else ""
        subject = (
            f"FAILED{queued_false}|execution_id={exec_part}|dispatch_id={disp_part}|"
            f"code={code}|{message}"
        )
        body = (
            f"Cursor-sdk worker dispatch failed ({request_id}): {code} — {message}"
        )
    payload: dict[str, Any] = {
        "thread": thread_id,
        "from": "dispatch",
        "to": to_agent,
        "subject": subject,
        "body": body,
        "status": "open",
        "after_turn": 0,
    }
    if supersedes_turn is not None and int(supersedes_turn) > 0:
        payload["supersedes_turn"] = int(supersedes_turn)
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        async with make_async_client(DEFAULT_AGENT_BUS_URL, timeout=10.0) as client:
            resp = await client.post("/turns", json=payload, headers=headers)
        if resp.status_code not in (200, 201, 202, 204):
            logger.warning(
                "cursor-sdk failure turn bus non-success: thread=%s dispatch_id=%s "
                "status=%s body=%s",
                thread_id,
                disp_part,
                resp.status_code,
                getattr(resp, "text", "")[:200],
            )
            _emit_refusal_turn_unposted(
                thread_id=thread_id,
                dispatch_id=disp_part if disp_part != "unknown" else None,
                reason=f"bus_http_{resp.status_code}",
            )
    except Exception as exc:
        logger.warning(
            "cursor-sdk failure turn not posted: thread=%s dispatch_id=%s err=%s",
            thread_id,
            disp_part,
            exc,
        )
        _emit_refusal_turn_unposted(
            thread_id=thread_id,
            dispatch_id=disp_part if disp_part != "unknown" else None,
            reason=str(exc)[:200],
        )
