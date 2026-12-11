"""CI guards for Stargate pipeline-facade OpenAPI MCP adapter."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import pytest

from openapi_mcp.binding import extract_typed_routes
from openapi_mcp.stargate import generated_adapter_manifest
from openapi_mcp.stargate._route_map import router_only_openapi
from openapi_mcp.stargate.codegen import (
    check_generated_module,
    check_generated_module_detailed,
    dry_run_generate,
)

_REPO_ROOT = Path(__file__).resolve().parents[3]
_COMMITTED_OPENAPI = (
    _REPO_ROOT / "config" / "mcp" / "generated" / "stargate.openapi.json"
)


@pytest.mark.offline
def test_read_binding_present() -> None:
    assert "read" in generated_adapter_manifest.SERVED_OPS
    row = generated_adapter_manifest.SERVED_OPS["read"]
    assert row["method"] == "GET"
    assert row["path"] == "/api/v1/capabilities/handles/{handle}"
    assert row["operation_id"] == "job_handle_read"


@pytest.mark.offline
def test_read_in_live_typed_routes() -> None:
    schema = router_only_openapi()
    routes = extract_typed_routes(schema)
    assert routes["read"].operation_id == "job_handle_read"


@pytest.mark.offline
def test_generated_manifest_matches_openapi() -> None:
    schema = router_only_openapi()
    assert check_generated_module(schema) is True


@pytest.mark.offline
def test_committed_snapshot_bindings_match_route() -> None:
    committed = json.loads(_COMMITTED_OPENAPI.read_text(encoding="utf-8"))
    live = router_only_openapi()

    def binding_map(schema: dict) -> dict[str, tuple[str, str, str]]:
        routes = extract_typed_routes(schema)
        return {
            op: (route.method, route.path, route.operation_id)
            for op, route in routes.items()
        }

    assert binding_map(committed) == binding_map(live)


@pytest.mark.offline
def test_manifest_drift_detected(tmp_path: Path) -> None:
    schema = router_only_openapi()
    live = dry_run_generate(schema)
    manifest_path = tmp_path / "generated_adapter_manifest.py"
    from openapi_mcp.codegen import render_generated_module

    broken = deepcopy(live.served_ops)
    del broken["read"]
    broken_manifest = live.__class__(
        openapi_sha256=live.openapi_sha256,
        served_ops=broken,
        non_binding_path_fingerprints=live.non_binding_path_fingerprints,
        facade_tool=live.facade_tool,
    )
    manifest_path.write_text(render_generated_module(broken_manifest), encoding="utf-8")
    with patch(
        "openapi_mcp.stargate.codegen._GENERATED",
        manifest_path,
    ):
        result = check_generated_module_detailed(schema)
    assert result.ok is False
    assert any("read" in msg for msg in result.fatal_messages)


@pytest.mark.offline
def test_check_cli_exit_zero() -> None:
    from scripts.openapi_mcp_codegen import main

    _ok = type(
        "R", (), {"fatal_messages": (), "warning_messages": (), "exit_code": 0}
    )()
    from services.git_integration_worker.relay.propagation_served_binding_drift import (
        check_served_binding_drift as _real_check_served_binding_drift,
    )

    def _served_binding_drift_falsifier(services: list[str]):
        assert "stargate" not in services
        return _real_check_served_binding_drift(services)

    with (
        patch(
            "services.git_integration_worker.relay.propagation_descriptor_drift.check_descriptor_drift",
            return_value=_ok,
        ),
        patch(
            "openapi_mcp.tier_m_coverage.check_tier_m_manifest_coverage",
            return_value=type(
                "R",
                (),
                {
                    "check_result": type(
                        "C",
                        (),
                        {
                            "fatal_messages": (),
                            "warning_messages": (),
                            "exit_code": 0,
                        },
                    )()
                },
            )(),
        ),
        patch(
            "services.git_integration_worker.relay.propagation_served_binding_drift.check_served_binding_drift",
            side_effect=_served_binding_drift_falsifier,
        ),
    ):
        code = main(["--check", "--service", "stargate"])
    assert code == 0


@pytest.mark.offline
def test_check_cli_fails_when_committed_snapshot_x_mcp_drift() -> None:
    """AC3: --check compares committed stargate.openapi.json to live router bindings."""
    from scripts.openapi_mcp_codegen import main

    committed = json.loads(_COMMITTED_OPENAPI.read_text(encoding="utf-8"))
    mutated = deepcopy(committed)
    get_op = mutated["paths"]["/api/v1/capabilities/handles/{handle}"]["get"]
    get_op["x-mcp"]["op"] = "read_mutated"

    _ok = type(
        "R", (), {"fatal_messages": (), "warning_messages": (), "exit_code": 0}
    )()
    from services.git_integration_worker.relay.propagation_served_binding_drift import (
        check_served_binding_drift as _real_check_served_binding_drift,
    )

    def _served_binding_drift_falsifier(services: list[str]):
        assert "stargate" not in services
        return _real_check_served_binding_drift(services)

    gate_patches = (
        patch(
            "services.git_integration_worker.relay.propagation_descriptor_drift.check_descriptor_drift",
            return_value=_ok,
        ),
        patch(
            "openapi_mcp.tier_m_coverage.check_tier_m_manifest_coverage",
            return_value=type(
                "R",
                (),
                {
                    "check_result": type(
                        "C",
                        (),
                        {
                            "fatal_messages": (),
                            "warning_messages": (),
                            "exit_code": 0,
                        },
                    )()
                },
            )(),
        ),
        patch(
            "services.git_integration_worker.relay.propagation_served_binding_drift.check_served_binding_drift",
            side_effect=_served_binding_drift_falsifier,
        ),
    )
    with (
        gate_patches[0],
        gate_patches[1],
        gate_patches[2],
    ):
        code_ok = main(["--check", "--service", "stargate"])
    assert code_ok == 0

    with (
        gate_patches[0],
        gate_patches[1],
        gate_patches[2],
        patch(
            "openapi_mcp.stargate._route_map.load_committed_openapi",
            return_value=mutated,
        ),
    ):
        code_bad = main(["--check", "--service", "stargate"])
    assert code_bad == 1
