"""Advisory confinement spawn signals for git-integration-worker."""

from __future__ import annotations

from typing import Any

from universal_event_bus import Event, event_factory
from universal_logging import get_logger

from services.git_integration_worker.cursor_sdk_events import emit_frontier_event

logger = get_logger(__name__)

CONFINEMENT_BASIS_VALUES = frozenset(
    {
        "helper_missing",
        "unshare_denied",
        "proc_mount_denied",
        "namespace_identity_mismatch",
    }
)


@event_factory
def GiwConfinementArmed(  # noqa: N802
    dispatch_id: str | None,
    init_host_pid: int,
    inner_ns_inode: int,
) -> Event:
    return Event(
        signal="giw.confinement.armed",
        payload={
            "dispatch_id": dispatch_id,
            "init_host_pid": init_host_pid,
            "inner_ns_inode": inner_ns_inode,
        },
        scope="node",
    )


@event_factory
def GiwConfinementRefused(  # noqa: N802
    dispatch_id: str | None,
    basis: str,
    data: dict[str, Any] | None = None,
) -> Event:
    payload: dict[str, Any] = {
        "dispatch_id": dispatch_id,
        "basis": basis,
    }
    if data:
        payload["data"] = data
    return Event(
        signal="giw.confinement.refused",
        payload=payload,
        scope="node",
    )


def emit_giw_confinement_armed(
    *,
    dispatch_id: str | None,
    init_host_pid: int,
    inner_ns_inode: int,
) -> None:
    emit_frontier_event(
        GiwConfinementArmed(
            dispatch_id=dispatch_id,
            init_host_pid=init_host_pid,
            inner_ns_inode=inner_ns_inode,
        )
    )
    logger.info(
        "giw confinement armed: dispatch_id=%s init_host_pid=%s inner_ns_inode=%s",
        dispatch_id,
        init_host_pid,
        inner_ns_inode,
    )


def emit_giw_confinement_refused(
    *,
    dispatch_id: str | None,
    basis: str,
    data: dict[str, Any] | None = None,
) -> None:
    emit_frontier_event(
        GiwConfinementRefused(
            dispatch_id=dispatch_id,
            basis=basis,
            data=data,
        )
    )
    logger.warning(
        "giw confinement refused: dispatch_id=%s basis=%s data=%s",
        dispatch_id,
        basis,
        data,
    )
