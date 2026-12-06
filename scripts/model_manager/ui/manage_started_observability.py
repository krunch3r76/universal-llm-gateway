"""Emit ``manage.started`` to the Event Service after manage.sock is bound."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Awaitable, Callable
from typing import Any

from deploy_identity.code_version import resolve_code_version

from scripts.model_manager.observation_event import emit_manage_started
from scripts.model_manager.ui.controller.fleet_liveness_probe import process_start

logger = logging.getLogger(__name__)

_MANAGE_STARTED_RETRY_INTERVAL_S = 2.0
_MANAGE_STARTED_RETRY_MAX_S = 60.0
_PROCESS_START_READ_FROM = "/proc/<pid>/stat starttime + /proc/uptime"


def build_manage_started_payload(
    *,
    pid: int,
    handover_armed: bool,
    ingest_attempts: int,
) -> dict[str, Any]:
    """Evidence payload for ``manage.started``; each fact names its read_from."""
    proc_marker = dict(process_start(pid))
    proc_marker["read_from"] = _PROCESS_START_READ_FROM

    code_version = resolve_code_version()
    code_err: str | None = None
    code_value: str | None = code_version
    if code_version == "unknown":
        code_value = None
        code_err = "unknown"

    return {
        "pid": {"value": pid, "read_from": "os.getpid"},
        "process_start": proc_marker,
        "code_version": {
            "value": code_value,
            "read_from": "deploy_identity.resolve_code_version",
            "denotes": "import_sealed_git_ancestry_label",
            "error": code_err,
        },
        "manage_sock": {"bound": True, "read_from": "ManageAPIServer.start returned"},
        "handover_armed": handover_armed,
        "ingest_attempts": ingest_attempts,
    }


async def announce_manage_started(
    *,
    handover_armed: bool,
    sleep: Callable[[float], Awaitable[None]] | None = None,
    monotonic: Callable[[], float] | None = None,
) -> None:
    """Retry ingest until success or ``_MANAGE_STARTED_RETRY_MAX_S`` elapsed.

    Never raises — observability must not take down manage.
    """
    try:
        _sleep = sleep or asyncio.sleep
        _monotonic = monotonic or time.monotonic
        pid = os.getpid()
        deadline = _monotonic() + _MANAGE_STARTED_RETRY_MAX_S
        attempts = 0
        while _monotonic() < deadline:
            attempts += 1
            payload = build_manage_started_payload(
                pid=pid,
                handover_armed=handover_armed,
                ingest_attempts=attempts,
            )
            if await emit_manage_started(payload):
                return
            remaining = deadline - _monotonic()
            if remaining <= 0 or remaining < _MANAGE_STARTED_RETRY_INTERVAL_S:
                break
            await _sleep(_MANAGE_STARTED_RETRY_INTERVAL_S)
        logger.warning(
            "manage.started not emitted after %d ingest attempt(s) within %.0fs",
            attempts,
            _MANAGE_STARTED_RETRY_MAX_S,
        )
    except Exception:
        logger.warning("manage.started announce failed", exc_info=True)
