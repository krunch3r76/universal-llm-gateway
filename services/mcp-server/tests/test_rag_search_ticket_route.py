"""HTTP tests for GET /internal/v1/rag/search-tickets/{search_id}."""

from __future__ import annotations

import threading
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from auth_middleware import AuthMiddleware
from rag_search_ticket_route import get_search_ticket
from tools import _rag_inflight
from tools._rag_inflight import (
    MAX_WALL_S,
    RESULT_TTL_S,
    UnknownSearchError,
    _EVICTED_MAX_AGE_S,
    _PROCESS_GENERATION,
    admit_search,
    attach_search,
)


class _InflightClock:
    def __init__(self, start: float = 10_000.0) -> None:
        self.t = start

    def monotonic(self) -> float:
        return self.t

    def set(self, value: float) -> None:
        self.t = value


def _ticket_client(
    monkeypatch: pytest.MonkeyPatch,
    *,
    token: str = "t",
    oauth_service: Any | None = None,
) -> TestClient:
    monkeypatch.setattr(
        "auth_middleware.resolve_anthropic_callback_token", lambda: "cb-t"
    )
    inner = Starlette(
        routes=[
            Route(
                "/internal/v1/rag/search-tickets/{search_id}",
                get_search_ticket,
                methods=["GET"],
            ),
            Route(
                "/control",
                lambda request: JSONResponse({"ok": True}),
                methods=["GET"],
            ),
        ]
    )
    app = AuthMiddleware(inner, token=token, oauth_service=oauth_service)
    return TestClient(app)


def _clear() -> None:
    with _rag_inflight._lock:
        _rag_inflight._by_key.clear()
        _rag_inflight._by_id.clear()
        _rag_inflight._evicted.clear()


def test_ticket_path_not_under_mcp_mount(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _ticket_client(monkeypatch)
    sid = f"rs-{_PROCESS_GENERATION}-aaaaaaaaaaaa"
    resp = client.get(
        f"/internal/v1/rag/search-tickets/{sid}",
        headers={"Authorization": "Bearer t"},
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "unknown"
    _clear()


def test_ticket_requires_bearer(monkeypatch: pytest.MonkeyPatch) -> None:
    oauth = SimpleNamespace(
        validate_access_token=lambda tok: (
            SimpleNamespace(client_id="oauth-client") if tok == "oauth-t" else None
        ),
        caller_label=lambda _: "oauth-user",
    )
    client = _ticket_client(monkeypatch, oauth_service=oauth)
    sid = f"rs-{_PROCESS_GENERATION}-bbbbbbbbbbbb"

    assert client.get(f"/internal/v1/rag/search-tickets/{sid}").status_code == 401
    assert (
        client.get(
            f"/internal/v1/rag/search-tickets/{sid}",
            headers={"Authorization": "Bearer wrong"},
        ).status_code
        == 401
    )
    assert (
        client.get(
            f"/internal/v1/rag/search-tickets/{sid}",
            headers={"Authorization": "Bearer cb-t"},
        ).status_code
        == 401
    )
    assert (
        client.get(
            f"/internal/v1/rag/search-tickets/{sid}",
            headers={"Authorization": "Bearer oauth-t"},
        ).status_code
        == 401
    )
    monkeypatch.setenv("MCP_CURSOR_AUTH_TOKEN", "cursor-t")
    client2 = _ticket_client(monkeypatch, oauth_service=oauth)
    assert (
        client2.get(
            f"/internal/v1/rag/search-tickets/{sid}",
            headers={"Authorization": "Bearer cursor-t"},
        ).status_code
        == 401
    )
    monkeypatch.setenv("VORTEX_BEARER_TOKENS", "vortex-t")
    client3 = _ticket_client(monkeypatch, oauth_service=oauth)
    assert (
        client3.get(
            f"/internal/v1/rag/search-tickets/{sid}",
            headers={"Authorization": "Bearer vortex-t"},
        ).status_code
        == 401
    )
    assert (
        client.get(
            f"/internal/v1/rag/search-tickets/{sid}",
            headers={"Authorization": "Bearer t"},
        ).status_code
        == 200
    )
    assert (
        client.get("/control", headers={"Authorization": "Bearer oauth-t"}).status_code
        == 200
    )
    _clear()


def test_garbage_id_invalid(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _ticket_client(monkeypatch)
    resp = client.get(
        "/internal/v1/rag/search-tickets/not-a-handle",
        headers={"Authorization": "Bearer t"},
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "invalid"
    _clear()


def test_ticket_body_minimal(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _InflightClock()
    monkeypatch.setattr(_rag_inflight, "time", clock)
    _clear()

    def _ok() -> dict[str, Any]:
        return {
            "status": "ok",
            "query": "secret q",
            "context": "body",
            "results": [{"x": 1}],
        }

    ticket = admit_search("minimal-key", _ok)
    ticket.wait()
    client = _ticket_client(monkeypatch)
    resp = client.get(
        f"/internal/v1/rag/search-tickets/{ticket.search_id}",
        headers={"Authorization": "Bearer t"},
    )
    body = resp.json()
    assert set(body.keys()) <= {"search_id", "status", "error"}
    assert "secret" not in resp.text
    assert "context" not in resp.text
    _clear()


def test_ticket_read_only_no_waiter_bump(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _InflightClock()
    monkeypatch.setattr(_rag_inflight, "time", clock)
    _clear()
    calls = {name: 0 for name in ("_prune_locked", "_prune_evicted_locked", "_evict_locked", "_expire_wall_if_overdue")}

    def _spy(name: str, original):
        def _wrapped(*args, **kwargs):
            calls[name] += 1
            return original(*args, **kwargs)

        return _wrapped

    for name in calls:
        monkeypatch.setattr(
            _rag_inflight, name, _spy(name, getattr(_rag_inflight, name))
        )

    gate = threading.Event()

    def _slow():
        gate.wait(30)
        return {"status": "ok"}

    ticket = admit_search("ro-key", _slow)
    for name in calls:
        calls[name] = 0
    entry = _rag_inflight._by_id[ticket.search_id]
    before_waiters = entry.waiters
    before_finished = entry.finished_at
    client = _ticket_client(monkeypatch)
    for _ in range(2):
        client.get(
            f"/internal/v1/rag/search-tickets/{ticket.search_id}",
            headers={"Authorization": "Bearer t"},
        )
    after = _rag_inflight._by_id[ticket.search_id]
    assert after.waiters == before_waiters
    assert after.finished_at == before_finished
    assert all(v == 0 for v in calls.values())
    gate.set()
    _clear()


def test_statusless_error_result_is_error(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear()

    def _bare():
        return {"error": "Pipeline returned empty results."}

    ticket = admit_search("statusless-a", _bare)
    ticket.wait()
    client = _ticket_client(monkeypatch)
    resp = client.get(
        f"/internal/v1/rag/search-tickets/{ticket.search_id}",
        headers={"Authorization": "Bearer t"},
    )
    assert resp.json()["status"] == "error"

    _clear()

    def _retryable():
        return {"error": "x", "retryable": True}

    ticket2 = admit_search("statusless-b", _retryable)
    ticket2.wait()
    resp2 = client.get(
        f"/internal/v1/rag/search-tickets/{ticket2.search_id}",
        headers={"Authorization": "Bearer t"},
    )
    assert resp2.json()["status"] == "error"
    _clear()


def _ticket_status(search_id: str, client: TestClient) -> str:
    return client.get(
        f"/internal/v1/rag/search-tickets/{search_id}",
        headers={"Authorization": "Bearer t"},
    ).json()["status"]


def _poll_status(search_id: str) -> str:
    try:
        attach_search(search_id)
    except UnknownSearchError as exc:
        return exc.status
    raise AssertionError("expected miss")


def test_miss_status_matches_poll_cases(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _InflightClock(20_000.0)
    monkeypatch.setattr(_rag_inflight, "time", clock)
    client = _ticket_client(monkeypatch)
    _clear()

    sid_gen = f"rs-{_PROCESS_GENERATION}-dddddddddddd"
    assert _ticket_status(sid_gen, client) == _poll_status(sid_gen)

    assert (
        _ticket_status("rs-deadbeef-aaaaaaaaaaaa", client)
        == _poll_status("rs-deadbeef-aaaaaaaaaaaa")
    )
    assert _ticket_status("rs-0123456789ab", client) == _poll_status("rs-0123456789ab")
    assert (
        _ticket_status("not-a-handle", client) == "invalid"
    )

    def _ok() -> dict[str, Any]:
        return {"status": "ok", "context": "x"}

    ticket = admit_search("parity-ok", _ok)
    ticket.wait()
    finished = _rag_inflight._by_id[ticket.search_id].finished_at
    assert finished is not None
    clock.set(finished + RESULT_TTL_S + 1.0)
    assert (
        _ticket_status(ticket.search_id, client) == "evicted"
    )

    gate = threading.Event()

    def _block():
        gate.wait(60)
        return {"status": "ok"}

    ticket2 = admit_search("parity-wall", _block)
    entry = _rag_inflight._by_id[ticket2.search_id]
    clock.set(entry.admitted_at + MAX_WALL_S + 1.0)
    assert _ticket_status(ticket2.search_id, client) == "timeout"
    gate.set()

    _clear()
    def _ok2() -> dict[str, Any]:
        return {"status": "ok"}

    ticket3 = admit_search("tomb", _ok2)
    sid3 = ticket3.search_id
    ticket3.wait()
    finished3 = _rag_inflight._by_id[sid3].finished_at
    assert finished3 is not None
    clock.set(finished3 + 601.0)
    with pytest.raises(UnknownSearchError):
        attach_search(sid3)
    rec = _rag_inflight._evicted[sid3]
    clock.set(rec.evicted_at + _EVICTED_MAX_AGE_S + 1.0)
    assert _ticket_status(sid3, client) == _poll_status(sid3)
    _clear()


# --- review patch B1/B2 (jhsw-s5-impl-review-a): AC9(ii), AC11, AC13, AC14 falsifiers ---
def _registry_fingerprint() -> tuple:
    with _rag_inflight._lock:
        return (
            tuple(
                sorted(
                    (sid, e.waiters, e.finished_at, e.future.done())
                    for sid, e in _rag_inflight._by_id.items()
                )
            ),
            tuple(
                sorted(
                    (sid, r.failed, r.evicted_at, r.early)
                    for sid, r in _rag_inflight._evicted.items()
                )
            ),
        )


def _spy_mutators(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    calls = {
        n: 0
        for n in (
            "_prune_locked",
            "_prune_evicted_locked",
            "_evict_locked",
            "_record_evicted_locked",
            "_expire_wall_if_overdue",
            "admit_search",
            "attach_search",
        )
    }

    def _wrap(name: str, original):
        def _w(*a, **k):
            calls[name] += 1
            return original(*a, **k)

        return _w

    for n in calls:
        monkeypatch.setattr(_rag_inflight, n, _wrap(n, getattr(_rag_inflight, n)))
    return calls


def test_ticket_read_only_overdue_and_ttl_expired(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _InflightClock(30_000.0)
    monkeypatch.setattr(_rag_inflight, "time", clock)
    _clear()
    client = _ticket_client(monkeypatch)
    gate = threading.Event()

    def _block():
        gate.wait(60)
        return {"status": "ok"}

    overdue = admit_search("ro-overdue", _block)
    done = admit_search("ro-ttl-ok", lambda: {"status": "ok"})
    done.wait()
    failed = admit_search("ro-ttl-failed", lambda: {"error": "x", "retryable": True})
    failed.wait()
    fin_ok = _rag_inflight._by_id[done.search_id].finished_at
    fin_failed = _rag_inflight._by_id[failed.search_id].finished_at
    clock.set(
        max(
            _rag_inflight._by_id[overdue.search_id].admitted_at + MAX_WALL_S + 1.0,
            fin_ok + RESULT_TTL_S + 1.0,
            fin_failed + 31.0,
        )
    )
    calls = _spy_mutators(monkeypatch)
    before = _registry_fingerprint()
    for _ in range(2):
        assert _ticket_status(overdue.search_id, client) == "timeout"
        assert _ticket_status(done.search_id, client) == "evicted"
        assert _ticket_status(failed.search_id, client) == "evicted"
    assert _registry_fingerprint() == before
    assert not _rag_inflight._by_id[overdue.search_id].future.done()
    assert done.search_id in _rag_inflight._by_id
    assert all(v == 0 for v in calls.values()), calls
    gate.set()
    _clear()


def test_snapshot_ttl_and_wall_boundaries(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _InflightClock(40_000.0)
    monkeypatch.setattr(_rag_inflight, "time", clock)
    _clear()
    client = _ticket_client(monkeypatch)
    gate = threading.Event()
    t_ok = admit_search("b-ok", lambda: {"status": "ok"})
    t_ok.wait()
    t_fail = admit_search("b-fail", lambda: {"error": "x", "retryable": True})
    t_fail.wait()
    t_wall = admit_search("b-wall", lambda: gate.wait(60) or {"status": "ok"})
    fin_ok = _rag_inflight._by_id[t_ok.search_id].finished_at
    fin_fail = _rag_inflight._by_id[t_fail.search_id].finished_at
    adm = _rag_inflight._by_id[t_wall.search_id].admitted_at
    clock.set(fin_ok + RESULT_TTL_S)
    assert _ticket_status(t_ok.search_id, client) == "ok"
    clock.set(fin_fail + 30.0)
    assert _ticket_status(t_fail.search_id, client) == "error"
    clock.set(fin_fail + 30.5)
    assert _ticket_status(t_fail.search_id, client) == "evicted"
    clock.set(adm + MAX_WALL_S - 0.001)
    assert _ticket_status(t_wall.search_id, client) == "in_flight"
    clock.set(adm + MAX_WALL_S)
    assert _ticket_status(t_wall.search_id, client) == "timeout"
    gate.set()
    _clear()


def test_snapshot_raised_future_is_error(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear()

    def _boom():
        raise RuntimeError("backend down")

    ticket = admit_search("raises", _boom)
    with pytest.raises(RuntimeError):
        ticket.wait()
    assert _ticket_status(ticket.search_id, _ticket_client(monkeypatch)) == "error"
    _clear()


def test_snapshot_timeout_after_poll_published(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _InflightClock(50_000.0)
    monkeypatch.setattr(_rag_inflight, "time", clock)
    _clear()
    client = _ticket_client(monkeypatch)
    gate = threading.Event()
    ticket = admit_search("wall-pub", lambda: gate.wait(60) or {"status": "ok"})
    entry = _rag_inflight._by_id[ticket.search_id]
    clock.set(entry.admitted_at + MAX_WALL_S + 1.0)
    assert ticket.wait()["status"] == "timeout"  # poll publishes the wall timeout
    assert entry.future.done()
    assert _ticket_status(ticket.search_id, client) == "timeout"
    gate.set()
    _clear()


def test_snapshot_tombstone_present_is_evicted(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _InflightClock(60_000.0)
    monkeypatch.setattr(_rag_inflight, "time", clock)
    _clear()
    client = _ticket_client(monkeypatch)
    ticket = admit_search("tomb-present", lambda: {"status": "ok"})
    ticket.wait()
    fin = _rag_inflight._by_id[ticket.search_id].finished_at
    clock.set(fin + RESULT_TTL_S + 1.0)
    with pytest.raises(UnknownSearchError):  # poll prunes and writes the tombstone
        attach_search(ticket.search_id)
    assert ticket.search_id in _rag_inflight._evicted
    assert _ticket_status(ticket.search_id, client) == "evicted" == _poll_status(ticket.search_id)
    _clear()