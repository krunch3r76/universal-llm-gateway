"""Unit tests for manage.started observation emit + retry."""

from __future__ import annotations

import ast
import asyncio
import json
import logging
import tempfile
from pathlib import Path
from typing import Any

import pytest

from scripts.model_manager import observation_event as oe
from scripts.model_manager.ui import manage_started_observability as mso

_APP_PY = Path(__file__).resolve().parents[1] / "app.py"


def _app_class_methods() -> dict[str, ast.AsyncFunctionDef]:
    tree = ast.parse(_APP_PY.read_text())
    methods: dict[str, ast.AsyncFunctionDef] = {}
    for node in tree.body:
        if not isinstance(node, ast.ClassDef) or node.name != "ModelManagerApp":
            continue
        for item in node.body:
            if isinstance(item, ast.AsyncFunctionDef):
                methods[item.name] = item
    if "_start_bound_loops" not in methods:
        raise AssertionError("_start_bound_loops not found in app.py")
    return methods


def _announce_manage_started_call_sites(tree: ast.AST) -> list[ast.Call]:
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "announce_manage_started"
    ]


def _keyword_constant(call: ast.Call, name: str) -> object | None:
    for kw in call.keywords:
        if kw.arg == name and isinstance(kw.value, ast.Constant):
            return kw.value.value
    return None


@pytest.mark.offline
def test_start_bound_loops_run_worker_announces_with_exit_on_error_false() -> None:
    """Structural guard: announce worker must not default exit_on_error=True."""
    methods = _app_class_methods()
    start_fn = methods["_start_bound_loops"]
    run_worker_calls = [
        node
        for node in ast.walk(start_fn)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "run_worker"
    ]
    assert len(run_worker_calls) == 1
    worker_call = run_worker_calls[0]
    assert worker_call.args, "run_worker must pass announce_manage_started coroutine"
    announce_call = worker_call.args[0]
    assert isinstance(announce_call, ast.Call)
    assert isinstance(announce_call.func, ast.Name)
    assert announce_call.func.id == "announce_manage_started"
    assert _keyword_constant(worker_call, "exit_on_error") is False

    app_tree = ast.parse(_APP_PY.read_text())
    announce_sites = _announce_manage_started_call_sites(app_tree)
    assert len(announce_sites) == 1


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
async def test_emit_manage_started_true_after_real_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    received: list[bytes] = []
    served = asyncio.Event()

    async def _handle(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        received.append(await reader.readline())
        writer.close()
        await writer.wait_closed()
        served.set()

    tmp = tempfile.mkdtemp(dir="/tmp")
    sock_path = str(Path(tmp) / "events.sock")
    server = await asyncio.start_unix_server(_handle, path=sock_path)
    try:
        monkeypatch.setenv("ULG_EVENTS_ENABLE", "1")
        monkeypatch.delenv("ULG_EVENTS_DISABLED", raising=False)
        monkeypatch.setattr(oe, "_EVENTS_SOCK", sock_path)
        ok = await oe.emit_manage_started({"ingest_attempts": 1})
        await asyncio.wait_for(served.wait(), timeout=2.0)
        assert ok is True
        assert len(received) == 1
        event = json.loads(received[0].decode())
        assert event["signal"] == "manage.started"
    finally:
        server.close()
        await server.wait_closed()
        Path(sock_path).unlink(missing_ok=True)
        Path(tmp).rmdir()


@pytest.mark.asyncio
async def test_emit_manage_started_false_when_socket_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ULG_EVENTS_ENABLE", "1")
    monkeypatch.setattr(
        oe,
        "_EVENTS_SOCK",
        "/tmp/manage-started-missing-events.sock",
    )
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
    caplog: pytest.LogCaptureFixture,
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
    with caplog.at_level(logging.WARNING, logger=mso.__name__):
        await mso.announce_manage_started(
            handover_armed=False,
            sleep=_sleep,
            monotonic=lambda: clock[0],
        )
    assert emit_calls == 30
    assert clock[0] == mso._MANAGE_STARTED_RETRY_MAX_S
    assert (
        sum(
            1
            for r in caplog.records
            if r.name == mso.__name__ and r.levelno == logging.WARNING
        )
        == 1
    )


@pytest.mark.asyncio
async def test_announce_manage_started_swallows_payload_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom(**_kw: object) -> dict[str, object]:
        raise RuntimeError("payload build failed")

    monkeypatch.setattr(mso, "build_manage_started_payload", _boom)
    await mso.announce_manage_started(handover_armed=False)