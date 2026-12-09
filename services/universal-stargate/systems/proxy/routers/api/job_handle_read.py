"""Parse capability job handles and serve the S1 read stub."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from fastapi import Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ...dependencies import get_auth_dependency
from .pipelines_dispatch import _error_response

_RAG_SEARCH_ID_RE = re.compile(r"^rs-[0-9a-f]{8}-[0-9a-f]{12}$")
_RAG_LEGACY_SEARCH_ID_RE = re.compile(r"^rs-[0-9a-f]{12}$")
_JOBS_RUN_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_EXECUTION_ID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)

HandleKind = Literal["rag", "jobs", "pipeline_async"]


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


class JobHandleReadResponse(BaseModel):
    """S1 stub envelope before kind-specific adapters are wired."""

    handle: str
    kind: HandleKind
    state: Literal["unknown"] = "unknown"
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
    sources_consulted: list[str] = Field(default_factory=list)


def job_handle_read_response(handle: str, kind: HandleKind) -> JobHandleReadResponse:
    """Build the canonical S1 success body (handler-time as_of, no store reads)."""
    return JobHandleReadResponse(
        handle=handle,
        kind=kind,
        as_of=datetime.now(UTC).isoformat(),
    )


async def read_job_handle(
    handle: str,
    _user: dict[str, object] = Depends(get_auth_dependency),
) -> JobHandleReadResponse | JSONResponse:
    """GET /capabilities/handles/{handle} — parse, stub, or reject."""
    parsed = parse_job_handle(handle)
    if parsed is None:
        return _error_response(
            422,
            "handle_invalid",
            f"Handle '{handle}' is not a recognized job handle form.",
        )
    return job_handle_read_response(parsed.handle, parsed.kind)
