"""MRTR elicitation for agent_bus op=triage (blueprint E-1)."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import patch

import mcp_types
import pytest
from starlette.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parents[3]
MCP_SERVER_DIR = REPO_ROOT / "services" / "mcp-server"
sys.path.insert(0, str(MCP_SERVER_DIR))
sys.path.insert(0, str(REPO_ROOT / "libs"))
sys.path.insert(0, str(REPO_ROOT / "services" / "universal-stargate"))

os.environ.setdefault("MCP_AUTH_TOKEN", "test-noop")
os.environ.setdefault("MCP_OAUTH_DISABLED", "1")
os.environ["PROJECT_ROOT"] = str(REPO_ROOT)
os.environ["FASTMCP_JSON_RESPONSE"] = "1"

from agent_bus_store.db import (  # noqa: E402
    consume_triage_confirm_token,
    issue_triage_confirm_token,
)
from dual_endpoint_http import (  # noqa: E402
    MCP_CODE_PATH,
    build_dual_endpoint_app,
)
from tools.agent_bus.elicitation import (  # noqa: E402
    _request_declares_form_elicitation,
    request_is_modern_era,
)
from tools.agent_bus.lifecycle import _triage_dispatch  # noqa: E402
from tools.agent_bus.triage_mrtr import (  # noqa: E402
    TRIAGE_CONFIRM_INPUT_KEY,
    triage_arguments_digest,
    triage_dispatch_async,
)

pytestmark = pytest.mark.offline

_MODERN = "2026-07-28"
_LEGACY = "2025-11-25"
_ACCEPT = "application/json, text/event-stream"


PREVIEW_BODY: dict[str, Any] = {
    "candidates": [
        {
            "id": "101",
            "slug": "inbox-a",
            "last_activity_at": "2026-01-01T00:00:00+00:00",
            "unread_count": 2,
        }
    ],
    "total_candidates": 1,
    "capped": False,
    "confirm_token": "tok-preview-abc",
    "expires_at": "2026-01-01T00:10:00+00:00",
}

EXECUTE_BODY: dict[str, Any] = {
    "action": "mark_read",
    "thread_count": 1,
    "marked_read": 3,
    "closed": 0,
    "confirm_token_id": "tok-preview-abc",
}


@dataclass
class _FakeRequestContext:
    meta: dict[str, Any]
    protocol_version: str


@dataclass
class _FakeContext:
    request_context: _FakeRequestContext | None
    _input_responses: mcp_types.InputResponses | None = None
    _request_state: str | None = None

    @property
    def input_responses(self) -> mcp_types.InputResponses | None:
        return self._input_responses

    @property
    def request_state(self) -> str | None:
        return self._request_state


def _modern_meta(*, elicitation_form: bool | None = False) -> dict[str, Any]:
    caps: dict[str, Any] = {}
    if elicitation_form is True:
        caps["elicitation"] = {"form": {}}
    elif elicitation_form is False:
        caps["elicitation"] = {"form": False}
    return {
        "io.modelcontextprotocol/protocolVersion": _MODERN,
        "io.modelcontextprotocol/clientCapabilities": caps,
    }


def _ctx(
    *,
    meta: dict[str, Any] | None,
    protocol: str = _MODERN,
    input_responses: mcp_types.InputResponses | None = None,
    request_state: str | None = None,
) -> _FakeContext:
    rc = _FakeRequestContext(meta=meta or {}, protocol_version=protocol)
    return _FakeContext(
        request_context=rc,
        _input_responses=input_responses,
        _request_state=request_state,
    )


def _relay_side_effect(
    service: str, method: str, path: str, **kwargs: Any
) -> dict[str, Any]:
    _ = service
    body = kwargs.get("body") or {}
    if path != "/threads/triage" or method != "POST":
        return {"error": f"unexpected relay {method} {path}"}
    if body.get("dry_run"):
        return dict(PREVIEW_BODY)
    token = body.get("confirm_token")
    if token == "tok-preview-abc":
        return dict(EXECUTE_BODY)
    if token == "tok-used":
        return {
            "error": "conflict",
            "status_code": 409,
            "detail": {
                "code": "confirm_token_invalid",
                "message": "confirm_token is invalid or already used",
            },
        }
    return {
        "error": "bad request",
        "status_code": 400,
        "detail": {"code": "confirm_token_required"},
    }


def _triage_args(
    *,
    dry_run: bool,
    confirm_token: str | None = None,
    action: str = "mark_read",
    older_than: str = "30d",
    status: str | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "from_agent": "cursor",
        "older_than": older_than,
        "action": action,
        "dry_run": dry_run,
    }
    if confirm_token is not None:
        out["confirm_token"] = confirm_token
    if status is not None:
        out["status"] = status
    return out


def _request_state_for(args: dict[str, Any], *, confirm_token: str) -> str:
    digest = triage_arguments_digest(
        from_agent=args["from_agent"],
        older_than=args["older_than"],
        status=args.get("status"),
        action=args["action"],
    )
    return json.dumps(
        {"confirm_token": confirm_token, "arguments_digest": digest},
        separators=(",", ":"),
    )


def _json_canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, default=str)


@pytest.fixture(scope="module")
def http_client() -> TestClient:
    from server import _build_server  # noqa: PLC0415

    life_mcp, _, _ = _build_server("life")
    code_mcp, _, _ = _build_server("code")
    with TestClient(build_dual_endpoint_app(life_mcp, code_mcp)) as client:
        yield client


def _headers(
    method: str, *, name: str | None = None, protocol: str = _MODERN
) -> dict[str, str]:
    out = {
        "accept": _ACCEPT,
        "mcp-protocol-version": protocol,
        "mcp-method": method,
    }
    if name is not None:
        out["mcp-name"] = name
    return out


def _tools_call_raw(
    http_client: TestClient,
    *,
    params: dict[str, Any],
    protocol: str = _MODERN,
    expect_http_200: bool = True,
) -> tuple[int, dict[str, Any]]:
    response = http_client.post(
        f"{MCP_CODE_PATH}/",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": params,
        },
        headers=_headers("tools/call", name="agent_bus", protocol=protocol),
    )
    if expect_http_200:
        assert response.status_code == 200, response.text
    return response.status_code, response.json()


def _agent_bus_triage_call(
    http_client: TestClient,
    *,
    triage_arguments: dict[str, Any],
    meta: dict[str, Any],
    input_responses: dict[str, Any] | None = None,
    request_state: str | None = None,
    protocol: str = _MODERN,
    req_id: int = 1,
) -> dict[str, Any]:
    params: dict[str, Any] = {
        "_meta": meta,
        "name": "agent_bus",
        "arguments": {
            "tool": "triage",
            "arguments": json.dumps(triage_arguments),
        },
    }
    if input_responses is not None:
        params["inputResponses"] = input_responses
    if request_state is not None:
        params["requestState"] = request_state
    _status, payload = _tools_call_raw(
        http_client,
        params=params,
        protocol=protocol,
    )
    _ = _status
    return payload


def test_undeclared_client_matches_legacy_preview_execute_and_error_json() -> None:
    args_preview = _triage_args(dry_run=True)
    args_execute = _triage_args(dry_run=False, confirm_token="tok-preview-abc")
    args_error = _triage_args(dry_run=False)
    with patch("tools.agent_bus._relay", side_effect=_relay_side_effect):
        ctx = _ctx(meta=_modern_meta(elicitation_form=None))

        async def _run() -> tuple[Any, Any, Any]:
            return (
                await triage_dispatch_async(ctx, **args_preview),
                await triage_dispatch_async(ctx, **args_execute),
                await triage_dispatch_async(ctx, **args_error),
            )

        modern_preview, modern_execute, modern_error = asyncio.run(_run())
        legacy_preview = _triage_dispatch(**args_preview)
        legacy_execute = _triage_dispatch(**args_execute)
        legacy_error = _triage_dispatch(**args_error)
    assert _json_canonical(modern_preview) == _json_canonical(legacy_preview)
    assert _json_canonical(modern_execute) == _json_canonical(legacy_execute)
    assert _json_canonical(modern_error) == _json_canonical(legacy_error)


def test_declared_client_missing_token_returns_input_required() -> None:
    args = _triage_args(dry_run=False)
    ctx = _ctx(meta=_modern_meta(elicitation_form=True))
    with patch("tools.agent_bus._relay", side_effect=_relay_side_effect):

        async def _run() -> Any:
            return await triage_dispatch_async(ctx, **args)

        result = asyncio.run(_run())
    assert isinstance(result, mcp_types.InputRequiredResult)
    assert result.result_type == "input_required"
    assert result.request_state
    state = json.loads(result.request_state)
    assert state["confirm_token"] == "tok-preview-abc"
    digest = triage_arguments_digest(
        from_agent="cursor",
        older_than="30d",
        status=None,
        action="mark_read",
    )
    assert state["arguments_digest"] == digest
    assert result.input_requests is not None
    req = result.input_requests[TRIAGE_CONFIRM_INPUT_KEY]
    assert req.method == "elicitation/create"


def test_accept_retry_executes_once() -> None:
    args = _triage_args(dry_run=False)
    ctx = _ctx(meta=_modern_meta(elicitation_form=True))
    calls: list[dict[str, Any]] = []

    def _counting_relay(
        service: str, method: str, path: str, **kwargs: Any
    ) -> dict[str, Any]:
        body = kwargs.get("body") or {}
        if path == "/threads/triage":
            calls.append(dict(body))
        return _relay_side_effect(service, method, path, **kwargs)

    with patch("tools.agent_bus._relay", side_effect=_counting_relay):

        async def _run() -> Any:
            first = await triage_dispatch_async(ctx, **args)
            assert isinstance(first, mcp_types.InputRequiredResult)
            retry_ctx = _ctx(
                meta=_modern_meta(elicitation_form=True),
                input_responses={
                    TRIAGE_CONFIRM_INPUT_KEY: mcp_types.ElicitResult(
                        action="accept",
                        content={"confirm": True},
                    )
                },
                request_state=first.request_state,
            )
            return await triage_dispatch_async(retry_ctx, **args)

        executed = asyncio.run(_run())
    assert executed == EXECUTE_BODY
    execute_posts = [c for c in calls if not c.get("dry_run")]
    assert len(execute_posts) == 1
    assert execute_posts[0]["confirm_token"] == "tok-preview-abc"


def test_replay_owner_confirm_token_invalid_with_same_token() -> None:
    """Single-use is owner-enforced (consume_triage_confirm_token); MCP relays the token."""
    args = _triage_args(dry_run=False)
    request_state = _request_state_for(args, confirm_token="tok-used")
    ctx = _ctx(
        meta=_modern_meta(elicitation_form=True),
        input_responses={
            TRIAGE_CONFIRM_INPUT_KEY: mcp_types.ElicitResult(
                action="accept",
                content={"confirm": True},
            )
        },
        request_state=request_state,
    )
    relay_tokens: list[str | None] = []

    def _capture_token(
        service: str, method: str, path: str, **kwargs: Any
    ) -> dict[str, Any]:
        body = kwargs.get("body") or {}
        if path == "/threads/triage" and not body.get("dry_run"):
            relay_tokens.append(body.get("confirm_token"))
        return _relay_side_effect(service, method, path, **kwargs)

    with patch("tools.agent_bus._relay", side_effect=_capture_token):

        async def _run() -> Any:
            return await triage_dispatch_async(ctx, **args)

        result = asyncio.run(_run())
    assert relay_tokens == ["tok-used"]
    assert isinstance(result, dict)
    detail = result.get("detail")
    assert isinstance(detail, dict)
    assert detail.get("code") == "confirm_token_invalid"


def test_owner_consume_triage_confirm_token_single_use() -> None:
    token, _expires = issue_triage_confirm_token(
        agent="cursor",
        action="mark_read",
        older_than="7d",
        status=None,
        candidate_ids=["1"],
    )
    ok = consume_triage_confirm_token(
        token_id=token,
        agent="cursor",
        action="mark_read",
        older_than="7d",
        status=None,
        candidate_ids=["1"],
    )
    assert ok == "ok"
    again = consume_triage_confirm_token(
        token_id=token,
        agent="cursor",
        action="mark_read",
        older_than="7d",
        status=None,
        candidate_ids=["1"],
    )
    assert again == "invalid"


@pytest.mark.parametrize("action", ["decline", "cancel"])
def test_negative_elicitation_is_no_op(action: str) -> None:
    args = _triage_args(dry_run=False)
    request_state = _request_state_for(args, confirm_token="tok-preview-abc")
    elicit_action = "decline" if action == "decline" else "cancel"
    ctx = _ctx(
        meta=_modern_meta(elicitation_form=True),
        input_responses={
            TRIAGE_CONFIRM_INPUT_KEY: mcp_types.ElicitResult(action=elicit_action),  # type: ignore[arg-type]
        },
        request_state=request_state,
    )
    relay_calls: list[Any] = []

    def _no_relay(
        service: str, method: str, path: str, **kwargs: Any
    ) -> dict[str, Any]:
        relay_calls.append(path)
        return _relay_side_effect(service, method, path, **kwargs)

    with patch("tools.agent_bus._relay", side_effect=_no_relay):

        async def _run() -> Any:
            return await triage_dispatch_async(ctx, **args)

        result = asyncio.run(_run())
    assert result["status"] == ("declined" if action == "decline" else "cancelled")
    assert relay_calls == []


def test_confirm_false_is_declined_no_op() -> None:
    args = _triage_args(dry_run=False)
    request_state = _request_state_for(args, confirm_token="tok-preview-abc")
    ctx = _ctx(
        meta=_modern_meta(elicitation_form=True),
        input_responses={
            TRIAGE_CONFIRM_INPUT_KEY: mcp_types.ElicitResult(
                action="accept",
                content={"confirm": False},
            )
        },
        request_state=request_state,
    )
    with patch("tools.agent_bus._relay", side_effect=_relay_side_effect) as relay:

        async def _run() -> Any:
            return await triage_dispatch_async(ctx, **args)

        result = asyncio.run(_run())
    relay.assert_not_called()
    assert result["status"] == "declined"


def test_digest_tamper_rejected_without_relay() -> None:
    args = _triage_args(dry_run=False)
    bad_state = json.dumps(
        {"confirm_token": "tok-preview-abc", "arguments_digest": "0" * 64},
        separators=(",", ":"),
    )
    ctx = _ctx(
        meta=_modern_meta(elicitation_form=True),
        input_responses={
            TRIAGE_CONFIRM_INPUT_KEY: mcp_types.ElicitResult(
                action="accept",
                content={"confirm": True},
            )
        },
        request_state=bad_state,
    )
    relay_calls: list[Any] = []

    def _no_relay(
        service: str, method: str, path: str, **kwargs: Any
    ) -> dict[str, Any]:
        relay_calls.append(1)
        return _relay_side_effect(service, method, path, **kwargs)

    with patch("tools.agent_bus._relay", side_effect=_no_relay):

        async def _run() -> Any:
            return await triage_dispatch_async(ctx, **args)

        result = asyncio.run(_run())
    assert result.get("code") == "approval_state_mismatch"
    assert relay_calls == []


def test_retry_with_changed_action_rejected() -> None:
    args = _triage_args(dry_run=False)
    ctx_preview = _ctx(meta=_modern_meta(elicitation_form=True))
    with patch("tools.agent_bus._relay", side_effect=_relay_side_effect):

        async def _mint() -> str:
            first = await triage_dispatch_async(ctx_preview, **args)
            assert isinstance(first, mcp_types.InputRequiredResult)
            assert first.request_state is not None
            return first.request_state

        state = asyncio.run(_mint())
    changed = _triage_args(dry_run=False, action="close")
    ctx = _ctx(
        meta=_modern_meta(elicitation_form=True),
        input_responses={
            TRIAGE_CONFIRM_INPUT_KEY: mcp_types.ElicitResult(
                action="accept",
                content={"confirm": True},
            )
        },
        request_state=state,
    )
    with patch("tools.agent_bus._relay", side_effect=_relay_side_effect) as relay:

        async def _run() -> Any:
            return await triage_dispatch_async(ctx, **changed)

        result = asyncio.run(_run())
    relay.assert_not_called()
    assert result.get("code") == "approval_state_mismatch"


def test_form_false_treated_as_undeclared() -> None:
    ctx = _ctx(meta=_modern_meta(elicitation_form=False))
    assert not _request_declares_form_elicitation(ctx)  # type: ignore[arg-type]
    args = _triage_args(dry_run=False)
    with patch("tools.agent_bus._relay", side_effect=_relay_side_effect):

        async def _run() -> Any:
            return await triage_dispatch_async(ctx, **args)

        result = asyncio.run(_run())
    assert not isinstance(result, mcp_types.InputRequiredResult)


def test_legacy_era_never_returns_input_required() -> None:
    args = _triage_args(dry_run=False)
    ctx = _ctx(meta=_modern_meta(elicitation_form=True), protocol=_LEGACY)
    assert not request_is_modern_era(ctx)  # type: ignore[arg-type]
    with patch("tools.agent_bus._relay", side_effect=_relay_side_effect):

        async def _run() -> Any:
            return await triage_dispatch_async(ctx, **args)

        result = asyncio.run(_run())
    assert not isinstance(result, mcp_types.InputRequiredResult)


def test_legacy_era_wire_execute_no_input_required(
    http_client: TestClient,
) -> None:
    meta = _modern_meta(elicitation_form=True)
    triage_arguments = _triage_args(dry_run=False)
    with patch("tools.agent_bus._relay", side_effect=_relay_side_effect):
        payload = _agent_bus_triage_call(
            http_client,
            triage_arguments=triage_arguments,
            meta=meta,
            protocol=_LEGACY,
        )
    result = payload.get("result", {})
    assert result.get("resultType") != "input_required"
    structured = result.get("structuredContent") or result
    assert (
        "confirm_token_required" in _json_canonical(structured)
        or structured.get("detail", {}).get("code") == "confirm_token_required"
        or "error" in structured
    )


def test_wire_input_required_for_declared_client(
    http_client: TestClient,
) -> None:
    meta = _modern_meta(elicitation_form=True)
    triage_arguments = _triage_args(dry_run=False)
    with patch("tools.agent_bus._relay", side_effect=_relay_side_effect):
        payload = _agent_bus_triage_call(
            http_client,
            triage_arguments=triage_arguments,
            meta=meta,
        )
    result = payload.get("result", {})
    assert result.get("resultType") == "input_required"
    assert result.get("requestState")
    assert TRIAGE_CONFIRM_INPUT_KEY in (result.get("inputRequests") or {})


def test_wire_malformed_input_responses_protocol_error(
    http_client: TestClient,
) -> None:
    meta = _modern_meta(elicitation_form=True)
    args = _triage_args(dry_run=False)
    params: dict[str, Any] = {
        "_meta": meta,
        "name": "agent_bus",
        "arguments": {
            "tool": "triage",
            "arguments": json.dumps(args),
        },
        "requestState": _request_state_for(args, confirm_token="tok-preview-abc"),
        "inputResponses": {
            TRIAGE_CONFIRM_INPUT_KEY: {"action": "bogus"},
        },
    }
    relay_calls: list[Any] = []

    def _no_relay(
        service: str, method: str, path: str, **kwargs: Any
    ) -> dict[str, Any]:
        relay_calls.append(1)
        return _relay_side_effect(service, method, path, **kwargs)

    with patch("tools.agent_bus._relay", side_effect=_no_relay):
        status, payload = _tools_call_raw(
            http_client, params=params, expect_http_200=False
        )
    assert status == 400
    err = payload.get("error", {})
    assert err.get("code") == -32602
    assert relay_calls == []


def test_wire_retry_accept_executes_once(http_client: TestClient) -> None:
    meta = _modern_meta(elicitation_form=True)
    args = _triage_args(dry_run=False)
    calls: list[dict[str, Any]] = []

    def _counting_relay(
        service: str, method: str, path: str, **kwargs: Any
    ) -> dict[str, Any]:
        body = kwargs.get("body") or {}
        if path == "/threads/triage":
            calls.append(dict(body))
        return _relay_side_effect(service, method, path, **kwargs)

    with patch("tools.agent_bus._relay", side_effect=_counting_relay):
        first = _agent_bus_triage_call(
            http_client, triage_arguments=args, meta=meta, req_id=10
        )
        state = first["result"]["requestState"]
        second = _agent_bus_triage_call(
            http_client,
            triage_arguments=args,
            meta=meta,
            request_state=state,
            input_responses={
                TRIAGE_CONFIRM_INPUT_KEY: {
                    "action": "accept",
                    "content": {"confirm": True},
                }
            },
            req_id=11,
        )
    execute_posts = [c for c in calls if not c.get("dry_run")]
    assert len(execute_posts) == 1
    assert execute_posts[0]["confirm_token"] == "tok-preview-abc"
    structured = second.get("result", {}).get("structuredContent") or second.get(
        "result", {}
    )
    assert structured.get("thread_count") == 1 or structured.get("marked_read") == 3
