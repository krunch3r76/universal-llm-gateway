"""Fleet service registry for OpenAPI → MCP codegen (N-surface capable)."""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from transport_utils import (
    DEFAULT_AGENT_BUS_URL,
    DEFAULT_JOBS_URL,
    DEFAULT_RAG_URL,
    DEFAULT_STARGATE_URL,
)


@dataclass(frozen=True, slots=True)
class ServiceDescriptor:
    """One HTTP service that may publish MCP-bound OpenAPI operations."""

    name: str
    facade_tools: frozenset[str]
    """MCP catalog tool name(s) this service exposes — one for megatool facades, several for multi-tool services."""
    load_openapi: Callable[[], dict[str, Any]]
    """Return a live or app-derived OpenAPI 3 document."""

    seed_bindings: Callable[[], dict[str, tuple[str, str]]] | None = None
    """Optional migration seed: op → (METHOD, path). Empty when routes are native."""
    base_url: str = ""
    """Origin the http_v1 handler calls. Empty for services that are not pipeline leaves."""
    auth_env: str | None = None
    """Env var holding the bearer token. None means the call sends no Authorization."""
    openapi_path: str = "/openapi.json"
    """Path of the in-process OpenAPI document. Allowlist reads do not GET it."""


def _load_cortex_openapi() -> dict[str, Any]:
    from cortex_store.main import create_app

    return create_app().openapi()


def _load_agent_bus_openapi() -> dict[str, Any]:
    from agent_bus_store.server import create_app

    return create_app().openapi()


def _load_rag_openapi() -> dict[str, Any]:
    import sys
    from pathlib import Path

    repo = Path(__file__).resolve().parents[2]
    repo_str = str(repo)
    if repo_str not in sys.path:
        sys.path.insert(0, repo_str)

    from services.rag.rag_service.main import app

    return app.openapi()


def _load_jobs_openapi() -> dict[str, Any]:
    from jobs.server import create_app

    return create_app().openapi()


def _load_web_fetcher_openapi() -> dict[str, Any]:
    from web_fetcher.app import create_app

    return create_app().openapi()


def _load_giw_openapi() -> dict[str, Any]:
    from services.git_integration_worker.app import create_app

    return create_app().openapi()


def _load_stargate_openapi() -> dict[str, Any]:
    from openapi_mcp.stargate._route_map import load_committed_openapi

    return load_committed_openapi()


def default_registry() -> tuple[ServiceDescriptor, ...]:
    """Built-in descriptors — cortex is natively stamped; agent-bus is dry-run-ready."""
    return (
        ServiceDescriptor(
            name="cortex",
            facade_tools=frozenset({"cortex"}),
            load_openapi=_load_cortex_openapi,
            seed_bindings=None,
        ),
        ServiceDescriptor(
            name="agent-bus",
            facade_tools=frozenset({"agent_bus"}),
            load_openapi=_load_agent_bus_openapi,
            seed_bindings=None,
            base_url=DEFAULT_AGENT_BUS_URL,
            auth_env="AGENT_BUS_TOKEN",
            openapi_path="/openapi.json",
        ),
        ServiceDescriptor(
            name="rag",
            facade_tools=frozenset({"rag"}),
            load_openapi=_load_rag_openapi,
            seed_bindings=None,
            base_url=DEFAULT_RAG_URL,
            auth_env=None,
            openapi_path="/openapi.json",
        ),
        ServiceDescriptor(
            name="jobs",
            facade_tools=frozenset({"jobs"}),
            load_openapi=_load_jobs_openapi,
            seed_bindings=None,
            base_url=DEFAULT_JOBS_URL,
            auth_env="JOBS_TOKEN",
            openapi_path="/api/v1/jobs/openapi.json",
        ),
        ServiceDescriptor(
            name="web_fetcher",
            facade_tools=frozenset({"web_fetcher"}),
            load_openapi=_load_web_fetcher_openapi,
            seed_bindings=None,
            base_url=os.environ.get("WEB_FETCHER_URL", "").strip(),
            auth_env=None,
            openapi_path="/openapi.json",
        ),
        ServiceDescriptor(
            name="giw",
            facade_tools=frozenset(
                {
                    "git_integrate",
                    "git_land",
                    "git_commit",
                    "git_status",
                    "git_diff",
                    "trigger",
                }
            ),
            load_openapi=_load_giw_openapi,
            seed_bindings=None,
        ),
        ServiceDescriptor(
            name="stargate",
            facade_tools=frozenset({"pipeline"}),
            load_openapi=_load_stargate_openapi,
            seed_bindings=None,
            base_url=DEFAULT_STARGATE_URL,
            auth_env="STARGATE_API_KEY",
            openapi_path="/openapi.json",
        ),
    )
