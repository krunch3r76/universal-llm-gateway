"""Build-time OpenAPI → MCP adapter manifest generation for Stargate pipeline ops.

Thin pipeline-facade wrapper over ``openapi_mcp.codegen``. Called by
``scripts/openapi_mcp_codegen.py`` (``--write``/``--check`` for ``--service stargate``)
and ``libs/openapi_mcp/commit_snapshot.py`` for the pre-commit drift gate.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from openapi_mcp.codegen import (
    AdapterManifest,
    ManifestCheckResult,
    build_adapter_manifest,
    check_manifest,
    render_generated_module,
)

from ._route_map import typed_routes_from_openapi

_GENERATED = Path(__file__).resolve().parent / "generated_adapter_manifest.py"
_FACADE = "pipeline"


def _served_ops_from_schema(openapi_schema: dict[str, Any]) -> dict[str, dict[str, str]]:
    routes = typed_routes_from_openapi(openapi_schema)
    served: dict[str, dict[str, str]] = {}
    for op, route in sorted(routes.items()):
        served[op] = {
            "method": route.method,
            "path": route.path,
            "operation_id": route.operation_id,
        }
    return served


def generate_adapter_manifest(openapi_schema: dict[str, Any]) -> AdapterManifest:
    """Build pipeline-facade manifest from ``x-mcp``-bound routes in the snapshot."""
    return build_adapter_manifest(
        openapi_schema,
        _served_ops_from_schema(openapi_schema),
        facade_tool=_FACADE,
    )


def write_generated_module(
    manifest: AdapterManifest,
    *,
    target: Path | None = None,
) -> Path:
    path = target or _GENERATED
    path.write_text(render_generated_module(manifest), encoding="utf-8")
    return path


def dry_run_generate(openapi_schema: dict[str, Any]) -> AdapterManifest:
    return generate_adapter_manifest(openapi_schema)


def check_generated_module_detailed(
    openapi_schema: dict[str, Any],
) -> ManifestCheckResult:
    live = generate_adapter_manifest(openapi_schema)
    return check_manifest(live, manifest_path=_GENERATED)


def check_generated_module(openapi_schema: dict[str, Any]) -> bool:
    return check_generated_module_detailed(openapi_schema).ok