"""cursor-sdk worker dispatch read_only (F1: forward false default)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from systems.frontier_consult.cursor_sdk_worker_dispatch import (
    dispatch_cursor_sdk_worker,
    dispatch_cursor_sdk_worker_message,
)


@pytest.mark.asyncio
async def test_stargate_omitted_still_forwards_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression pin: default read_only=False must still appear on the GIW payload."""
    captured: list[dict[str, object]] = []

    async def _post(_url: str, *, json: dict[str, object]) -> MagicMock:
        captured.append(json)
        resp = MagicMock()
        resp.status_code = 200
        resp.text = "{}"
        resp.json.return_value = {"admitted": True}
        return resp

    client = AsyncMock()
    client.post = _post
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)

    monkeypatch.setattr(
        "systems.frontier_consult.cursor_sdk_worker_dispatch.make_async_client",
        lambda *_a, **_k: client,
    )
    monkeypatch.setattr(
        "systems.frontier_consult.cursor_sdk_worker_dispatch.worker_base_url",
        lambda: "http://worker.test",
    )

    ok, _detail = await dispatch_cursor_sdk_worker(
        request_id="req-default-false",
        thread_id="thread-1",
        model="composer-2.5",
        execution_id="exec-1",
        packet_path="tmp/packet.md",
        handoff_contract="consult",
        dispatch_id="disp-default",
        lane="B",
    )
    assert ok is True
    assert captured[0]["read_only"] is False


@pytest.mark.parametrize("read_only", [True, False])
@pytest.mark.asyncio
async def test_payload_forwards_true_and_false(
    monkeypatch: pytest.MonkeyPatch, read_only: bool
) -> None:
    captured: list[dict[str, object]] = []

    async def _post(_url: str, *, json: dict[str, object]) -> MagicMock:
        captured.append(json)
        resp = MagicMock()
        resp.status_code = 200
        resp.text = "{}"
        resp.json.return_value = {"admitted": True}
        return resp

    client = AsyncMock()
    client.post = _post
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)

    monkeypatch.setattr(
        "systems.frontier_consult.cursor_sdk_worker_dispatch.make_async_client",
        lambda *_a, **_k: client,
    )
    monkeypatch.setattr(
        "systems.frontier_consult.cursor_sdk_worker_dispatch.worker_base_url",
        lambda: "http://worker.test",
    )

    ok, _detail = await dispatch_cursor_sdk_worker_message(
        request_id="req-ro",
        thread_id="thread-1",
        model="composer-2.5",
        message="hi",
        execution_id="exec-1",
        handoff_contract="freeform",
        dispatch_id="disp-ro",
        read_only=read_only,
    )
    assert ok is True
    assert captured[0]["read_only"] is read_only
