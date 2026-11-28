"""Process-local CDP target ownership registry (R3 §2b).

Ownership iff this process recorded the CDP ``targetId`` at creation (A4).
Foreign targets are never closed or rebound. Graceful drain closes only map
keys; locked keys at the stop deadline are skipped (``RES-R3-ORPHAN``).

Stop budget for drain: Jupiter systemd-user ``web-fetcher.service`` sends
``SIGTERM`` (15), then ``TimeoutStopUSec=90s``, then ``SIGKILL``
(``SendSIGKILL=yes``). Do not use ``manage`` ``_kill_and_wait`` (8s).
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

# Effective Jupiter systemd-user stop grace after SIGTERM (observed densify #1046).
DRAIN_STOP_BUDGET_SEC = 90

_TEST_HOOKS = os.environ.get("WEB_FETCHER_R3_TEST_HOOKS", "").strip() == "1"


@dataclass
class _TargetRecord:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    created_at: float = field(default_factory=time.monotonic)


_DEFAULT_SESSION_TTL_S = 900

_targets: dict[str, _TargetRecord] = {}
_sessions: dict[str, str] = {}
_session_locks: dict[str, asyncio.Lock] = {}
_session_last_activity: dict[str, float] = {}

# Per-call observables for isolated restart tests (read via consume_target_lifecycle).
_call_created: set[str] = set()
_call_destroyed: set[str] = set()


def attached_close_enabled() -> bool:
    """Return True when default attached paths close pages this process created."""
    return os.environ.get("WEB_FETCHER_ATTACHED_CLOSE", "0").strip() == "1"


def session_ttl_seconds() -> float:
    """Idle session TTL (seconds); default 900 per §2c."""
    raw = os.environ.get("WEB_FETCHER_SESSION_TTL_S", "").strip()
    if not raw:
        return float(_DEFAULT_SESSION_TTL_S)
    try:
        return max(0.0, float(raw))
    except ValueError:
        return float(_DEFAULT_SESSION_TTL_S)


def ownership_map_size() -> int:
    """Read-only count of CDP target ids recorded in the ownership map."""
    return len(_targets)


def session_map_size() -> int:
    """Read-only count of session_key → target_id bindings."""
    return len(_sessions)


def is_owned(target_id: str) -> bool:
    """Return True iff *target_id* is in this process's ownership map."""
    return target_id in _targets


def begin_call_lifecycle() -> None:
    """Reset per-call created/destroyed observables (R3 harness)."""
    _call_created.clear()
    _call_destroyed.clear()


def consume_target_lifecycle() -> tuple[frozenset[str], frozenset[str]]:
    """Return ``(created, destroyed)`` target ids observed since ``begin_call_lifecycle``."""
    return frozenset(_call_created), frozenset(_call_destroyed)


def _session_lock(key: str) -> asyncio.Lock:
    lock = _session_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _session_locks[key] = lock
    return lock


def register_target(target_id: str) -> None:
    """Record *target_id* as owned after successful page/target creation."""
    if not target_id or not attached_close_enabled():
        return
    if target_id not in _targets:
        _targets[target_id] = _TargetRecord()
    _call_created.add(target_id)


def unregister_target(target_id: str) -> None:
    """Remove *target_id* from the ownership map after owner close."""
    if target_id in _targets:
        _targets.pop(target_id, None)
        _call_destroyed.add(target_id)
    for key, tid in list(_sessions.items()):
        if tid == target_id:
            _sessions.pop(key, None)


def bind_session(session_key: str, target_id: str) -> bool:
    """Bind *session_key* to *target_id* only when *target_id* is owned."""
    if not session_key or not target_id or not is_owned(target_id):
        return False
    _sessions[session_key] = target_id
    touch_session_activity(session_key)
    return True


def touch_session_activity(session_key: str) -> None:
    """Record monotonic time of last session use (TTL check at next call)."""
    if session_key:
        _session_last_activity[session_key] = time.monotonic()


def clear_session_activity(session_key: str) -> None:
    """Drop idle tracking for *session_key* after explicit eviction."""
    _session_last_activity.pop(session_key, None)


def session_idle_expired(session_key: str) -> bool:
    """Return True when *session_key* exceeded idle TTL since last activity."""
    if not session_key or session_key not in _sessions:
        return False
    last = _session_last_activity.get(session_key)
    if last is None:
        return False
    return (time.monotonic() - last) > session_ttl_seconds()


def lookup_session_target(session_key: str) -> str | None:
    """Return owned target id for *session_key*, or None (foreign / miss)."""
    if not session_key:
        return None
    tid = _sessions.get(session_key)
    if tid is None:
        return None
    if not is_owned(tid):
        _sessions.pop(session_key, None)
        return None
    return tid


def drop_session_binding(session_key: str) -> str | None:
    """Remove *session_key* from the session map; return former target id if any."""
    tid = _sessions.pop(session_key, None)
    return tid


async def close_session(session_key: str) -> str | None:
    """Drop *session_key* binding; return target id for the caller to close."""
    if not session_key:
        return None
    async with _session_lock(session_key):
        tid = lookup_session_target(session_key)
        drop_session_binding(session_key)
        clear_session_activity(session_key)
        return tid


def session_key_lock(session_key: str) -> asyncio.Lock:
    """Per-session concurrency lock (``concurrent_limit=3`` alignment)."""
    return _session_lock(session_key)


async def close_owned_page(page: Any, target_id: str | None) -> None:
    """Close *page* and drop ownership when this process owns *target_id*."""
    if not target_id or not is_owned(target_id):
        return
    record = _targets.get(target_id)
    if record is None:
        return
    async with record.lock:
        if not is_owned(target_id):
            return
        try:
            if not page.is_closed():
                await page.close()
        except Exception as exc:
            logger.warning("Close owned target %s failed: %s", target_id, exc)
        unregister_target(target_id)


async def target_id_of(page: Any) -> str | None:
    """Resolve CDP ``targetId`` for a Playwright *page*."""
    try:
        session = await page.context.new_cdp_session(page)
        info = await session.send("Target.getTargetInfo")
    except Exception:
        return None
    if not isinstance(info, dict):
        return None
    target_info = info.get("targetInfo")
    if not isinstance(target_info, dict):
        return None
    target_id = target_info.get("targetId")
    if isinstance(target_id, str) and target_id:
        return target_id
    return None


def work_lock_for_owned_target(target_id: str | None) -> asyncio.Lock | None:
    """Return the per-target work lock when *target_id* is owned, else None."""
    if not target_id or not is_owned(target_id):
        return None
    record = _targets.get(target_id)
    if record is None:
        return None
    return record.lock


async def drain_owned_targets(
    cdp_url: str,
    *,
    deadline: float | None = None,
) -> int:
    """Best-effort close of owned targets inside the systemd stop budget.

    Iterates **map keys only**; skips keys whose per-target lock is held.
    Chrome unreachable → no-op. Returns count of targets closed.
    """
    if not attached_close_enabled():
        return 0

    if deadline is None:
        deadline = time.monotonic() + float(DRAIN_STOP_BUDGET_SEC)

    if not _targets:
        return 0

    try:
        from playwright.async_api import async_playwright
    except ImportError:
        logger.info("Playwright unavailable — drain skipped")
        return 0

    closed = 0
    try:
        async with async_playwright() as p:
            try:
                browser = await p.chromium.connect_over_cdp(cdp_url)
            except Exception as exc:
                logger.info("CDP unreachable during drain: %s", exc)
                return 0

            for target_id in list(_targets.keys()):
                if time.monotonic() >= deadline:
                    logger.warning(
                        "Drain deadline reached — skipping locked/orphan keys (RES-R3-ORPHAN)"
                    )
                    break
                record = _targets.get(target_id)
                if record is None:
                    continue
                if record.lock.locked():
                    logger.warning(
                        "Target %s lock held at drain deadline — RES-R3-ORPHAN",
                        target_id,
                    )
                    continue
                async with record.lock:
                    if target_id not in _targets:
                        continue
                    page = await _find_page_for_target(browser, target_id)
                    if page is not None:
                        try:
                            if not page.is_closed():
                                await page.close()
                        except Exception as exc:
                            logger.warning("Drain close %s failed: %s", target_id, exc)
                    unregister_target(target_id)
                    closed += 1
    except Exception as exc:
        logger.warning("Drain aborted: %s", exc)
    return closed


async def _find_page_for_target(browser: Any, target_id: str) -> Any | None:
    for ctx in browser.contexts:
        for page in ctx.pages:
            tid = await target_id_of(page)
            if tid == target_id:
                return page
    return None


def reset_process_state_for_tests() -> None:
    """Clear maps — for in-process unit checks only (not OBL credit)."""
    if not _TEST_HOOKS:
        raise RuntimeError(
            "reset_process_state_for_tests requires WEB_FETCHER_R3_TEST_HOOKS=1"
        )
    _targets.clear()
    _sessions.clear()
    _session_locks.clear()
    _session_last_activity.clear()
    _call_created.clear()
    _call_destroyed.clear()
