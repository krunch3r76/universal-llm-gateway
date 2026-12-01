"""Fleet stop-before-restart/build phase — drain barriers, then peer+remote stop.

Remote-only stop failures do not abort local restart: locals are already down
by then, and aborting leaves the master fleet orphaned (specimen
2026-11-28T18:52Z ``stop_before_restart`` after jupiter remote stop failed).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from .fleet_local import stop_local_services
from .fleet_local_drain import drain_local_barriers_before_stop
from .fleet_remote import (
    _MASTER_ROW_KEY,
    _parse_remote_targets,
    stop_remote_before_operation,
)
from .topology import list_remotes

if TYPE_CHECKING:
    from .fleet import FleetProgressSink
    from .service_ctl.core import ServiceController


@dataclass(slots=True, kw_only=True)
class StopPhaseResult:
    """Outcome of the fleet stop-before-restart/build phase.

    ``proceed`` is False only when locals remain up (drain barrier failed) or
    local stop itself failed. Remote-only stop failures keep ``proceed=True``
    so the already-stopped local fleet still restarts; those hosts land in
    ``failures`` as ``remote_stop:<hostname>`` and remote deploy is skipped.
    """

    proceed: bool
    failures: list[str] = field(default_factory=list)
    skip_remote_deploy: bool = False


def _abort_tag(operation: str) -> str:
    return "stop_before_build" if operation == "rebuild" else "stop_before_restart"


async def stop_local_before_operation(
    ctl: ServiceController,
    sink: FleetProgressSink,
    operation: str,
    *,
    barriers_done: bool = False,
    prior_results: list[tuple[str, bool, str, float]] | None = None,
) -> bool:
    """Stop local services and fail closed if anything stays up."""
    mk = _MASTER_ROW_KEY
    sink.focus(mk)
    sink.line(mk, f"Stopping local services before {operation}...")
    failures = await stop_local_services(
        ctl,
        sink,
        barriers_done=barriers_done,
        prior_results=prior_results,
    )
    if failures:
        sink.status(mk, "✗ stop failed")
        sink.line(mk, f"Stop failed: {', '.join(failures)}")
        return False
    sink.status(mk, "○ stopped, next phase pending")
    sink.line(mk, f"All local services stopped before {operation}.")
    return True


async def stop_fleet_before_operation(
    ctl: ServiceController,
    sink: FleetProgressSink,
    operation: str,
) -> StopPhaseResult:
    """Bring local and remote edge processes down before fleet operations.

    Drain-gated locals clear first while peers and remotes stay up. Only after
    barriers succeed do peer + remote stops run in parallel.
    """
    mk = _MASTER_ROW_KEY
    sink.focus(mk)
    sink.line(
        mk,
        f"Waiting for drain barriers before {operation} "
        "(fleet stays up until drain completes)...",
    )
    barrier_results = await drain_local_barriers_before_stop(ctl, sink)
    if any(not ok for _, ok, _, _ in barrier_results):
        failed = [n for n, ok, _, _ in barrier_results if not ok]
        sink.status(mk, "✗ drain barrier failed")
        sink.line(
            mk,
            f"Drain barrier failed ({', '.join(failed)}); "
            "aborted peer/remote stop — fleet remains up.",
        )
        return StopPhaseResult(proceed=False, failures=[_abort_tag(operation)])

    targets = _parse_remote_targets(list_remotes())
    results: dict[str, bool] = {}

    sink.status(mk, f"⟳ stopping before {operation}...")
    for hostname, _ in targets:
        sink.status(hostname, f"⟳ stopping before {operation}...")

    async with asyncio.TaskGroup() as tg:
        local_stop = tg.create_task(
            stop_local_before_operation(
                ctl,
                sink,
                operation,
                barriers_done=True,
                prior_results=barrier_results,
            )
        )
        for hostname, address in targets:
            tg.create_task(
                stop_remote_before_operation(
                    hostname=hostname,
                    address=address,
                    operation=operation,
                    results=results,
                    sink=sink,
                )
            )

    if not local_stop.result():
        return StopPhaseResult(proceed=False, failures=[_abort_tag(operation)])

    remote_failures = [h for h, ok in results.items() if not ok]
    if remote_failures:
        sink.status(mk, "◌ local stopped; remote stop failed")
        sink.line(
            mk,
            f"⚠ Remote stop failed ({', '.join(remote_failures)}); "
            "proceeding with local restart — remotes skipped this run.",
        )
        return StopPhaseResult(
            proceed=True,
            failures=[f"remote_stop:{h}" for h in remote_failures],
            skip_remote_deploy=True,
        )
    return StopPhaseResult(proceed=True)


__all__ = [
    "StopPhaseResult",
    "stop_fleet_before_operation",
    "stop_local_before_operation",
]
