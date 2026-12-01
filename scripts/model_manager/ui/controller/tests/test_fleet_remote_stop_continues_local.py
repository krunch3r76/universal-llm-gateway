"""Remote-only stop failure must not orphan the local fleet.

Specimen 2026-11-28T18:52Z: Sync+Restart All stopped locals, jupiter remote
stop failed, and ``stop_before_restart`` aborted the restart phase — leaving
cortex/agent_bus/rag/… down while gateway/mcp/events survived.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from scripts.model_manager.ui.controller import fleet_stop_phase
from scripts.model_manager.ui.controller.fleet import (
    FleetOrchestrator,
    NullFleetSink,
    StopPhaseResult,
)
from scripts.model_manager.ui.controller.fleet_stop_phase import (
    stop_fleet_before_operation,
)


class _Ctl:
    root = Path("/hub")

    class _Gate:
        def set_activity(self, *a: object) -> None:
            pass

    shutdown_gate = _Gate()
    restart_intent_store = object()


@pytest.mark.offline
@pytest.mark.asyncio
async def test_remote_stop_failure_still_restarts_locals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Local restart proceeds; remote deploy is skipped; failure is recorded."""
    orch = FleetOrchestrator(ctl=_Ctl(), root=Path("/hub"), sink=NullFleetSink())  # type: ignore[arg-type]
    restart = AsyncMock(return_value=True)
    deploy = AsyncMock(return_value={"jupiter": True})

    monkeypatch.setattr(
        "scripts.model_manager.ui.controller.fleet.restart_local_services",
        restart,
    )
    monkeypatch.setattr(
        "scripts.model_manager.ui.controller.fleet.deploy_remotes_parallel",
        deploy,
    )

    failures: list[str] = ["remote_stop:jupiter"]
    stop_phase = StopPhaseResult(
        proceed=True,
        failures=["remote_stop:jupiter"],
        skip_remote_deploy=True,
    )
    await orch._run_restart_path("all", stop_phase, failures)

    restart.assert_awaited_once()
    deploy.assert_not_awaited()
    assert failures == ["remote_stop:jupiter"]


@pytest.mark.offline
@pytest.mark.asyncio
async def test_stop_phase_remote_fail_returns_proceed_with_skip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """stop_fleet_before_operation: local ok + remote fail → proceed, skip remotes."""
    ctl = _Ctl()
    sink = NullFleetSink()

    monkeypatch.setattr(
        fleet_stop_phase,
        "drain_local_barriers_before_stop",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(
        fleet_stop_phase,
        "list_remotes",
        lambda: [{"stargate_id": "relay-jupiter", "url": "http://10.0.0.76:9999"}],
    )
    monkeypatch.setattr(
        fleet_stop_phase,
        "_parse_remote_targets",
        lambda _remotes: [("jupiter", "10.0.0.76")],
    )

    async def _local_ok(*_a: object, **_k: object) -> bool:
        return True

    async def _remote_fail(
        *,
        hostname: str,
        address: str,
        operation: str,
        results: dict[str, bool],
        sink: object,
    ) -> None:
        results[hostname] = False

    monkeypatch.setattr(fleet_stop_phase, "stop_local_before_operation", _local_ok)
    monkeypatch.setattr(
        fleet_stop_phase,
        "stop_remote_before_operation",
        _remote_fail,
    )

    result = await stop_fleet_before_operation(ctl, sink, "restart")  # type: ignore[arg-type]
    assert result.proceed is True
    assert result.skip_remote_deploy is True
    assert result.failures == ["remote_stop:jupiter"]


@pytest.mark.offline
@pytest.mark.asyncio
async def test_drain_barrier_fail_still_aborts_without_stopping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Drain barrier failure keeps proceed=False (fleet remains up)."""
    ctl = _Ctl()
    sink = NullFleetSink()
    monkeypatch.setattr(
        fleet_stop_phase,
        "drain_local_barriers_before_stop",
        AsyncMock(return_value=[("git_integration_worker", False, "busy", 0.1)]),
    )
    local_stop = AsyncMock(return_value=True)
    monkeypatch.setattr(fleet_stop_phase, "stop_local_before_operation", local_stop)

    result = await stop_fleet_before_operation(ctl, sink, "restart")  # type: ignore[arg-type]
    assert result.proceed is False
    assert result.failures == ["stop_before_restart"]
    local_stop.assert_not_awaited()
