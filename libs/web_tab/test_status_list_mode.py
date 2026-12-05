"""List-mode web-tab status index (read-only, bounded)."""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field

import pytest
from agent_bus_store.db import create_thread, init_db, insert_turn
from agent_bus_store.db.connection import connect
from agent_bus_store.db.endpoint_subscriptions import subscribe_endpoint

from web_tab.cdp_port import RecordingCdpPort
from web_tab.status_list import build_status_list_report
from web_tab.status_list_sources import (
    ListBudgetExceeded,
    enumerate_house_agent_tab_index_pairs,
)


@dataclass
class _CountingCdpPort(RecordingCdpPort):
    list_calls: list[str] = field(default_factory=list)

    def list_tabs(self, *, cdp_url: str) -> dict:
        self.list_calls.append(cdp_url)
        return super().list_tabs(cdp_url=cdp_url)


@pytest.fixture()
def db(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_BUS_DB_PATH", str(tmp_path / "bus.db"))
    init_db()


def _thread(slug: str) -> str:
    detail = create_thread(thread_id=None, slug=slug)
    assert detail is not None
    return str(detail["id"])


def _turn(thread: str) -> tuple[int, int]:
    post_id, _ts, post_n, _c = insert_turn(
        thread=thread,
        from_agent="cursor",
        to_agent="grok-bot",
        subject="x",
        body="x",
    )
    return post_id, post_n


def _ledger_row(agent: str, thread_id: str, turn_id: int, turn_number: int) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO endpoint_wake_ledger "
            "(agent, thread_id, turn_id, turn_number, state) VALUES (?,?,?,?,'delivered')",
            (agent, thread_id, turn_id, turn_number),
        )


def _subscribe(agent: str, thread_scope: str, agent_id: str) -> None:
    subscribe_endpoint(
        agent=agent,
        thread_scope=thread_scope,
        surface="cursor",
        display="8",
        title=f"{thread_scope} test",
        agent_id=agent_id,
        bound_by="test",
    )


@pytest.mark.asyncio
@pytest.mark.offline
async def test_list_mode_fixture_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    pairs = [("21342", "orion"), ("21352", "orion")]

    def _enum(**_kw: object) -> list[tuple[str, str]]:
        return list(pairs)

    def _scope(house_id: str, agent: str) -> dict:
        if house_id == "21342":
            return {
                "binding_state": "bound",
                "url": "https://chatgpt.com/c/abc",
                "conversation_id": "abc",
                "binding_row_id": 3454,
                "cdp_url": "http://127.0.0.1:9342",
            }
        return {
            "binding_state": "unbound",
            "url": None,
            "conversation_id": None,
            "binding_row_id": None,
            "cdp_url": None,
        }

    def _wake(house_id: str, agent: str) -> dict:
        if house_id == "21342":
            return {"state": "unbound"}
        return {"state": "bound", "current": {"actuation": {"conversation_id": "xyz"}}}

    def _attest(house_id: str, agent: str) -> dict:
        return {
            "available": True,
            "turn": {
                "turn_number": 339 if house_id == "21342" else 1,
                "created_at": "2026-11-01T18:47:51Z",
            },
        }

    def _ledger(house_id: str, agent: str):
        if house_id == "21342":
            delivered = {
                "wake_id": "w-del",
                "reason": 'paste_receipt:{"conversation_id":"abc","delivered":true}',
                "created_at": "2026-10-31 02:41:00",
            }
            refused = {
                "state": "refused",
                "reason": "conversation_missing",
                "created_at": "2026-11-01 18:31:00",
            }
            return delivered, refused
        return None, None

    monkeypatch.setattr(
        "web_tab.status_list_sources._read_agent_scope_binding",
        _scope,
    )
    monkeypatch.setattr(
        "web_tab.status_list_sources._wake_ledger_snapshots",
        _ledger,
    )
    port = _CountingCdpPort(
        tabs=[{"id": "t1", "url": "https://chatgpt.com/c/abc", "title": ""}],
        reachable=True,
    )
    report = await build_status_list_report(
        pair_enumerator=_enum,
        binding_resolver=_wake,
        attestation_reader=_attest,
        port=port,
    )
    assert report["ok"] is True
    assert report["plane"] == "index"
    assert report["scanned"] == 2
    assert report["truncated"] is None
    row = next(r for r in report["rows"] if r["house_id"] == "21342")
    assert row["agent_scope_binding_state"] == "bound"
    assert row["wake_resolve_state"] == "unbound"
    assert row["binding_row_id"] == 3454
    assert row["surface"] == "chatgpt"
    assert row["newest_delivered_wake"]["conversation_id"] == "abc"
    assert row["newest_non_delivered_wake"]["state"] == "refused"
    assert row["last_attested_turn"] == 339
    assert row["tab_open"] is True


@pytest.mark.asyncio
@pytest.mark.offline
async def test_list_mode_surface_filter(monkeypatch: pytest.MonkeyPatch) -> None:
    def _enum(**_kw: object) -> list[tuple[str, str]]:
        return [("1", "orion"), ("2", "orion")]

    def _scope(house_id: str, agent: str) -> dict:
        if house_id == "1":
            return {
                "binding_state": "bound",
                "url": "https://chatgpt.com/c/a",
                "conversation_id": "a",
                "binding_row_id": 1,
                "cdp_url": "http://127.0.0.1:9342",
            }
        return {
            "binding_state": "unbound",
            "url": "https://claude.ai/chat/xyz",
            "conversation_id": None,
            "binding_row_id": 2,
            "cdp_url": "http://127.0.0.1:9343",
        }

    monkeypatch.setattr("web_tab.status_list_sources._read_agent_scope_binding", _scope)
    monkeypatch.setattr(
        "web_tab.status_list_sources._wake_ledger_snapshots", lambda h, a: (None, None)
    )
    port = RecordingCdpPort(reachable=True)
    report = await build_status_list_report(
        pair_enumerator=_enum,
        surface_filter="chatgpt",
        port=port,
        binding_resolver=lambda h, a: None,
        attestation_reader=lambda h, a: {"available": False, "turn": None},
    )
    assert [r["house_id"] for r in report["rows"]] == ["1"]


@pytest.mark.asyncio
@pytest.mark.offline
async def test_list_mode_cdp_unreachable_tab_open_null(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "web_tab.status_list_sources.enumerate_house_agent_tab_index_pairs",
        lambda **_kw: [("99", "orion")],
    )
    monkeypatch.setattr(
        "web_tab.status_list_sources._read_agent_scope_binding",
        lambda h, a: {
            "binding_state": "bound",
            "url": "https://chatgpt.com/c/open-me",
            "conversation_id": "open-me",
            "binding_row_id": 9,
            "cdp_url": "http://127.0.0.1:9342",
        },
    )
    monkeypatch.setattr(
        "web_tab.status_list_sources._wake_ledger_snapshots",
        lambda h, a: (None, None),
    )
    port = RecordingCdpPort(reachable=False, list_error="URLError")
    report = await build_status_list_report(
        port=port,
        binding_resolver=lambda h, a: None,
        attestation_reader=lambda h, a: {"available": False, "turn": None},
    )
    assert report["rows"][0]["tab_open"] is None


@pytest.mark.asyncio
@pytest.mark.offline
async def test_list_mode_row_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    pairs = [(str(i), "orion") for i in range(55)]

    monkeypatch.setattr(
        "web_tab.status_list_sources._read_agent_scope_binding",
        lambda h, a: {
            "binding_state": "unbound",
            "url": None,
            "conversation_id": None,
            "binding_row_id": None,
            "cdp_url": "http://127.0.0.1:9342",
        },
    )
    monkeypatch.setattr(
        "web_tab.status_list_sources._wake_ledger_snapshots",
        lambda h, a: (None, None),
    )
    port = RecordingCdpPort(reachable=True)
    report = await build_status_list_report(
        pair_enumerator=lambda **_kw: pairs,
        port=port,
        row_cap=50,
        binding_resolver=lambda h, a: None,
        attestation_reader=lambda h, a: {"available": False, "turn": None},
    )
    assert report["scanned"] == 50
    assert report["count"] == 50
    assert report["truncated"] == {"reason": "cap"}


@pytest.mark.asyncio
@pytest.mark.offline
async def test_list_mode_one_cdp_list_per_distinct_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _enum(**_kw: object) -> list[tuple[str, str]]:
        return [("1", "a"), ("2", "b"), ("3", "c")]

    def _scope(house_id: str, agent: str) -> dict:
        cdp = "http://127.0.0.1:9342" if house_id != "3" else "http://127.0.0.1:9999"
        return {
            "binding_state": "bound",
            "url": f"https://chatgpt.com/c/{house_id}",
            "conversation_id": house_id,
            "binding_row_id": int(house_id),
            "cdp_url": cdp,
        }

    monkeypatch.setattr("web_tab.status_list_sources._read_agent_scope_binding", _scope)
    monkeypatch.setattr(
        "web_tab.status_list_sources._wake_ledger_snapshots", lambda h, a: (None, None)
    )
    port = _CountingCdpPort(reachable=True)
    await build_status_list_report(
        pair_enumerator=_enum,
        port=port,
        binding_resolver=lambda h, a: None,
        attestation_reader=lambda h, a: {"available": False, "turn": None},
    )
    assert sorted(set(port.list_calls)) == [
        "http://127.0.0.1:9342",
        "http://127.0.0.1:9999",
    ]
    assert len(port.list_calls) == 2


@pytest.mark.asyncio
@pytest.mark.offline
async def test_list_mode_cap_bounds_reader_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str]] = []

    def _scope(house_id: str, agent: str) -> dict:
        calls.append((house_id, agent))
        return {
            "binding_state": "unbound",
            "url": None,
            "conversation_id": None,
            "binding_row_id": None,
            "cdp_url": "http://127.0.0.1:9342",
        }

    pairs = [(str(i), "orion") for i in range(10_000)]
    monkeypatch.setattr("web_tab.status_list_sources._read_agent_scope_binding", _scope)
    monkeypatch.setattr(
        "web_tab.status_list_sources._wake_ledger_snapshots", lambda h, a: (None, None)
    )
    report = await build_status_list_report(
        pair_enumerator=lambda **_kw: pairs,
        row_cap=5,
        port=RecordingCdpPort(reachable=True),
        binding_resolver=lambda h, a: None,
        attestation_reader=lambda h, a: {"available": False, "turn": None},
    )
    assert len(calls) == 5
    assert report["count"] == 5
    assert report["scanned"] == 5
    assert report["truncated"] == {"reason": "cap"}


@pytest.mark.asyncio
@pytest.mark.offline
async def test_list_mode_surface_filter_cap_after_filter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pairs = [(str(i), "orion") for i in range(100)]

    def _scope(house_id: str, agent: str) -> dict:
        if house_id == "60":
            return {
                "binding_state": "bound",
                "url": "https://chatgpt.com/c/x",
                "conversation_id": "x",
                "binding_row_id": 60,
                "cdp_url": "http://127.0.0.1:9342",
            }
        return {
            "binding_state": "unbound",
            "url": "https://claude.ai/chat/y",
            "conversation_id": None,
            "binding_row_id": int(house_id) if house_id.isdigit() else None,
            "cdp_url": "http://127.0.0.1:9342",
        }

    monkeypatch.setattr("web_tab.status_list_sources._read_agent_scope_binding", _scope)
    monkeypatch.setattr(
        "web_tab.status_list_sources._wake_ledger_snapshots", lambda h, a: (None, None)
    )
    report = await build_status_list_report(
        pair_enumerator=lambda **_kw: pairs,
        surface_filter="chatgpt",
        row_cap=1,
        port=RecordingCdpPort(reachable=True),
        binding_resolver=lambda h, a: None,
        attestation_reader=lambda h, a: {"available": False, "turn": None},
    )
    assert [r["house_id"] for r in report["rows"]] == ["60"]
    assert report["scanned"] == 61
    assert report["truncated"] == {"reason": "cap"}


@pytest.mark.asyncio
@pytest.mark.offline
async def test_list_mode_budget_partial(monkeypatch: pytest.MonkeyPatch) -> None:
    pairs = [(str(i), "orion") for i in range(50)]
    read_n = {"n": 0}

    def _scope(house_id: str, agent: str) -> dict:
        read_n["n"] += 1
        return {
            "binding_state": "unbound",
            "url": None,
            "conversation_id": None,
            "binding_row_id": None,
            "cdp_url": "http://127.0.0.1:9342",
        }

    t0 = 1000.0
    clock_calls = {"n": 0}

    def fake_clock() -> float:
        clock_calls["n"] += 1
        if read_n["n"] >= 3:
            return t0 + 31.0
        return t0

    monkeypatch.setattr("web_tab.status_list_sources._read_agent_scope_binding", _scope)
    monkeypatch.setattr(
        "web_tab.status_list_sources._wake_ledger_snapshots", lambda h, a: (None, None)
    )
    report = await build_status_list_report(
        pair_enumerator=lambda **_kw: pairs,
        clock=fake_clock,
        port=RecordingCdpPort(reachable=True),
        binding_resolver=lambda h, a: None,
        attestation_reader=lambda h, a: {"available": False, "turn": None},
    )
    assert report["ok"] is True
    assert report["count"] <= 3
    assert report["truncated"] == {"reason": "budget"}


@pytest.mark.asyncio
@pytest.mark.offline
async def test_list_mode_reads_off_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    loop_tid = threading.get_ident()
    enum_tid: list[int] = []
    row_tid: list[int] = []

    def _enum(**_kw: object) -> list[tuple[str, str]]:
        enum_tid.append(threading.get_ident())
        return [("1", "orion")]

    def _scope(house_id: str, agent: str) -> dict:
        row_tid.append(threading.get_ident())
        return {
            "binding_state": "unbound",
            "url": None,
            "conversation_id": None,
            "binding_row_id": None,
            "cdp_url": "http://127.0.0.1:9342",
        }

    monkeypatch.setattr("web_tab.status_list_sources._read_agent_scope_binding", _scope)
    monkeypatch.setattr(
        "web_tab.status_list_sources._wake_ledger_snapshots", lambda h, a: (None, None)
    )
    await build_status_list_report(
        pair_enumerator=_enum,
        port=RecordingCdpPort(reachable=True),
        binding_resolver=lambda h, a: None,
        attestation_reader=lambda h, a: {"available": False, "turn": None},
    )
    assert enum_tid and enum_tid[0] != loop_tid
    assert row_tid and row_tid[0] != loop_tid


@pytest.mark.asyncio
@pytest.mark.offline
async def test_list_mode_tab_phase_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    import web_tab.status_list as status_list_mod

    monkeypatch.setattr(status_list_mod, "_LIST_TAB_PHASE_S", 0.1)

    class _SlowPort(RecordingCdpPort):
        def list_tabs(self, *, cdp_url: str) -> dict:
            time.sleep(0.5)
            return super().list_tabs(cdp_url=cdp_url)

    monkeypatch.setattr(
        "web_tab.status_list_sources.enumerate_house_agent_tab_index_pairs",
        lambda **_kw: [("1", "orion")],
    )
    monkeypatch.setattr(
        "web_tab.status_list_sources._read_agent_scope_binding",
        lambda h, a: {
            "binding_state": "bound",
            "url": "https://chatgpt.com/c/x",
            "conversation_id": "x",
            "binding_row_id": 1,
            "cdp_url": "http://127.0.0.1:9342",
        },
    )
    monkeypatch.setattr(
        "web_tab.status_list_sources._wake_ledger_snapshots",
        lambda h, a: (None, None),
    )
    t0 = time.monotonic()
    report = await build_status_list_report(
        port=_SlowPort(reachable=True),
        binding_resolver=lambda h, a: None,
        attestation_reader=lambda h, a: {"available": False, "turn": None},
    )
    elapsed = time.monotonic() - t0
    assert elapsed < 0.45
    assert report["rows"][0]["tab_open"] is None


def test_enumerate_order_filter_dedup(
    db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    h_a = _thread("h-a")
    h_b = _thread("h-b")
    h_c = _thread("h-c")
    h_d = _thread("h-d")
    h_e = _thread("h-e")
    h_f = _thread("h-f")
    thread_for_turn = _thread("turn-host")
    turn_id, turn_number = _turn(thread_for_turn)

    _ledger_row("orion", h_a, turn_id, turn_number)
    with connect() as conn:
        conn.execute(
            "INSERT INTO endpoint_wake_ledger (agent, thread_id, turn_id, turn_number, state) "
            "VALUES (?,?,?,?,'delivered')",
            ("vega", h_b, turn_id, turn_number),
        )
        conn.execute(
            "INSERT INTO endpoint_wake_ledger (agent, thread_id, turn_id, turn_number, state) "
            "VALUES (?,?,?,?,'delivered')",
            ("orion", h_c, turn_id, turn_number),
        )

    _subscribe("orion", h_a, "aid-a")
    _subscribe("orion", h_d, "aid-d")
    with connect() as conn:
        conn.execute(
            "UPDATE agent_endpoint_subscriptions SET home_house_id=? "
            "WHERE id=(SELECT MAX(id) FROM agent_endpoint_subscriptions)",
            (h_e,),
        )
    _subscribe("vega", h_f, "aid-f")

    unfiltered = enumerate_house_agent_tab_index_pairs()
    assert unfiltered == [
        (h_c, "orion"),
        (h_b, "vega"),
        (h_a, "orion"),
        (h_f, "vega"),
        (h_d, "orion"),
        (h_e, "orion"),
    ]

    executed: list[tuple[str, tuple]] = []

    @contextmanager
    def _recording_connect(*_a, **_k):
        with connect() as real:

            class _Proxy:
                def execute(self, sql, params=()):
                    executed.append((sql, params))
                    return real.execute(sql, params)

                def __getattr__(self, name):
                    return getattr(real, name)

            yield _Proxy()

    monkeypatch.setattr("agent_bus_store.db.connection.connect", _recording_connect)
    filtered = enumerate_house_agent_tab_index_pairs(agent="orion")
    assert filtered == [
        (h_c, "orion"),
        (h_a, "orion"),
        (h_d, "orion"),
        (h_e, "orion"),
    ]
    orion_params = [p for _sql, p in executed if p == ("orion",)]
    assert len(orion_params) >= 2


def test_enumerate_progress_handler_interrupts_and_clears(
    db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    thread_for_turn = _thread("bulk-turn")
    turn_id, turn_number = _turn(thread_for_turn)
    rows = [("orion", f"h-{i:04d}", turn_id, turn_number) for i in range(2000)]
    with connect() as conn:
        conn.executemany(
            "INSERT INTO endpoint_wake_ledger (agent, thread_id, turn_id, turn_number, state) "
            "VALUES (?,?,?,?,'delivered')",
            rows,
        )

    handler_calls: list[tuple] = []

    @contextmanager
    def _proxy_connect(*_a, **_k):
        with connect() as real:

            class _Proxy:
                def set_progress_handler(self, fn, n):
                    handler_calls.append((fn, n))
                    return real.set_progress_handler(fn, n)

                def __getattr__(self, name):
                    return getattr(real, name)

            yield _Proxy()

    monkeypatch.setattr("agent_bus_store.db.connection.connect", _proxy_connect)

    def clock() -> float:
        return 100.0

    deadline = 99.0
    with pytest.raises(ListBudgetExceeded):
        enumerate_house_agent_tab_index_pairs(deadline=deadline, clock=clock)
    assert handler_calls[:2] == [(handler_calls[0][0], 1000), (None, 0)]
    fn = handler_calls[0][0]
    assert fn is not None
    assert fn() == 1

    def future_clock() -> float:
        return 50.0

    assert (
        enumerate_house_agent_tab_index_pairs(deadline=200.0, clock=future_clock) != []
    )


def test_enumerate_operational_error_not_budget(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_db = tmp_path / "empty.db"
    empty_db.write_bytes(b"")
    monkeypatch.setenv("AGENT_BUS_DB_PATH", str(empty_db))
    out = enumerate_house_agent_tab_index_pairs(
        deadline=time.monotonic() + 60.0, clock=time.monotonic
    )
    assert out == []


@pytest.mark.asyncio
@pytest.mark.offline
async def test_list_mode_cap_may_have_more(monkeypatch: pytest.MonkeyPatch) -> None:
    pairs = [("0", "orion"), ("1", "orion"), ("2", "orion")]
    calls: list[tuple[str, str]] = []

    def _scope(house_id: str, agent: str) -> dict:
        calls.append((house_id, agent))
        if house_id == "0":
            return {
                "binding_state": "bound",
                "url": "https://chatgpt.com/c/a",
                "conversation_id": "a",
                "binding_row_id": 0,
                "cdp_url": "http://127.0.0.1:9342",
            }
        return {
            "binding_state": "unbound",
            "url": "https://claude.ai/chat/z",
            "conversation_id": None,
            "binding_row_id": int(house_id),
            "cdp_url": "http://127.0.0.1:9342",
        }

    monkeypatch.setattr("web_tab.status_list_sources._read_agent_scope_binding", _scope)
    monkeypatch.setattr(
        "web_tab.status_list_sources._wake_ledger_snapshots", lambda h, a: (None, None)
    )
    report = await build_status_list_report(
        pair_enumerator=lambda **_kw: pairs,
        surface_filter="chatgpt",
        row_cap=1,
        port=RecordingCdpPort(reachable=True),
        binding_resolver=lambda h, a: None,
        attestation_reader=lambda h, a: {"available": False, "turn": None},
    )
    assert [r["house_id"] for r in report["rows"]] == ["0"]
    assert report["scanned"] == 1
    assert report["truncated"] == {"reason": "cap"}
    assert len(calls) == 1

    calls.clear()
    report2 = await build_status_list_report(
        pair_enumerator=lambda **_kw: [("0", "orion")],
        surface_filter="chatgpt",
        row_cap=1,
        port=RecordingCdpPort(reachable=True),
        binding_resolver=lambda h, a: None,
        attestation_reader=lambda h, a: {"available": False, "turn": None},
    )
    assert report2["truncated"] is None
