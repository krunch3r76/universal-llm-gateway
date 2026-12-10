"""Parse capability job handles and serve read adapters (jobs journal on S2)."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

import httpx
from deploy_identity.mcp_health_probe_url import resolve_mcp_public_origin
from fastapi import Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from transport_utils import DEFAULT_JOBS_URL, make_async_client
from universal_logging import get_logger

from ...dependencies import get_auth_dependency, get_proxy
from ...stargate_core import StargateProxy
from .capability_vocabulary import bearer_for
from .pipelines_dispatch import _error_response

logger = get_logger(__name__)

_RAG_SEARCH_ID_RE = re.compile(r"^rs-[0-9a-f]{8}-[0-9a-f]{12}$")
_RAG_LEGACY_SEARCH_ID_RE = re.compile(r"^rs-[0-9a-f]{12}$")
_JOBS_RUN_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_EXECUTION_ID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)

HandleKind = Literal["rag", "jobs", "pipeline_async", "team_dispatch"]
HandleState = Literal["running", "done", "failed", "idle", "unknown", "lost"]

_JOBS_RELAY_TIMEOUT = 60.0
_RAG_RELAY_TIMEOUT = 5.0
_RAG_SOURCE = "mcp.rag.search"
_NATIVE_RAG_STATUSES = frozenset(
    {"in_flight", "ok", "error", "timeout", "invalid", "evicted", "unknown"}
)


class _RagSearchTicketBody(BaseModel):
    search_id: str
    status: str
_JOBS_F3_MAP: dict[str, HandleState] = {
    "admitted": "running",
    "running": "running",
    "cancelling": "running",
    "completed": "done",
    "failed": "failed",
    "cancelled": "failed",
    "lost": "lost",
}


@dataclass(frozen=True, slots=True)
class ParsedHandle:
    """Opaque handle segment after successful parse."""

    handle: str
    kind: HandleKind


def parse_job_handle(handle: str) -> ParsedHandle | None:
    """Classify a path handle segment; first matching grammar wins."""
    if _RAG_SEARCH_ID_RE.fullmatch(handle):
        return ParsedHandle(handle=handle, kind="rag")
    if _RAG_LEGACY_SEARCH_ID_RE.fullmatch(handle):
        return ParsedHandle(handle=handle, kind="rag")
    if _JOBS_RUN_ID_RE.fullmatch(handle):
        return ParsedHandle(handle=handle, kind="jobs")
    if _EXECUTION_ID_RE.fullmatch(handle):
        return ParsedHandle(handle=handle, kind="pipeline_async")
    return None


def map_jobs_native_status(
    native_status: object,
) -> tuple[HandleState, str | None, str | None]:
    """Map satellite journal ``status`` to F3 ``state`` and optional §1.1 reason."""
    if not isinstance(native_status, str):
        return "unknown", None, "unmapped_native_state"
    mapped = _JOBS_F3_MAP.get(native_status)
    if mapped is None:
        return "unknown", native_status, "unmapped_native_state"
    return mapped, native_status, None


class SourceConsultedRow(BaseModel):
    """One store observation listed on multi-store handle reads."""

    source: str
    status: str | None = None
    state: HandleState = "unknown"
    as_of: str
    reason: str | None = None


class JobHandleReadResponse(BaseModel):
    """Handle read envelope; jobs kind is journal-backed on S2."""

    handle: str
    kind: HandleKind
    state: HandleState = "unknown"
    status: str | None = None
    source: str | None = None
    as_of: str
    reason: str | None = Field(
        default=None,
        description=(
            "Null with state unknown means no adapter is wired for this kind; "
            "adapters must set a non-null §1.1 reason on any unknown they emit."
        ),
    )
    sources_consulted: list[SourceConsultedRow] = Field(default_factory=list)


def job_handle_read_response(handle: str, kind: HandleKind) -> JobHandleReadResponse:
    """Build the canonical S1 success body (handler-time as_of, no store reads)."""
    return JobHandleReadResponse(
        handle=handle,
        kind=kind,
        as_of=datetime.now(UTC).isoformat(),
    )


def _handler_as_of() -> str:
    return datetime.now(UTC).isoformat()


def _jobs_unknown(
    handle: str,
    *,
    reason: str,
    status: str | None = None,
    as_of: str | None = None,
) -> JobHandleReadResponse:
    return JobHandleReadResponse(
        handle=handle,
        kind="jobs",
        state="unknown",
        status=status,
        source="jobs.journal",
        as_of=as_of or _handler_as_of(),
        reason=reason,
        sources_consulted=[],
    )


async def _jobs_run_get(run_id: str, token: str) -> httpx.Response:
    client = make_async_client(DEFAULT_JOBS_URL, timeout=_JOBS_RELAY_TIMEOUT)
    try:
        request = client.build_request(
            "GET",
            f"/api/v1/jobs/runs/{run_id}",
            headers={
                "Authorization": f"Bearer {token}",
                "X-ULG-Surface": "code",
            },
        )
        return await client.send(request)
    finally:
        await client.aclose()


def _rag_store_unreachable(handle: str) -> JobHandleReadResponse:
    return JobHandleReadResponse(
        handle=handle,
        kind="rag",
        state="unknown",
        status=None,
        source=_RAG_SOURCE,
        as_of=_handler_as_of(),
        reason="rag_store_unreachable",
        sources_consulted=[],
    )


def _map_rag_native_status(
    native: str,
) -> tuple[HandleState, str | None, str | None] | None:
    if native == "in_flight":
        return "running", "in_flight", None
    if native == "ok":
        return "done", "ok", None
    if native == "error":
        return "failed", "error", None
    if native == "timeout":
        return "unknown", "timeout", "timeout"
    if native == "invalid":
        return "unknown", "invalid", "invalid"
    if native == "evicted":
        return "unknown", "evicted", "evicted"
    if native == "unknown":
        return "unknown", "unknown", "unknown"
    return None


async def read_rag_handle(handle: str) -> JobHandleReadResponse:
    """Relay rag handles to the MCP in-process search ticket registry."""
    token = os.environ.get("MCP_AUTH_TOKEN", "").strip()
    base = resolve_mcp_public_origin()
    if not token or base is None:
        return _rag_store_unreachable(handle)

    try:
        client = make_async_client(base, timeout=_RAG_RELAY_TIMEOUT)
        try:
            request = client.build_request(
                "GET",
                f"/internal/v1/rag/search-tickets/{handle}",
                headers={"Authorization": f"Bearer {token}"},
            )
            upstream = await client.send(request)
        finally:
            await client.aclose()
    except httpx.HTTPError as exc:
        logger.warning("rag handle read transport failure: %s", type(exc).__name__)
        return _rag_store_unreachable(handle)

    if upstream.status_code != 200:
        logger.warning("rag handle read upstream status: %s", upstream.status_code)
        return _rag_store_unreachable(handle)

    try:
        payload = upstream.json()
    except Exception:
        return _rag_store_unreachable(handle)

    try:
        ticket = _RagSearchTicketBody.model_validate(payload)
    except Exception:
        return _rag_store_unreachable(handle)

    if ticket.search_id != handle:
        return _rag_store_unreachable(handle)

    if ticket.status not in _NATIVE_RAG_STATUSES:
        return _rag_store_unreachable(handle)

    mapped = _map_rag_native_status(ticket.status)
    if mapped is None:
        return _rag_store_unreachable(handle)
    state, status_echo, reason = mapped
    return JobHandleReadResponse(
        handle=handle,
        kind="rag",
        state=state,
        status=status_echo,
        source=_RAG_SOURCE,
        as_of=_handler_as_of(),
        reason=reason,
        sources_consulted=[],
    )


async def _read_jobs_handle(handle: str) -> JobHandleReadResponse:
    token = bearer_for("JOBS_TOKEN")
    if token is None:
        return _jobs_unknown(handle, reason="jobs_satellite_unreachable")

    try:
        upstream = await _jobs_run_get(handle, token)
    except httpx.HTTPError as exc:
        logger.warning("jobs handle read transport failure: %s", type(exc).__name__)
        return _jobs_unknown(handle, reason="jobs_satellite_unreachable")

    if upstream.status_code == 404:
        try:
            payload = upstream.json()
        except Exception:
            payload = None
        if isinstance(payload, dict) and payload.get("code") == "run_not_found":
            return _jobs_unknown(handle, reason="run_not_found")
        logger.warning("jobs handle read upstream status: %s", upstream.status_code)
        return _jobs_unknown(handle, reason="jobs_satellite_unreachable")

    if upstream.status_code != 200:
        logger.warning("jobs handle read upstream status: %s", upstream.status_code)
        return _jobs_unknown(handle, reason="jobs_satellite_unreachable")

    try:
        body = upstream.json()
    except Exception:
        logger.warning("jobs handle read upstream status: %s", upstream.status_code)
        return _jobs_unknown(handle, reason="jobs_satellite_unreachable")

    if not isinstance(body, dict):
        return _jobs_unknown(handle, reason="jobs_satellite_unreachable")

    native_status = body.get("status")
    state, status_echo, reason = map_jobs_native_status(native_status)
    as_of = body.get("as_of")
    if not isinstance(as_of, str):
        updated = body.get("updated_at")
        as_of = updated if isinstance(updated, str) else _handler_as_of()

    source = body.get("source")
    if source != "jobs.journal":
        source = "jobs.journal"

    return JobHandleReadResponse(
        handle=handle,
        kind="jobs",
        state=state,
        status=status_echo,
        source=source,
        as_of=as_of,
        reason=reason,
        sources_consulted=[],
    )


def _proxy(request: Request) -> StargateProxy | None:
    override = request.app.dependency_overrides.get(get_proxy)
    if override is not None:
        return override()
    try:
        return get_proxy()
    except RuntimeError:
        return None


async def read_job_handle(
    request: Request,
    handle: str,
    _user: dict[str, object] = Depends(get_auth_dependency),
) -> JobHandleReadResponse | JSONResponse:
    """GET /capabilities/handles/{handle} — parse, jobs relay, stub, or reject."""
    parsed = parse_job_handle(handle)
    if parsed is None:
        return _error_response(
            422,
            "handle_invalid",
            f"Handle '{handle}' is not a recognized job handle form.",
        )
    if parsed.kind == "jobs":
        return await _read_jobs_handle(parsed.handle)
    if parsed.kind == "pipeline_async":
        from .job_handle_execution import read_pipeline_async_handle

        return await read_pipeline_async_handle(parsed.handle, _proxy(request))
    if parsed.kind == "rag":
        try:
            return await read_rag_handle(parsed.handle)
        except Exception as exc:
            logger.warning("rag handle read failed: %s", type(exc).__name__)
            return _rag_store_unreachable(parsed.handle)
    return job_handle_read_response(parsed.handle, parsed.kind)
