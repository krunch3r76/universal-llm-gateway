"""Served-op derivation for Stargate capabilities routes stamped for pipeline."""

from __future__ import annotations

from collections.abc import Mapping

from openapi_mcp.binding import TypedRoute, extract_typed_routes


def router_only_openapi() -> dict:
    """OpenAPI document for capabilities router only (matches commit snapshot source)."""
    import sys
    from pathlib import Path

    from fastapi import FastAPI

    repo = Path(__file__).resolve().parents[3]
    stargate = repo / "services" / "universal-stargate"
    for entry in (str(repo), str(repo / "libs"), str(stargate)):
        if entry not in sys.path:
            sys.path.insert(0, entry)

    from systems.proxy.routers.api.capabilities import router

    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    return app.openapi()


def typed_routes_from_openapi(openapi_schema: Mapping) -> dict[str, TypedRoute]:
    """Derive served bindings from native ``x-mcp`` stamps in the document."""
    return extract_typed_routes(openapi_schema)


def load_committed_openapi() -> dict:
    """Read the pinned Stargate snapshot used on MCP hot paths."""
    import json
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[3]
        / "config"
        / "mcp"
        / "generated"
        / "stargate.openapi.json"
    )
    return json.loads(path.read_text(encoding="utf-8"))