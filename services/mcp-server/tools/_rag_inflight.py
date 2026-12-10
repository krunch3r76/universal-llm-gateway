"""In-flight registry for ``rag_search``: one backend search per identical request.

Who calls: ``tools/rag.py::rag_search`` (sole caller) — ``admit_search`` before
the Stargate ``rag-context`` call, then ``SearchTicket.wait``; ``attach_search``
serves ``rag(op="search", arguments={"search_id": ...})`` polls.

Why: ``rag_search`` blocks on Stargate for 5–240 s (cold reranker load
included). MCP clients enforce their own idle deadline (Cursor: 120 s), and a
caller that hits it re-issues the same query, multiplying backend load without
ever seeing a result. This module makes the wait bounded and the re-issue
harmless:

- identical requests (same canonical key from ``search_key``) share one backend
  search; later callers *attach* to the owner's result instead of starting a
  second search (``attached: true`` in their envelope);
- ``wait`` returns inside the mount-surface wait budget (below the measured
  60 s connection cutoff; see ``resolve_wait_budget_s``)
  or raises ``SearchInFlightError`` carrying a ``search_id`` to
  poll with — the backend search keeps running on its worker thread;
- a finished search stays cached for ``MCP_RAG_SEARCH_RESULT_TTL_S`` (default
  600 s), so a poll or a redundant re-issue returns ``cache_hit: true`` without
  touching Stargate. A *failed* search — the future raised, or the envelope is
  ``retryable`` / ``scope_catalog_unavailable`` — is kept only
  ``FAILED_RESULT_TTL_S`` so pollers learn the failure, then the key is free
  for a fresh attempt. A catalog outage must not sit in the success cache.

Thread model: ``rag_search`` itself runs on the server's default thread pool
(``server.py`` runs sync tool functions off the event loop); the backend call
runs on a daemon worker thread capped by ``MCP_RAG_SEARCH_WORKERS`` (default 8)
so waiting callers never occupy a search slot and process exit is never held by
an in-flight search. All registry mutation happens under one lock.

Events (``mcp_events.record``, observation role): ``mcp.rag.search.attached``,
``mcp.rag.search.wait.exceeded``, ``mcp.rag.search.cache.hit``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass
from typing import Any

from mcp_events import record

# Measured on connector MCP mounts: the connection closes at 60 s with no payload;
# the longest normal search return observed was 58 s; each call carries 2–4 s of
# caller-side overhead. Keep the budget below the 60 s limit with headroom.
_MOUNT_WAIT_BUDGET_S: dict[str, float] = {
    "code": 50.0,
    "life": 50.0,
}

WAIT_BUDGET_S = float(os.environ.get("MCP_RAG_SEARCH_WAIT_S", "50"))
RESULT_TTL_S = float(os.environ.get("MCP_RAG_SEARCH_RESULT_TTL_S", "600"))
FAILED_RESULT_TTL_S = 30.0
# Pipeline wall (model load + rerank) is ~240s; default max wall adds client buffer.
MAX_WALL_S = float(os.environ.get("MCP_RAG_SEARCH_MAX_WALL_S", "270"))
MAX_WORKERS = max(1, int(os.environ.get("MCP_RAG_SEARCH_WORKERS", "8")))

POLL_HINT = (
    "Search still running — this is not a failure. Poll with "
    'rag(op="search", arguments=\'{"search_id": "<search_id>"}\') or re-issue the '
    "identical call; both attach to the running search, neither starts a new one."
)

_PROCESS_GENERATION = uuid.uuid4().hex[:8]
_SEARCH_ID_RE = re.compile(r"^rs-([0-9a-f]{8})-([0-9a-f]{12})$")
_LEGACY_SEARCH_ID_RE = re.compile(r"^rs-([0-9a-f]{12})$")
_EVICTED_MAX = 512
_EVICTED_MAX_AGE_S = RESULT_TTL_S + 120.0


def resolve_wait_budget_s(surface: str | None = None) -> float:
    """Return the ``rag_search`` block budget for the stamped MCP mount surface."""
    if surface in _MOUNT_WAIT_BUDGET_S:
        return _MOUNT_WAIT_BUDGET_S[surface]
    return WAIT_BUDGET_S


@dataclass
class _Entry:
    """Registry row: one backend search, shared by every caller with the same key."""

    search_id: str
    key: str
    future: Future
    admitted_at: float
    waiters: int = 1
    finished_at: float | None = None

    def failed(self) -> bool:
        """True when the search raised or returned a retryable transport failure.

        ``scope_catalog_unavailable`` is a transport failure even if an older
        caller shaped it as ``status: ok`` with the no-results sentinel. Those
        envelopes use the failure TTL, not the 600 s success cache.
        """
        if not self.future.done():
            return False
        if self.future.exception() is not None:
            return True
        result = self.future.result()
        return _retryable_failure(result)


@dataclass
class _EvictedRecord:
    failed: bool
    evicted_at: float
    early: bool = False


_lock = threading.Lock()
_by_key: dict[str, _Entry] = {}
_by_id: dict[str, _Entry] = {}
_evicted: dict[str, _EvictedRecord] = {}
_slots = threading.Semaphore(MAX_WORKERS)


class SearchInFlightError(Exception):
    """Raised by ``SearchTicket.wait`` when the wait budget elapses before the result.

    Not a search failure: the backend search continues. ``envelope()`` renders
    the ``status: in_flight`` payload the MCP caller receives, including the
    ``search_id`` handle and the poll recipe.
    """

    def __init__(self, search_id: str, elapsed_s: float, wait_budget_s: float):
        super().__init__(f"search {search_id} still running after {elapsed_s:.1f}s")
        self.search_id = search_id
        self.elapsed_s = elapsed_s
        self.wait_budget_s = wait_budget_s

    def envelope(self) -> dict[str, Any]:
        """Render the caller-facing ``in_flight`` envelope (never an ``error`` key)."""
        return {
            "status": "in_flight",
            "pipeline": "rag-search",
            "search_id": self.search_id,
            "elapsed_s": round(self.elapsed_s, 1),
            "wait_budget_s": self.wait_budget_s,
            "poll": POLL_HINT,
        }


class UnknownSearchError(Exception):
    """Raised by ``attach_search`` when a ``search_id`` cannot attach.

    Carries ``status`` and ``error`` for the caller-facing envelope (``unknown``,
    ``evicted``, or ``invalid``).
    """

    def __init__(self, search_id: str, *, status: str, error: str):
        super().__init__(error)
        self.search_id = search_id
        self.status = status
        self.error = error


@dataclass
class SearchTicket:
    """A caller's handle on one admitted search; returned by ``admit_search``/``attach_search``.

    ``attached`` is True when another caller owns the backend search; ``cache_hit``
    when the result had already finished at admission. ``wait`` blocks for the
    result within the budget; ``stamp`` adds the handle fields to any envelope the
    caller returns, so every reply — success, error, or ``in_flight`` — carries
    the same ``search_id``.
    """

    search_id: str
    attached: bool
    cache_hit: bool
    _entry: _Entry

    def wait(self, wait_s: float | None = None) -> Any:
        """Return the backend result, re-raising its exception for every waiter.

        Raises ``SearchInFlightError`` when ``wait_s`` (default ``WAIT_BUDGET_S``)
        elapses first; records ``mcp.rag.search.wait.exceeded``. When total wall
        time exceeds ``MAX_WALL_S``, returns a terminal ``status: timeout`` envelope
        instead of ``in_flight`` forever.
        """
        budget = WAIT_BUDGET_S if wait_s is None else wait_s
        timed_out = _expire_wall_if_overdue(self._entry)
        if timed_out is not None:
            return timed_out
        try:
            return self._entry.future.result(timeout=budget)
        except FutureTimeout:
            timed_out = _expire_wall_if_overdue(self._entry)
            if timed_out is not None:
                return timed_out
            elapsed = time.monotonic() - self._entry.admitted_at
            record(
                "mcp.rag.search.wait.exceeded",
                search_id=self.search_id,
                elapsed_s=round(elapsed, 1),
                wait_budget_s=budget,
                waiters=self._entry.waiters,
            )
            raise SearchInFlightError(self.search_id, elapsed, budget) from None

    @property
    def duration_s(self) -> float:
        """Wall time of the backend search itself (admission to finish, or to now)."""
        end = self._entry.finished_at or time.monotonic()
        return end - self._entry.admitted_at

    def stamp(self, envelope: dict[str, Any]) -> dict[str, Any]:
        """Return *envelope* with ``search_id`` (+ ``attached`` / ``cache_hit`` when true)."""
        fields: dict[str, Any] = {"search_id": self.search_id}
        if self.attached:
            fields["attached"] = True
        if self.cache_hit:
            fields["cache_hit"] = True
        return {**envelope, **fields}


def _retryable_failure(result: Any) -> bool:
    """True for envelopes that must not be cached as a successful retrieval."""
    if not isinstance(result, dict):
        return False
    if result.get("status") == "timeout":
        return True
    if result.get("retryable") is True:
        return True
    retrieval = result.get("retrieval")
    if not isinstance(retrieval, dict):
        return False
    if retrieval.get("scope_rejection_reason") == "scope_catalog_unavailable":
        return True
    return retrieval.get("retrieval_rejection_reason") == "retrieval_unavailable"


def _wall_timeout_envelope(entry: _Entry, elapsed: float) -> dict[str, Any]:
    return {
        "status": "timeout",
        "pipeline": "rag-search",
        "error": f"RAG search exceeded {MAX_WALL_S:.0f}s wall limit",
        "search_id": entry.search_id,
        "elapsed_s": round(elapsed, 1),
        "max_wall_s": MAX_WALL_S,
        "retryable": True,
    }


def _expire_wall_if_overdue(entry: _Entry) -> dict[str, Any] | None:
    """Publish a terminal timeout when *entry* has exceeded ``MAX_WALL_S``."""
    now = time.monotonic()
    elapsed = now - entry.admitted_at
    if elapsed < MAX_WALL_S:
        return None
    with _lock:
        if entry.future.done():
            try:
                return entry.future.result()
            except Exception:
                return None
        envelope = _wall_timeout_envelope(entry, elapsed)
        entry.finished_at = now
        entry.future.set_result(envelope)
    record(
        "mcp.rag.search.wall.exceeded",
        search_id=entry.search_id,
        elapsed_s=round(elapsed, 1),
        max_wall_s=MAX_WALL_S,
        waiters=entry.waiters,
    )
    return envelope


def search_key(query: str, pipeline_options: dict[str, Any]) -> str:
    """Canonical identity of a search: whitespace-folded, case-folded query plus
    every pipeline option that changes retrieval (scope, prefixes, chunk cap)."""
    payload = {"q": " ".join(query.split()).lower(), "o": pipeline_options}
    digest = hashlib.sha1(
        json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()
    return digest[:16]


def admit_search(key: str, start: Callable[[], Any]) -> SearchTicket:
    """Admit a search under *key*: start it, or attach to the identical one in flight.

    ``start`` runs exactly once per live key, on a worker thread, and may raise;
    its exception reaches every waiter through ``SearchTicket.wait``. A cached
    successful result is served without calling ``start`` (``cache_hit``). A
    cached failure is evicted and ``start`` runs again.
    """
    now = time.monotonic()
    with _lock:
        _prune_locked(now)
        entry = _by_key.get(key)
        if entry is not None and entry.failed():
            _evict_locked(entry, early=True)
            entry = None
        if entry is not None:
            entry.waiters += 1
            ticket = SearchTicket(
                search_id=entry.search_id,
                attached=True,
                cache_hit=entry.future.done(),
                _entry=entry,
            )
        else:
            entry = _Entry(
                search_id=f"rs-{_PROCESS_GENERATION}-{uuid.uuid4().hex[:12]}",
                key=key,
                future=Future(),
                admitted_at=now,
            )
            _by_key[key] = entry
            _by_id[entry.search_id] = entry
            ticket = SearchTicket(
                search_id=entry.search_id, attached=False, cache_hit=False, _entry=entry
            )

    if ticket.cache_hit:
        record(
            "mcp.rag.search.cache.hit",
            search_id=entry.search_id,
            age_s=round(now - (entry.finished_at or now), 1),
        )
    elif ticket.attached:
        record(
            "mcp.rag.search.attached",
            search_id=entry.search_id,
            waiters=entry.waiters,
            elapsed_s=round(now - entry.admitted_at, 1),
        )
    else:
        threading.Thread(
            target=_run,
            args=(entry, start),
            name=f"rag-search-{entry.search_id}",
            daemon=True,
        ).start()
    return ticket


def attach_search(search_id: str) -> SearchTicket:
    """Attach to a previously admitted search by handle (the poll path).

    Raises ``UnknownSearchError`` when the id was never issued or its cached result
    has expired; the caller turns that into an ``error`` envelope.
    """
    now = time.monotonic()
    with _lock:
        _prune_locked(now)
        entry = _by_id.get(search_id)
        if entry is None:
            miss = _miss_envelope_locked(search_id)
            raise UnknownSearchError(
                search_id, status=miss["status"], error=miss["error"]
            )
        entry.waiters += 1
        cache_hit = entry.future.done() and not entry.failed()
    record(
        "mcp.rag.search.cache.hit" if cache_hit else "mcp.rag.search.attached",
        search_id=search_id,
        waiters=entry.waiters,
        elapsed_s=round(now - entry.admitted_at, 1),
    )
    return SearchTicket(
        search_id=search_id, attached=True, cache_hit=cache_hit, _entry=entry
    )


def _run(entry: _Entry, start: Callable[[], Any]) -> None:
    """Worker body: take a slot, run the backend search, publish result or exception."""
    with _slots:
        try:
            result = start()
        except BaseException as exc:  # noqa: BLE001 — every waiter must see the failure
            entry.finished_at = time.monotonic()
            if not entry.future.done():
                entry.future.set_exception(exc)
            return
        entry.finished_at = time.monotonic()
        if not entry.future.done():
            entry.future.set_result(result)


def _prune_locked(now: float) -> None:
    _prune_evicted_locked(now)
    expired = [
        e
        for e in _by_id.values()
        if e.finished_at is not None
        and now - e.finished_at > (FAILED_RESULT_TTL_S if e.failed() else RESULT_TTL_S)
    ]
    for entry in expired:
        _evict_locked(entry)


def _evict_locked(entry: _Entry, *, early: bool = False) -> None:
    _record_evicted_locked(entry, early=early)
    _by_id.pop(entry.search_id, None)
    if _by_key.get(entry.key) is entry:
        _by_key.pop(entry.key, None)


def _record_evicted_locked(entry: _Entry, *, early: bool = False) -> None:
    if entry.finished_at is None:
        return
    _evicted[entry.search_id] = _EvictedRecord(
        failed=entry.failed(), evicted_at=time.monotonic(), early=early
    )
    if len(_evicted) > _EVICTED_MAX:
        oldest = min(_evicted, key=lambda k: _evicted[k].evicted_at)
        _evicted.pop(oldest, None)


def _prune_evicted_locked(now: float) -> None:
    stale = [
        sid
        for sid, rec in _evicted.items()
        if now - rec.evicted_at > _EVICTED_MAX_AGE_S
    ]
    for sid in stale:
        _evicted.pop(sid, None)


def _evicted_envelope(search_id: str, rec: _EvictedRecord) -> dict[str, str]:
    detail = (
        "finished with a retryable failure"
        if rec.failed
        else "finished successfully"
    )
    if rec.early:
        return {
            "status": "evicted",
            "error": (
                f"search_id {search_id!r} {detail} and was evicted from the "
                "in-process cache; re-issue the identical query to start a "
                "new search."
            ),
        }
    ttl = int(FAILED_RESULT_TTL_S if rec.failed else RESULT_TTL_S)
    return {
        "status": "evicted",
        "error": (
            f"search_id {search_id!r} {detail} and was evicted after its "
            f"{ttl} s in-process cache; re-issue the identical query to "
            "start a new search."
        ),
    }


def _unknown_no_record_envelope(search_id: str) -> dict[str, str]:
    return {
        "status": "unknown",
        "error": (
            f"search_id {search_id!r}: this server process has no record of "
            "that handle (it may have been issued here and dropped from the "
            "in-process cache, or it was never issued). Re-issuing the "
            "identical query starts a new search."
        ),
    }


def _ticket_snapshot_envelope(
    search_id: str, envelope: dict[str, str]
) -> dict[str, str]:
    out: dict[str, str] = {"search_id": search_id, "status": envelope["status"]}
    if "error" in envelope:
        out["error"] = envelope["error"]
    return out


def _miss_envelope_readonly_locked(search_id: str, now: float) -> dict[str, str]:
    rec = _evicted.get(search_id)
    if rec is not None and now - rec.evicted_at > _EVICTED_MAX_AGE_S:
        rec = None
    if rec is not None:
        return _ticket_snapshot_envelope(search_id, _evicted_envelope(search_id, rec))
    gen_match = _SEARCH_ID_RE.match(search_id)
    if gen_match is not None and gen_match.group(1) != _PROCESS_GENERATION:
        return _ticket_snapshot_envelope(
            search_id,
            {
                "status": "unknown",
                "error": (
                    f"search_id {search_id!r}: outcome is unknown after a server "
                    "restart; this handle was issued by an earlier server process. "
                    "Re-issuing the identical query starts a new search."
                ),
            },
        )
    if _LEGACY_SEARCH_ID_RE.match(search_id) is not None:
        return _ticket_snapshot_envelope(
            search_id,
            {
                "status": "unknown",
                "error": (
                    f"search_id {search_id!r}: outcome is unknown; this handle "
                    "uses the legacy format and was issued by an earlier server "
                    "process. Re-issuing the identical query starts a new search."
                ),
            },
        )
    if gen_match is not None and gen_match.group(1) == _PROCESS_GENERATION:
        return _ticket_snapshot_envelope(search_id, _unknown_no_record_envelope(search_id))
    return _ticket_snapshot_envelope(
        search_id,
        {
            "status": "invalid",
            "error": (
                f"search_id {search_id!r} was never issued: not a valid "
                "rag search handle."
            ),
        },
    )


def snapshot_search_ticket(search_id: str) -> dict[str, str]:
    """Read-only ticket status at ``now`` without registry mutation."""
    now = time.monotonic()
    with _lock:
        entry = _by_id.get(search_id)
        if entry is not None and entry.finished_at is not None:
            ttl = FAILED_RESULT_TTL_S if entry.failed() else RESULT_TTL_S
            if now - entry.finished_at > ttl:
                rec = _EvictedRecord(
                    failed=entry.failed(), evicted_at=now, early=False
                )
                return _ticket_snapshot_envelope(
                    search_id, _evicted_envelope(search_id, rec)
                )
        if entry is not None:
            if not entry.future.done():
                if now - entry.admitted_at >= MAX_WALL_S:
                    return {"search_id": search_id, "status": "timeout"}
                return {"search_id": search_id, "status": "in_flight"}
            if entry.future.exception() is not None:
                return {"search_id": search_id, "status": "error"}
            result = entry.future.result()
            if isinstance(result, dict):
                native = result.get("status")
                if native in ("ok", "error", "timeout"):
                    return {"search_id": search_id, "status": native}
                if "status" not in result and "error" in result:
                    return {"search_id": search_id, "status": "error"}
            return {"search_id": search_id, "status": "unknown"}
        return _miss_envelope_readonly_locked(search_id, now)


def _miss_envelope_locked(search_id: str) -> dict[str, str]:
    rec = _evicted.get(search_id)
    if rec is not None:
        return _evicted_envelope(search_id, rec)
    gen_match = _SEARCH_ID_RE.match(search_id)
    if gen_match is not None and gen_match.group(1) != _PROCESS_GENERATION:
        return {
            "status": "unknown",
            "error": (
                f"search_id {search_id!r}: outcome is unknown after a server "
                "restart; this handle was issued by an earlier server process. "
                "Re-issuing the identical query starts a new search."
            ),
        }
    if _LEGACY_SEARCH_ID_RE.match(search_id) is not None:
        return {
            "status": "unknown",
            "error": (
                f"search_id {search_id!r}: outcome is unknown; this handle "
                "uses the legacy format and was issued by an earlier server "
                "process. Re-issuing the identical query starts a new search."
            ),
        }
    if gen_match is not None and gen_match.group(1) == _PROCESS_GENERATION:
        return _unknown_no_record_envelope(search_id)
    return {
        "status": "invalid",
        "error": (
            f"search_id {search_id!r} was never issued: not a valid "
            "rag search handle."
        ),
    }
