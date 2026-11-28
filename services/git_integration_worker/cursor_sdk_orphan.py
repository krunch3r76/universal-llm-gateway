"""Orphan tracking for cursor-sdk outer-timeout dispatches.

When the async outer watchdog fires, the sync worker thread is intentionally
non-cancellable. Without explicit orphan handling, heartbeats keep emitting
``frontier.sdk.worker.progress`` and an active tool leg can reset the httpx
read deadline indefinitely — observability and operators see FAILED on the bus
while the bridge keeps running (friction 23851).

``reap_orphan_bridge_os`` performs a best-effort out-of-process kill after GIW
restart by matching ``CURSOR_SDK_DISPATCH_ID`` in the process environment and
confirming cursor-sdk bridge identity via cmdline/exe (friction 26765).

``sweep_unowned_bridges`` covers what that reap cannot see: it keys off the
bridge processes themselves rather than off ledger rows, so a bridge whose row
already went terminal — or which never had a row, as with test fixtures — still
gets collected instead of surviving indefinitely (assertion 31706).

``live_bridge_occupancy`` inverts the same scan for the worktree reaper: the
question there is not "may this bridge be killed" but "which directories may
not be deleted while this bridge runs". Node's ``spawn`` reports a missing
``cwd`` as ``ENOENT`` naming the *shell* (``spawn /bin/bash ENOENT``), so a
reaped worktree under a live bridge presents as a phantom missing-bash failure
mid-dispatch rather than as a directory error (todo:cursor-sdk-bridge-death-root-cause H4).
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import psutil
from universal_logging import get_logger

if TYPE_CHECKING:
    from cursor_sdk import Client

logger = get_logger(__name__)

_ENV_DISPATCH_ID = "CURSOR_SDK_DISPATCH_ID"
_BRIDGE_BIN_ENV = "CURSOR_SDK_BRIDGE_BIN"
_BRIDGE_MARKERS = (
    "cursor-sdk-bridge",
    "cursor_sdk_bridge",
    "cursor-sdk bridge",
)

_lock = threading.Lock()
_active_clients: dict[str, Client] = {}
_orphaned: set[str] = set()

# Mirrors ``cursor_dispatch_ledger._STATUS_TERMINAL``; a row in any other state
# still owns its bridge.
_TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})
# Grace before an unowned bridge is collectable. Wide enough to clear the
# pre-arm handshake window, where a bridge is live before its row is running.
_SWEEP_MIN_AGE_S = float(os.getenv("GIT_WORKER_BRIDGE_SWEEP_MIN_AGE_S", "1800"))
# While a restart/drain intent is armed, unowned bridges must not hold the
# worker hostage for the full default grace (friction a:33561).
_SWEEP_MIN_AGE_DRAIN_S = float(
    os.getenv("GIT_WORKER_BRIDGE_SWEEP_MIN_AGE_DRAIN_S", "60")
)
# Repeated drain checks must not re-scan the full process table every ~2s
# (friction a:33561).
_OCCUPANCY_SCAN_TTL_S = float(os.getenv("GIT_WORKER_BRIDGE_OCCUPANCY_TTL_S", "3.0"))


@dataclass(frozen=True, slots=True)
class BridgeReapResult:
    """Result of OS-level cursor-sdk bridge scavenger for one dispatch id.

    ``bridge_aborted`` is true when at least one matching bridge process was
    killed; ``kill_failed`` is true when a matched bridge resisted termination.
    """

    bridge_aborted: bool
    kill_failed: bool = False


def is_cursor_sdk_bridge_process(proc: psutil.Process) -> bool:
    """Return whether *proc* is a cursor-sdk bridge rather than an inherited env match.

    Requires bridge cmdline/exe markers. Env-only matches (dispatch id in environ,
    no bridge marker in cmdline/exe) return False. The confinement helper waiter
    and namespace init are never bridges (P10).
    """
    try:
        cmdline = proc.cmdline()
        exe = proc.exe()
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
        return False
    try:
        from services.git_integration_worker.confinement.admission import (
            resolve_helper_executable,
        )

        helper = str(resolve_helper_executable())
        if any(arg == helper for arg in cmdline[:3]):
            return False
    except Exception:  # noqa: BLE001 — admission refusal must not break identity scans
        pass
    haystack = f"{' '.join(cmdline)} {exe}".lower()
    configured = os.environ.get(_BRIDGE_BIN_ENV, "").strip()
    if configured and configured.lower() in haystack:
        return True
    return any(marker in haystack for marker in _BRIDGE_MARKERS)


@dataclass(frozen=True, slots=True)
class BridgeOccupancy:
    """A live cursor-sdk bridge and the directory it is standing in.

    ``cwd`` is the bridge's working directory at scan time; ``dispatch_id`` is
    the ``CURSOR_SDK_DISPATCH_ID`` env stamp when the bridge was launched by a
    GIW dispatch overlay. ``shell_cwds`` are descendant cwds, including a bash
    the bridge has spawned into some other tree. Any one of those is enough
    to pin a worktree.
    """

    pid: int
    cwd: str | None
    dispatch_id: str | None
    # Cwds of descendant processes (the shell tool's bash). The bridge cwd
    # itself stays the lane root; these are the directories a spawn will use.
    shell_cwds: tuple[str, ...] = ()


_occupancy_cache: tuple[float, list[BridgeOccupancy]] | None = None


def reset_live_bridge_occupancy_cache() -> None:
    """Drop the cached occupancy roster (tests, and after a deliberate kill)."""
    global _occupancy_cache
    _occupancy_cache = None


def _descendant_cwds(proc: psutil.Process) -> tuple[str, ...]:
    """Cwds of processes this bridge has spawned, including a live bash.

    The bridge process itself stays at the lane root. A shell tool's bash is
    a child, and that child's cwd is a directory the reaper must not delete.
    A process that vanishes mid-scan is skipped.
    """
    found: list[str] = []
    try:
        children = proc.children(recursive=True)
    except (psutil.Error, OSError, AttributeError):
        return ()
    for child in children:
        try:
            cwd = child.cwd()
        except (psutil.Error, OSError):
            continue
        if cwd:
            found.append(cwd)
    return tuple(found)


def _collapse_bridge_process_groups(
    entries: list[tuple[int, int | None, str | None, str | None, tuple[str, ...]]],
) -> list[BridgeOccupancy]:
    """Keep one ``BridgeOccupancy`` per bridge process group (wrapper + node child).

    When ``spawn`` launches a bridge, the outer ``sh`` wrapper and its ``node``
    child both match bridge identity. Counting both inflated occupancy and
    blocked restart/drain completion (friction a:33561). Prefer the outermost
    process — its death takes the pair down. Descendant cwds collected on a
    dropped child are rolled up so a bash under the node child is not lost.
    """
    bridge_pids = {pid for pid, _, _, _, _ in entries}
    own_cwds = {pid: shell_cwds for pid, _, _, _, shell_cwds in entries}
    children_of: dict[int, list[int]] = {pid: [] for pid, *_rest in entries}
    for pid, ppid, _cwd, _dispatch_id, _shell_cwds in entries:
        if ppid is not None and ppid in bridge_pids:
            children_of[ppid].append(pid)

    def _rolled(pid: int) -> list[str]:
        acc = list(own_cwds[pid])
        for child in children_of.get(pid, ()):
            acc.extend(_rolled(child))
        return acc

    collapsed: list[BridgeOccupancy] = []
    for pid, ppid, cwd, dispatch_id, _shell_cwds in entries:
        if ppid is not None and ppid in bridge_pids:
            continue
        collapsed.append(
            BridgeOccupancy(
                pid=pid,
                cwd=cwd,
                dispatch_id=dispatch_id,
                shell_cwds=tuple(_rolled(pid)),
            )
        )
    return collapsed


def live_bridge_occupancy(*, fresh: bool = False) -> list[BridgeOccupancy]:
    """Enumerate live cursor-sdk bridges with their cwd and dispatch stamp.

    Read-only counterpart to ``reap_orphan_bridge_os``: same identity test, no
    kill. Best-effort and never raises — a process that vanishes or denies
    inspection mid-scan is skipped, so callers must treat the result as a lower
    bound on occupancy and fail closed on what it does report.

    Results are cached briefly (``_OCCUPANCY_SCAN_TTL_S``) so repeated drain
    checks do not re-scan the full process table. Pass ``fresh=True`` to bypass.
    """
    global _occupancy_cache
    now = time.monotonic()
    if not fresh:
        cached = _occupancy_cache
        if cached is not None and now - cached[0] < _OCCUPANCY_SCAN_TTL_S:
            return cached[1]

    raw: list[tuple[int, int | None, str | None, str | None, tuple[str, ...]]] = []
    for proc in psutil.process_iter(["pid"]):
        try:
            if not is_cursor_sdk_bridge_process(proc):
                continue
            try:
                ppid = proc.ppid()
            except (psutil.AccessDenied, OSError):
                ppid = None
            try:
                cwd = proc.cwd()
            except (psutil.AccessDenied, OSError):
                cwd = None
            try:
                dispatch_id = proc.environ().get(_ENV_DISPATCH_ID)
            except (psutil.AccessDenied, OSError):
                dispatch_id = None
            shell_cwds = _descendant_cwds(proc)
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
        raw.append((proc.pid, ppid, cwd, dispatch_id, shell_cwds))
    found = _collapse_bridge_process_groups(raw)
    _occupancy_cache = (now, found)
    return found


def reap_orphan_bridge_os(dispatch_id: str) -> BridgeReapResult:
    """Kill a surviving cursor-sdk bridge subprocess stamped with *dispatch_id*.

    Scans live processes for ``CURSOR_SDK_DISPATCH_ID`` plus bridge cmdline/exe
    identity. Skips env-only matches. Returns a
    ``BridgeReapResult`` describing kill success and whether a matched bridge
    resisted termination; best-effort and never raises.
    """
    killed = False
    kill_failed = False
    for proc in psutil.process_iter(["pid", "environ"]):
        try:
            env = proc.environ()
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
        if env.get(_ENV_DISPATCH_ID) != dispatch_id:
            continue
        if not is_cursor_sdk_bridge_process(proc):
            logger.warning(
                "restart bridge reap skipped non-bridge env match: "
                "dispatch_id=%s pid=%s",
                dispatch_id,
                proc.pid,
            )
            continue
        try:
            proc.kill()
            proc.wait(timeout=5.0)
            killed = True
            logger.warning(
                "restart bridge reaped via OS: dispatch_id=%s pid=%s",
                dispatch_id,
                proc.pid,
            )
        except (
            psutil.NoSuchProcess,
            psutil.AccessDenied,
            psutil.TimeoutExpired,
        ) as exc:
            kill_failed = True
            logger.warning(
                "restart bridge reap kill failed: dispatch_id=%s pid=%s err=%s",
                dispatch_id,
                proc.pid,
                exc,
            )
    return BridgeReapResult(bridge_aborted=killed, kill_failed=kill_failed)


@dataclass(frozen=True, slots=True)
class BridgeSweepResult:
    """Outcome of one unowned-bridge sweep."""

    scanned: int = 0
    killed: list[int] = field(default_factory=list)
    kill_failed: list[int] = field(default_factory=list)


def _default_status_lookup(dispatch_id: str) -> dict[str, Any] | None:
    # Imported lazily: the ledger module is heavy and only this path needs it.
    from services.git_integration_worker.cursor_dispatch_ledger import (
        CursorDispatchLedger,
    )

    return CursorDispatchLedger.instance().dispatch_status_by_id(
        dispatch_id=dispatch_id
    )


def sweep_min_age_s(*, restart_intent_pending: bool = False) -> float:
    """Return the unowned-bridge age threshold for the current restart posture."""
    if restart_intent_pending:
        return _SWEEP_MIN_AGE_DRAIN_S
    return _SWEEP_MIN_AGE_S


def bridge_is_owned(
    dispatch_id: str | None,
    status_lookup: Callable[[str], dict[str, Any] | None] | None = None,
) -> bool:
    """Return whether a live bridge is owned by a non-terminal dispatch."""
    lookup = status_lookup or _default_status_lookup
    return _bridge_is_owned(dispatch_id, lookup)


def owned_live_bridge_occupancy(
    *,
    fresh: bool = False,
    status_lookup: Callable[[str], dict[str, Any] | None] | None = None,
) -> list[BridgeOccupancy]:
    """Live bridges that still block restart/drain (owned, non-terminal)."""
    lookup = status_lookup or _default_status_lookup
    return [
        row
        for row in live_bridge_occupancy(fresh=fresh)
        if _bridge_is_owned(row.dispatch_id, lookup)
    ]


def _bridge_is_owned(
    dispatch_id: str | None,
    status_lookup: Callable[[str], dict[str, Any] | None],
) -> bool:
    """Return whether some live dispatch still lays claim to this bridge."""
    if not dispatch_id:
        # No dispatch stamp at all: never launched by a GIW dispatch overlay
        # (test fixtures, manual runs). Nothing in this worker can own it.
        return False
    with _lock:
        if dispatch_id in _active_clients:
            return True
    try:
        row = status_lookup(dispatch_id)
    except Exception as exc:  # noqa: BLE001 — an unreadable ledger must not kill
        logger.warning(
            "bridge sweep ledger lookup failed; treating as owned: "
            "dispatch_id=%s err=%s",
            dispatch_id,
            exc,
        )
        return True
    if row is None:
        return False
    status = str(row.get("status") or "")
    if status == "claimed":
        return False
    return status not in _TERMINAL_STATUSES


def sweep_unowned_bridges(
    *,
    min_age_s: float = _SWEEP_MIN_AGE_S,
    status_lookup: Callable[[str], dict[str, Any] | None] | None = None,
) -> BridgeSweepResult:
    """Kill aged cursor-sdk bridges that no live dispatch owns.

    ``reap_orphan_bridge_os`` walks ledger rows, so it only ever reaches
    bridges whose row is still ``running``. Once a row goes terminal — or was
    never created — its bridge becomes unreachable by that path and survives
    every subsequent restart. This walks the processes instead.

    Best-effort and never raises: a sweep failure must not disturb dispatch.
    """
    lookup = status_lookup or _default_status_lookup
    now = time.time()
    scanned = 0
    killed: list[int] = []
    kill_failed: list[int] = []
    for proc in psutil.process_iter(["pid", "environ", "create_time"]):
        try:
            if not is_cursor_sdk_bridge_process(proc):
                continue
            scanned += 1
            age_s = now - proc.create_time()
            if age_s < min_age_s:
                continue
            dispatch_id = proc.environ().get(_ENV_DISPATCH_ID)
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
        if _bridge_is_owned(dispatch_id, lookup):
            continue
        try:
            proc.kill()
            proc.wait(timeout=5.0)
            killed.append(proc.pid)
            logger.warning(
                "unowned cursor-sdk bridge swept: pid=%s dispatch_id=%s age_s=%.0f",
                proc.pid,
                dispatch_id or "<none>",
                age_s,
            )
        except (
            psutil.NoSuchProcess,
            psutil.AccessDenied,
            psutil.TimeoutExpired,
        ) as exc:
            kill_failed.append(proc.pid)
            logger.warning(
                "unowned cursor-sdk bridge sweep kill failed: pid=%s err=%s",
                proc.pid,
                exc,
            )
    if killed or kill_failed:
        # The roster we just changed is the one the restart gate reads. Leaving
        # the TTL cache warm would let a swept bridge keep blocking for another
        # tick — the sweeper and the gate disagreeing about the same process is
        # the exact defect a:33561 is about.
        reset_live_bridge_occupancy_cache()
    return BridgeSweepResult(scanned=scanned, killed=killed, kill_failed=kill_failed)


def sweep_stale_terminal_bridges() -> BridgeSweepResult:
    """Kill live bridges whose dispatch is terminal past ``_TERMINAL_CLAIM_GRACE_S``.

    ``sweep_unowned_bridges`` keys off process age (default 30min), so a bridge
    that went terminal five minutes ago but was launched recently survives the
    age gate indefinitely while its worktree claim has already dropped (a:33741).
    This path shares the grace predicate with ``cursor_sdk_worktree_live_guard``
    so the OS process is reaped when the claim does.
    """
    from services.git_integration_worker import cursor_sdk_worktree_live_guard as guard

    scanned = 0
    killed: list[int] = []
    kill_failed: list[int] = []
    for bridge in live_bridge_occupancy(fresh=True):
        if not bridge.dispatch_id:
            continue
        if not guard._dispatch_claim_stale(bridge.dispatch_id):
            continue
        scanned += 1
        result = reap_orphan_bridge_os(bridge.dispatch_id)
        if result.bridge_aborted:
            killed.append(bridge.pid)
        if result.kill_failed:
            kill_failed.append(bridge.pid)
    if killed or kill_failed:
        reset_live_bridge_occupancy_cache()
    return BridgeSweepResult(scanned=scanned, killed=killed, kill_failed=kill_failed)


def active_bridge_dispatch_ids() -> list[str]:
    """Return dispatch ids with a live in-process bridge client registry entry."""
    with _lock:
        return list(_active_clients.keys())


def active_bridge_count() -> int:
    """Count in-process bridge clients registered for this worker process."""
    with _lock:
        return len(_active_clients)


def has_active_bridge_registry() -> bool:
    """True when at least one dispatch still owns an in-process bridge client."""
    return active_bridge_count() > 0


def shutdown_active_bridges(*, defer: bool = False) -> int:
    """Hard-close every in-process bridge client registered for this worker process.

    When ``defer`` is true and the registry is non-empty, return 0 without
    closing — used when lifespan shutdown must wait for in-flight dispatches
    to finish before SIGTERM tears down bridges (agent-bus:10269).
    """
    with _lock:
        items = list(_active_clients.items())
    if defer and items:
        logger.warning(
            "shutdown_active_bridges deferred: active_bridge_count=%d ids=%s",
            len(items),
            [dispatch_id for dispatch_id, _ in items],
        )
        return 0
    aborted = 0
    for dispatch_id, client in items:
        if abort_orphaned_bridge(dispatch_id=dispatch_id, client=client):
            aborted += 1
    return aborted


def register_active_client(*, dispatch_id: str, client: Client) -> None:
    """Track a live SDK Client so outer-timeout/shutdown can abort its bridge."""
    with _lock:
        _active_clients[dispatch_id] = client


def unregister_active_client(*, dispatch_id: str) -> Client | None:
    """Drop registry entry for *dispatch_id*; return the Client if it was present."""
    with _lock:
        return _active_clients.pop(dispatch_id, None)


def is_dispatch_orphaned(*, dispatch_id: str) -> bool:
    """Return whether *dispatch_id* was marked orphaned after an outer timeout."""
    with _lock:
        return dispatch_id in _orphaned


def mark_dispatch_orphaned(*, dispatch_id: str) -> Client | None:
    """Flag dispatch orphaned and return the live bridge client, if any."""
    with _lock:
        _orphaned.add(dispatch_id)
        return _active_clients.get(dispatch_id)


def clear_dispatch_orphan_state(*, dispatch_id: str) -> None:
    """Clear orphan flag and active-client entry after a dispatch fully ends."""
    with _lock:
        _orphaned.discard(dispatch_id)
        _active_clients.pop(dispatch_id, None)


def abort_orphaned_bridge(*, dispatch_id: str, client: Client | None = None) -> bool:
    """Hard-close the bridge subprocess for a timed-out orphan dispatch."""
    with _lock:
        owned = _active_clients.pop(dispatch_id, None)
    target = owned or client
    if target is None:
        return False
    try:
        target.close()
    except Exception as exc:  # noqa: BLE001 — best-effort kill must not wedge timeout path
        logger.warning(
            "orphan bridge close failed: dispatch_id=%s err=%s",
            dispatch_id,
            exc,
        )
        return False
    logger.warning(
        "orphan bridge aborted after outer timeout: dispatch_id=%s",
        dispatch_id,
    )
    return True
