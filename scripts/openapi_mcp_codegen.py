#!/usr/bin/env python3
"""Build-time OpenAPI → MCP adapter codegen entry (OMDR + W0 generalize)."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

_REPO = Path(__file__).resolve().parents[1]
_STARGATE = _REPO / "services" / "universal-stargate"
for _path in (
    _REPO,
    _REPO / "libs",
    _REPO / "services" / "mcp-server",
    _STARGATE,
):
    _path_str = str(_path)
    if _path.is_dir() and _path_str not in sys.path:
        sys.path.insert(0, _path_str)

from agent_bus_store.openapi_mcp import codegen as agent_bus_codegen  # noqa: E402
from cortex_store.openapi_mcp import codegen as cortex_codegen  # noqa: E402
from cortex_store.openapi_mcp.census import (  # noqa: E402
    build_four_bucket_census,
    render_census_markdown,
)
from openapi_mcp.binding import extract_typed_routes, inject_x_mcp  # noqa: E402
from openapi_mcp.codegen import ManifestCheckResult  # noqa: E402
from openapi_mcp.registry import default_registry  # noqa: E402
from openapi_mcp.stargate import codegen as stargate_codegen  # noqa: E402
from openapi_mcp.tier_m_coverage import check_tier_m_manifest_coverage  # noqa: E402

from services.git_integration_worker.openapi_mcp import (  # noqa: E402
    codegen as giw_codegen,
)
from services.rag.openapi_mcp import codegen as rag_codegen  # noqa: E402

_GENERATED_OPENAPI = _REPO / "config" / "mcp" / "generated" / "cortex.openapi.json"
_GENERATED_STARGATE_OPENAPI = (
    _REPO / "config" / "mcp" / "generated" / "stargate.openapi.json"
)
_SERVICE_CHOICES = ("cortex", "agent-bus", "rag", "giw", "jobs", "stargate", "all")

_SERVICE_PREFIXES: dict[str, tuple[str, ...]] = {
    "cortex": ("libs/cortex_store/",),
    "agent-bus": ("libs/agent_bus_store/",),
    "rag": ("services/rag/",),
    "giw": ("services/git_integration_worker/",),
    "jobs": ("libs/jobs/",),
    "stargate": (
        "libs/openapi_mcp/stargate/",
        "services/universal-stargate/systems/proxy/routers/api/capabilities.py",
        "services/universal-stargate/systems/proxy/routers/api/job_handle_read.py",
    ),
}
_OPENAPI_TOUCH_MARKERS = ("/routes/", "/routers/", "/openapi_mcp/", "/main.py", "/server.py")


def _load_service_schema(service: str) -> dict[str, Any]:
    if service == "cortex":
        from cortex_store.main import create_app

        return create_app().openapi()
    if service == "agent-bus":
        from agent_bus_store.server import create_app

        return create_app().openapi()
    if service == "rag":
        from services.rag.rag_service.main import app

        return app.openapi()
    if service == "giw":
        from services.git_integration_worker.app import create_app

        return create_app().openapi()
    if service == "jobs":
        from jobs.server import create_app

        return create_app().openapi()
    if service == "stargate":
        from openapi_mcp.stargate._route_map import router_only_openapi

        return router_only_openapi()
    raise ValueError(f"unknown service {service!r}")


def _stargate_committed_live_x_mcp_drift(
    committed: dict[str, Any], live: dict[str, Any]
) -> tuple[str, ...]:
    """Fatal messages when x-mcp-bound routes differ between snapshot and live."""

    def _by_path(schema: dict[str, Any]) -> dict[tuple[str, str], tuple[str, str]]:
        routes = extract_typed_routes(schema)
        return {
            (route.method, route.path): (route.operation_id, op)
            for op, route in routes.items()
        }

    committed_map = _by_path(committed)
    live_map = _by_path(live)
    fatals: list[str] = []
    for key in sorted(set(committed_map) | set(live_map)):
        if committed_map.get(key) == live_map.get(key):
            continue
        method, path = key
        fatals.append(
            f"committed stargate.openapi.json vs live router x-mcp drift "
            f"{method} {path}: committed={committed_map.get(key)!r} "
            f"live={live_map.get(key)!r}"
        )
    return tuple(fatals)


def _check_service_detailed(service: str) -> ManifestCheckResult:
    schema = _load_service_schema(service)
    if service == "cortex":
        return cortex_codegen.check_generated_module_detailed(schema)
    if service == "agent-bus":
        return agent_bus_codegen.check_generated_module_detailed(schema)
    if service == "rag":
        return rag_codegen.check_generated_module_detailed(schema)
    if service == "giw":
        return giw_codegen.check_generated_module_detailed(schema)
    if service == "stargate":
        r = stargate_codegen.check_generated_module_detailed(schema)
        from openapi_mcp.stargate._route_map import load_committed_openapi

        drift = _stargate_committed_live_x_mcp_drift(
            load_committed_openapi(), schema
        )
        if drift:
            return ManifestCheckResult(
                fatal_messages=drift + r.fatal_messages,
                warning_messages=r.warning_messages,
            )
        return r
    if service == "jobs":
        from jobs.openapi_mcp._route_map import unbound_dispatch_ops

        unbound = unbound_dispatch_ops(schema)
        fatals = tuple(f"unbound {op}" for op in unbound)
        return ManifestCheckResult(fatal_messages=fatals, warning_messages=())
    raise ValueError(f"unknown service {service!r}")


def _write_service(service: str) -> Path:
    schema = _load_service_schema(service)
    if service == "cortex":
        manifest = cortex_codegen.dry_run_generate(schema)
        return cortex_codegen.write_generated_module(manifest)
    if service == "agent-bus":
        manifest = agent_bus_codegen.dry_run_generate(schema)
        return agent_bus_codegen.write_generated_module(manifest)
    if service == "rag":
        manifest = rag_codegen.dry_run_generate(schema)
        return rag_codegen.write_generated_module(manifest)
    if service == "giw":
        manifest = giw_codegen.dry_run_generate(schema)
        return giw_codegen.write_generated_module(manifest)
    if service == "stargate":
        manifest = stargate_codegen.dry_run_generate(schema)
        return stargate_codegen.write_generated_module(manifest)
    raise ValueError(f"unknown service {service!r}")


def _git_staged_paths() -> list[str]:
    out = subprocess.run(
        ["git", "diff", "--cached", "--name-only", "--diff-filter=ACMR"],
        cwd=_REPO,
        capture_output=True,
        text=True,
        check=True,
    )
    return [line for line in out.stdout.splitlines() if line]


def services_touched_by_staged(staged: list[str]) -> set[str]:
    """Map staged paths to openapi services; empty when nothing binding-related."""
    touched: set[str] = set()
    for rel in staged:
        for service, prefixes in _SERVICE_PREFIXES.items():
            if not any(rel.startswith(prefix) for prefix in prefixes):
                continue
            if any(marker in rel for marker in _OPENAPI_TOUCH_MARKERS):
                touched.add(service)
    return touched


def _emit_check_result(service: str, result: ManifestCheckResult) -> None:
    for msg in result.fatal_messages:
        print(f"{service}: {msg}", file=sys.stderr)
    for msg in result.warning_messages:
        print(f"{service}: {msg}", file=sys.stderr)


def _run_check(
    services: list[str],
    *,
    include_served_binding_drift: bool = True,
    from_commit_tree: bool = False,
) -> int:
    exit_code = 0
    if from_commit_tree:
        from openapi_mcp.commit_snapshot import check_services_from_commit_tree

        pairs = check_services_from_commit_tree(services, repo=_REPO)
        for service, result in pairs:
            _emit_check_result(service, result)
            if result.exit_code != 0:
                exit_code = 1
    else:
        for service in services:
            result = _check_service_detailed(service)
            _emit_check_result(service, result)
            if result.exit_code != 0:
                exit_code = 1
    tier_m = check_tier_m_manifest_coverage().check_result
    for msg in tier_m.fatal_messages:
        print(f"tier-m: {msg}", file=sys.stderr)
    for msg in tier_m.warning_messages:
        print(f"tier-m: {msg}", file=sys.stderr)
    if tier_m.exit_code != 0:
        exit_code = 1
    from services.git_integration_worker.relay.propagation_descriptor_drift import (
        check_descriptor_drift,
    )

    drift = check_descriptor_drift()
    for msg in drift.fatal_messages:
        print(f"descriptor-drift: {msg}", file=sys.stderr)
    for msg in drift.warning_messages:
        print(f"descriptor-drift: {msg}", file=sys.stderr)
    if drift.exit_code != 0:
        exit_code = 1
    if include_served_binding_drift:
        from services.git_integration_worker.relay.propagation_served_binding_drift import (
            check_served_binding_drift,
        )

        served = check_served_binding_drift(
            [name for name in services if name not in ("jobs", "stargate")]
        )
        for msg in served.fatal_messages:
            print(f"served-binding-drift: {msg}", file=sys.stderr)
        for msg in served.warning_messages:
            print(f"served-binding-drift: {msg}", file=sys.stderr)
        if served.exit_code != 0:
            exit_code = 1
    return exit_code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="OpenAPI MCP adapter codegen")
    parser.add_argument(
        "--service",
        choices=_SERVICE_CHOICES,
        default=None,
        help="Which HTTP service manifest to read/write/check (default: cortex, or all for --check/--write)",
    )
    parser.add_argument("--write", action="store_true", help="Write generated manifest")
    parser.add_argument(
        "--check", action="store_true", help="Verify manifest matches OpenAPI"
    )
    parser.add_argument(
        "--staged",
        action="store_true",
        help="Pre-commit mode: check only services touched by staged openapi paths",
    )
    parser.add_argument(
        "--repo-only",
        action="store_true",
        help=(
            "Pre-commit: skip served-binding-drift; compare the git index "
            "(resulting commit tree), not the working tree"
        ),
    )
    parser.add_argument(
        "--census",
        action="store_true",
        help="Print four-bucket census markdown to stdout",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run generator without writing (prints served op count)",
    )
    parser.add_argument(
        "--write-openapi",
        action="store_true",
        help=f"Write the served OpenAPI (with native x-mcp) to {_GENERATED_OPENAPI}",
    )
    parser.add_argument(
        "--unbound",
        action="store_true",
        help="List dispatch ops with no x-mcp route stamp and no exemption",
    )
    parser.add_argument(
        "--services",
        action="store_true",
        help="Dry-run every registered service (cortex + agent-bus today)",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    service = args.service
    if service is None:
        service = "all" if args.check or args.write else "cortex"

    if args.census:
        census = build_four_bucket_census()
        print(render_census_markdown(census))
        return 0

    if args.unbound:
        if service == "agent-bus":
            from agent_bus_store.openapi_mcp._route_map import unbound_dispatch_ops

            unbound = unbound_dispatch_ops()
        elif service == "rag":
            from services.rag.openapi_mcp._route_map import unbound_dispatch_ops

            unbound = unbound_dispatch_ops()
        elif service == "giw":
            from services.git_integration_worker.openapi_mcp._route_map import (
                unbound_dispatch_ops,
            )

            unbound = unbound_dispatch_ops()
        elif service == "jobs":
            from jobs.openapi_mcp._route_map import unbound_dispatch_ops

            unbound = unbound_dispatch_ops()
        elif service == "stargate":
            unbound = []
        else:
            from cortex_store.openapi_mcp._route_map import unbound_dispatch_ops

            unbound = unbound_dispatch_ops()
        print(f"unbound ops: {len(unbound)}")
        for op in unbound:
            print(f"  {op}")
        return 0

    if args.services:
        for desc in default_registry():
            schema = desc.load_openapi()
            seed = desc.seed_bindings() if desc.seed_bindings else {}
            if seed:
                primary_tool = sorted(desc.facade_tools)[0]
                schema = inject_x_mcp(schema, dict(seed), tool=primary_tool)
            n = len(extract_typed_routes(schema))
            print(
                f"{desc.name}: paths={len(schema.get('paths') or {})} "
                f"x-mcp-ops={n} facade_tools={','.join(sorted(desc.facade_tools))}"
            )
        return 0

    if args.write_openapi:
        if service == "stargate":
            from openapi_mcp.stargate._route_map import router_only_openapi

            schema = router_only_openapi()
            target = _GENERATED_STARGATE_OPENAPI
        else:
            from cortex_store.main import create_app

            schema = create_app().openapi()
            target = _GENERATED_OPENAPI
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(schema, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        paths = schema.get("paths") or {}
        xm = sum(
            1
            for methods in paths.values()
            if isinstance(methods, dict)
            for spec in methods.values()
            if isinstance(spec, dict) and "x-mcp" in spec
        )
        print(f"wrote {target} paths={len(paths)} x-mcp-ops={xm}")
        return 0

    if args.dry_run:
        if service == "all":
            print("error: --dry-run requires a single --service", file=sys.stderr)
            return 2
        schema = _load_service_schema(service)
        if service == "cortex":
            manifest = cortex_codegen.dry_run_generate(schema)
        elif service == "agent-bus":
            manifest = agent_bus_codegen.dry_run_generate(schema)
        elif service == "rag":
            manifest = rag_codegen.dry_run_generate(schema)
        elif service == "jobs":
            routes = extract_typed_routes(schema)
            print(f"served_ops={len(routes)} sha256=jobs")
            return 0
        elif service == "stargate":
            manifest = stargate_codegen.dry_run_generate(schema)
        else:
            manifest = giw_codegen.dry_run_generate(schema)
        print(
            f"served_ops={len(manifest.served_ops)} "
            f"sha256={manifest.openapi_sha256[:12]}…"
        )
        return 0

    if args.write:
        if service == "jobs":
            print("jobs has no generated adapter module")
            return 0
        if service == "all":
            cortex_path = _write_service("cortex")
            agent_bus_path = _write_service("agent-bus")
            rag_path = _write_service("rag")
            giw_path = _write_service("giw")
            stargate_path = _write_service("stargate")
            print(f"wrote {cortex_path}")
            print(f"wrote {agent_bus_path}")
            print(f"wrote {rag_path}")
            print(f"wrote {giw_path}")
            print(f"wrote {stargate_path}")
            return 0
        path = _write_service(service)
        print(f"wrote {path}")
        return 0

    if args.check:
        fleet_gates = not args.repo_only
        from_commit_tree = args.repo_only
        if args.staged:
            touched = services_touched_by_staged(_git_staged_paths())
            if not touched:
                return 0
            return _run_check(
                sorted(touched),
                include_served_binding_drift=fleet_gates,
                from_commit_tree=from_commit_tree,
            )
        if service == "all":
            return _run_check(
                ["cortex", "agent-bus", "rag", "giw", "jobs", "stargate"],
                include_served_binding_drift=fleet_gates,
                from_commit_tree=from_commit_tree,
            )
        return _run_check(
            [service],
            include_served_binding_drift=fleet_gates,
            from_commit_tree=from_commit_tree,
        )

    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
