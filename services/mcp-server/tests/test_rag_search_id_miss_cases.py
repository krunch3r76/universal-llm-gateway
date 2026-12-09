"""Poll-miss envelopes for rag search handles (increment 2)."""

from __future__ import annotations

from typing import Any

import pytest
from tools._rag_inflight import (
    _EVICTED_MAX_AGE_S,
    _PROCESS_GENERATION,
    UnknownSearchError,
    admit_search,
    attach_search,
)

from tools import _rag_inflight


class _InflightClock:
    def __init__(self, start: float = 10_000.0) -> None:
        self.t = start

    def monotonic(self) -> float:
        return self.t

    def set(self, value: float) -> None:
        self.t = value


def _clear_all() -> None:
    with _rag_inflight._lock:
        _rag_inflight._by_key.clear()
        _rag_inflight._by_id.clear()
        _rag_inflight._evicted.clear()


def _miss(search_id: str) -> dict[str, str]:
    with pytest.raises(UnknownSearchError) as caught:
        attach_search(search_id)
    exc = caught.value
    return {"status": exc.status, "error": exc.error, "search_id": exc.search_id}


def test_unknown_earlier_generation() -> None:
    _clear_all()
    miss = _miss("rs-deadbeef-aaaaaaaaaaaa")
    assert miss["status"] == "unknown"
    assert "earlier server process" in miss["error"]


def test_unknown_legacy_format() -> None:
    _clear_all()
    miss = _miss("rs-0123456789ab")
    assert miss["status"] == "unknown"
    assert "legacy format" in miss["error"]


def test_unknown_current_generation_no_record() -> None:
    _clear_all()
    synthetic = f"rs-{_PROCESS_GENERATION}-bbbbbbbbbbbb"
    miss = _miss(synthetic)
    assert miss["status"] == "unknown"
    assert "no record" in miss["error"]


def test_unknown_after_tombstone_aged_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _InflightClock(20_000.0)
    monkeypatch.setattr(_rag_inflight, "time", clock)
    _clear_all()

    def _ok() -> dict[str, Any]:
        return {"status": "ok", "context": "body"}

    ticket = admit_search("tomb-age-key", _ok)
    sid = ticket.search_id
    assert ticket.wait()["status"] == "ok"
    entry = _rag_inflight._by_id[sid]
    finished = entry.finished_at
    assert finished is not None

    clock.set(finished + 601.0)
    with pytest.raises(UnknownSearchError):
        attach_search(sid)
    rec = _rag_inflight._evicted[sid]
    clock.set(rec.evicted_at + _EVICTED_MAX_AGE_S + 1.0)
    miss = _miss(sid)
    assert miss["status"] == "unknown"
    assert "no record" in miss["error"]
    _clear_all()


def test_evicted_finished_after_ttl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _InflightClock(30_000.0)
    monkeypatch.setattr(_rag_inflight, "time", clock)
    _clear_all()

    def _ok() -> dict[str, Any]:
        return {"status": "ok", "context": "cached"}

    ticket = admit_search("success-evict-key", _ok)
    sid = ticket.search_id
    ticket.wait()
    finished = _rag_inflight._by_id[sid].finished_at
    assert finished is not None
    clock.set(finished + 601.0)
    miss = _miss(sid)
    assert miss["status"] == "evicted"
    assert "finished successfully" in miss["error"]
    assert "600 s" in miss["error"]
    _clear_all()


def test_evicted_failed_after_ttl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _InflightClock(40_000.0)
    monkeypatch.setattr(_rag_inflight, "time", clock)
    _clear_all()

    def _fail() -> dict[str, Any]:
        return {"status": "error", "retryable": True}

    ticket = admit_search("fail-evict-key", _fail)
    sid = ticket.search_id
    ticket.wait()
    finished = _rag_inflight._by_id[sid].finished_at
    assert finished is not None
    clock.set(finished + 31.0)
    miss = _miss(sid)
    assert miss["status"] == "evicted"
    assert "retryable failure" in miss["error"]
    assert "30 s" in miss["error"]
    _clear_all()


def test_evicted_early_on_failed_reissue() -> None:
    _clear_all()

    def _fail() -> dict[str, Any]:
        return {"status": "error", "retryable": True}

    first = admit_search("early-evict-key", _fail)
    sid = first.search_id
    first.wait()
    admit_search("early-evict-key", _fail)
    miss = _miss(sid)
    assert miss["status"] == "evicted"
    assert "retryable failure" in miss["error"]
    assert "30 s" not in miss["error"]
    assert _rag_inflight._evicted[sid].early is True
    _clear_all()


def test_invalid_garbage() -> None:
    _clear_all()
    miss = _miss("not-a-handle")
    assert miss["status"] == "invalid"
    assert "not a valid" in miss["error"]
