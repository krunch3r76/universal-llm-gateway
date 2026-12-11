"""team_dispatch read_only param — MCP registration, validation, and relay body."""

from __future__ import annotations

import asyncio
import inspect
import json
from typing import Any, get_args, get_type_hints
from unittest.mock import patch

import httpx
import pytest
from pydantic.fields import FieldInfo

from tools.frontier import register_frontier_tools
from tools.test_frontier_registration import _ToolNameRecorder

A2_2_READ_ONLY_DESCRIPTION = (
    "Request a read-only dispatch (read_only=true): exempt from the write lease, "
    "the SDK file-mutation tools are removed from the agent's toolset and gateway "
    "MCP tools outside the read-only allow-list are refused before they run, with "
    "no other MCP servers declared in the dispatch HOME (tool-level enforcement, "
    "todo:dispatch-read-only-mutation-prevention-verify). Shell is not restricted "
    "(shell access is unresolved), web fetch and search are not restricted, and "
    "there is no sandbox or filesystem isolation. Omitted is forwarded as false "
    "(unchanged default). true is refused for contract=implement (422 "
    "persona_violation, field read_only). Not a conversation mode; sdk_mode is not "
    "exposed."
)


def _team_dispatch_fn():
    recorder = _ToolNameRecorder()
    register_frontier_tools(recorder)
    return recorder.functions["team_dispatch"]


def test_schema_advertises_read_only_boolean() -> None:
    sig = inspect.signature(_team_dispatch_fn())
    assert "read_only" in sig.parameters
    param = sig.parameters["read_only"]
    assert param.default is None
    hint = get_type_hints(_team_dispatch_fn(), include_extras=True)["read_only"]
    inner = get_args(hint)[0]
    assert get_args(inner) == (bool, type(None))
    field_infos = [a for a in get_args(hint) if isinstance(a, FieldInfo)]
    assert field_infos
    assert (field_infos[0].description or "") == A2_2_READ_ONLY_DESCRIPTION


def test_schema_has_no_sdk_mode_or_conversation_mode() -> None:
    sig = inspect.signature(_team_dispatch_fn())
    assert "sdk_mode" not in sig.parameters
    assert "conversation_mode" not in sig.parameters


@pytest.mark.parametrize("read_only", [True, False])
def test_generate_false_and_true_forwarded(read_only: bool) -> None:
    team_dispatch_fn = _team_dispatch_fn()
    relay_calls: list[dict[str, Any]] = []

    async def _fake_relay(
        *, endpoint: str, body: dict[str, Any], record_prefix: str
    ) -> dict[str, Any]:
        relay_calls.append({"endpoint": endpoint, "body": body})
        return {"execution_id": "exec-ro", "dispatch_id": "disp-ro"}

    with (
        patch("tools.frontier._relay", side_effect=_fake_relay),
        patch("tools.frontier.record", side_effect=lambda *_a, **_k: None),
    ):
        asyncio.run(
            team_dispatch_fn(
                op="generate",
                seat="cursor-sdk",
                contract="freeform",
                dispatch_thread_id="5777",
                lane="B",
                read_only=read_only,
            )
        )

    assert len(relay_calls) == 1
    assert relay_calls[0]["body"]["read_only"] is read_only


def test_generate_omitted_read_only_absent_from_body() -> None:
    team_dispatch_fn = _team_dispatch_fn()
    relay_calls: list[dict[str, Any]] = []

    async def _fake_relay(
        *, endpoint: str, body: dict[str, Any], record_prefix: str
    ) -> dict[str, Any]:
        relay_calls.append(body)
        return {"execution_id": "exec-omit"}

    with (
        patch("tools.frontier._relay", side_effect=_fake_relay),
        patch("tools.frontier.record", side_effect=lambda *_a, **_k: None),
    ):
        asyncio.run(
            team_dispatch_fn(
                op="generate",
                seat="cursor-sdk",
                contract="freeform",
                dispatch_thread_id="5777",
                lane="B",
            )
        )

    assert "read_only" not in relay_calls[0]


def test_to_thread_forwards_read_only() -> None:
    team_dispatch_fn = _team_dispatch_fn()
    relay_calls: list[dict[str, Any]] = []

    async def _fake_relay(
        *, endpoint: str, body: dict[str, Any], record_prefix: str
    ) -> dict[str, Any]:
        relay_calls.append(body)
        return {"execution_id": "exec-tt"}

    with (
        patch("tools.frontier._relay", side_effect=_fake_relay),
        patch("tools.frontier.record", side_effect=lambda *_a, **_k: None),
    ):
        asyncio.run(
            team_dispatch_fn(
                op="to_thread",
                seat="cursor-sdk",
                contract="freeform",
                dispatch_thread_id="5777",
                thread="12345",
                lane="B",
                read_only=True,
            )
        )

    assert relay_calls[0]["read_only"] is True


def test_read_only_on_claim_op_is_validation_error() -> None:
    team_dispatch_fn = _team_dispatch_fn()
    with patch("tools.frontier._relay") as relay:
        result = asyncio.run(
            team_dispatch_fn(
                op="claim",
                work_key="todo:x",
                thread="1",
                read_only=True,
            )
        )
        relay.assert_not_called()
    assert result.get("field") == "read_only"
    assert result["error"]["code"] == "validation_error"


@pytest.mark.parametrize("read_only", [True, False])
def test_read_only_on_non_sdk_seat_is_validation_error(read_only: bool) -> None:
    team_dispatch_fn = _team_dispatch_fn()
    with patch("tools.frontier._relay") as relay:
        result = asyncio.run(
            team_dispatch_fn(
                op="generate",
                role="reviewer",
                contract="freeform",
                dispatch_thread_id="5777",
                read_only=read_only,
            )
        )
        relay.assert_not_called()
    assert result.get("field") == "read_only"
    assert result["error"]["code"] == "read_only_sdk_only"


def test_read_only_on_non_sdk_seat_to_thread() -> None:
    team_dispatch_fn = _team_dispatch_fn()
    with patch("tools.frontier._relay") as relay:
        result = asyncio.run(
            team_dispatch_fn(
                op="to_thread",
                role="reviewer",
                contract="freeform",
                dispatch_thread_id="5777",
                thread="99",
                read_only=False,
            )
        )
        relay.assert_not_called()
    assert result["error"]["code"] == "read_only_sdk_only"


def test_implement_conflict_envelope_passthrough() -> None:
    """Real-_relay passthrough: MockTransport 422 body has no status_code (A4.3)."""
    team_dispatch_fn = _team_dispatch_fn()
    # Spec A4.3 names this fixture UPSTREAM (constant-case fixture body).
    UPSTREAM = {  # noqa: N806
        "error": {
            "code": "persona_violation",
            "message": "read_only=true is incompatible with contract=implement",
        },
        "field": "read_only",
        "request_id": "req-ro-implement-conflict",
    }
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        assert request.method == "POST"
        assert request.url.path == "/api/v1/team/dispatch"
        body = json.loads(request.content.decode())
        assert body.get("read_only") is True
        # MCP maps caller contract=implement → Stargate wire field job=implement.
        assert body.get("job") == "implement"
        return httpx.Response(422, json=UPSTREAM)

    def fake_make_async_client(base_url: str, timeout: float) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=base_url,
            transport=httpx.MockTransport(handler),
        )

    with (
        patch(
            "tools.frontier.make_async_client",
            side_effect=fake_make_async_client,
        ),
        patch("tools.frontier.record", side_effect=lambda *_a, **_k: None),
    ):
        result = asyncio.run(
            team_dispatch_fn(
                op="generate",
                seat="cursor-sdk",
                contract="implement",
                dispatch_thread_id="5777",
                lane="B",
                source_ref="todo:read-only-conflict-test",
                read_only=True,
            )
        )

    assert result == UPSTREAM
    assert result["error"]["code"] == "persona_violation"
    assert result["field"] == "read_only"
    assert "status_code" not in result
    assert len(calls) == 1
