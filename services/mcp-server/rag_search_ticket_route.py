"""Read-only HTTP surface for in-process RAG search ticket status (S5)."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict
from starlette.requests import Request
from starlette.responses import JSONResponse

from tools._rag_inflight import snapshot_search_ticket


class SearchTicketSnapshot(BaseModel):
    """Minimal ticket body returned to Stargate (no query, context, or results)."""

    model_config = ConfigDict(extra="forbid")

    search_id: str
    status: str
    error: str | None = None


async def get_search_ticket(request: Request) -> JSONResponse:
    """GET /internal/v1/rag/search-tickets/{search_id} — registry snapshot only."""
    search_id = request.path_params["search_id"]
    raw = snapshot_search_ticket(search_id)
    body = SearchTicketSnapshot.model_validate(raw)
    return JSONResponse(body.model_dump(exclude_none=True))