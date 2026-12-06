"""Unit tests for manage.started observation emit + retry."""

from __future__ import annotations

from typing import Any

import pytest

from scripts.model_manager import observation_event as oe
from scripts.model_manager.ui import manage_started_observability as mso


def test_build_manage_started_payload_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        mso,
        "process_start",
        lambda _pid: {
            "kind": "host_proc_start",
            "value_utc": "2026-01-01T00:00:00+00:00",
            "granularity_s": 1.0,
            "clock_domain": "host_proc",
            "error": None,
        },
    )
    monkeypatch.setattr(mso, "resolve_code_version", lambda: "a" * 40)
    payload = mso.build_manage_started_payload(
        pid=4242, handover_armed=True, ingest_attempts=1
    )
    assert payload["pid"] == {"value": 4242, "read_from": "os.getpid"}
    assert payload["process_start"]["read_from"] == mso._PROCESS_START_READ_FROM
    assert payload["code_version"]["read_from"] == "deploy_identity.resolve_code_version"
    assert payload["code_version"]["denotes"] == "import_sealed_git_ancestry_label"
    assert payload["code_version"]["value"] == "a" * 40
    assert payload["code_version"]["error"] is None
    assert payload["manage_sock"] == {
        "bound": True,
        "read_from": "ManageAPIServer.start returned",
    }
    assert payload["handover_armed"] is True
    assert payload["ingest_attempts"] == 1


def test_build_manage_started_payload_unknown_code_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        mso,
        "process_start",
        lambda _pid: {
            "kind": "host_proc_start",
            "value_utc": None,
            "granularity_s": 1.0,
            "clock_domain": "host_proc",
            "error": "proc_start_unavailable",
        },
    )
    monkeypatch.setattr(mso, "resolve_code_version", lambda: "unknown")
    payload = mso.build_manage_started_payload(
        pid=1, handover_armed=False, ingest_attempts=2
    )
    assert payload["code_version"]["value"] is None
    assert payload["code_version"]["error"] == "unknown"


@pytest.mark.asyncio
async def test_emit_manage_started_returns_false_when_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(oe, "_live_events_publish_disabled", lambda: True)
    ok = await oe.emit_manage_started({"ingest_attempts": 1})
    assert ok is False


@pytest.mark.asyncio
async def test_announce_manage_started_stops_on_first_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[int] = []

    async def _emit(payload: dict[str, Any]) -> bool:
        calls.append(int(payload["ingest_attempts"]))
        return True

    async def _no_sleep(_s: float) -> None:
        raise AssertionError("sleep must not run after success")

    monkeypatch.setattr(mso, "emit_manage_started", _emit)
    monkeypatch.setattr(
        mso,
        "build_manage_started_payload",
        lambda **kw: {"ingest_attempts": kw["ingest_attempts"]},
    )
    await mso.announce_manage_started(handover_armed=False, sleep=_no_sleep)
    assert calls == [1]


@pytest.mark.asyncio
async def test_announce_manage_started_retries_until_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    outcomes = iter([False, False, True])
    sleep_calls: list[float] = []
    clock = [0.0]

    async def _emit(_payload: dict[str, Any]) -> bool:
        return next(outcomes)

    async def _sleep(delay: float) -> None:
        sleep_calls.append(delay)
        clock[0] += delay

    monkeypatch.setattr(mso, "emit_manage_started", _emit)
    monkeypatch.setattr(mso, "build_manage_started_payload", lambda **_kw: {})
    await mso.announce_manage_started(
        handover_armed=False,
        sleep=_sleep,
        monotonic=lambda: clock[0],
    )
    assert sleep_calls == [
        mso._MANAGE_STARTED_RETRY_INTERVAL_S,
        mso._MANAGE_STARTED_RETRY_INTERVAL_S,
    ]


@pytest.mark.asyncio
async def test_announce_manage_started_gives_up_after_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    emit_calls = 0
    clock = [0.0]

    async def _emit(_payload: dict[str, Any]) -> bool:
        nonlocal emit_calls
        emit_calls += 1
        return False

    async def _sleep(delay: float) -> None:
        clock[0] += delay

    monkeypatch.setattr(mso, "emit_manage_started", _emit)
    monkeypatch.setattr(mso, "build_manage_started_payload", lambda **_kw: {})
    await mso.announce_manage_started(
        handover_armed=False,
        sleep=_sleep,
        monotonic=lambda: clock[0],
    )
    assert emit_calls == 30
    assert clock[0] == mso._MANAGE_STARTED_RETRY_MAX_S


@pytest.mark.asyncio
async def test_announce_manage_started_swallows_payload_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom(**_kw: object) -> dict[str, object]:
        raise RuntimeError("payload build failed")

    monkeypatch.setattr(mso, "build_manage_started_payload", _boom)
    await mso.announce_manage_started(handover_armed=False)
