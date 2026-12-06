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


def _modern_meta(*, elicitation_form: bool = False) -> dict[str, Any]:
    caps: dict[str, Any] = {}
    if elicitation_form:
        caps["elicitation"] = {"form": {}}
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


def _triage_args(*, dry_run: bool, confirm_token: str | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "from_agent": "cursor",
        "older_than": "30d",
        "action": "mark_read",
        "dry_run": dry_run,
    }
    if confirm_token is not None:
        out["confirm_token"] = confirm_token
    return out


@pytest.fixture(scope="module")
def http_client() -> TestClient:
    from server import _build_server  # noqa: PLC0415

    life_mcp, _, _ = _build_server("life")
    code_mcp, _, _ = _build_server("code")
    with TestClient(build_dual_endpoint_app(life_mcp, code_mcp)) as client:
        yield client


def _headers(method: str, *, name: str | None = None) -> dict[str, str]:
    out = {
        "accept": _ACCEPT,
        "mcp-protocol-version": _MODERN,
        "mcp-method": method,
    }
    if name is not None:
        out["mcp-name"] = name
    return out


def _agent_bus_triage_call(
    http_client: TestClient,
    *,
    triage_arguments: dict[str, Any],
    meta: dict[str, Any],
    input_responses: dict[str, Any] | None = None,
    request_state: str | None = None,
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
    response = http_client.post(
        f"{MCP_CODE_PATH}/",
        json={
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "tools/call",
            "params": params,
        },
        headers=_headers("tools/call", name="agent_bus"),
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_undeclared_client_matches_legacy_preview_and_execute() -> None:
    args_preview = _triage_args(dry_run=True)
    args_execute = _triage_args(dry_run=False, confirm_token="tok-preview-abc")
    with patch("tools.agent_bus._relay", side_effect=_relay_side_effect):
        legacy_preview = _triage_dispatch(**args_preview)
        legacy_execute = _triage_dispatch(**args_execute)
        ctx = _ctx(meta=_modern_meta(elicitation_form=False))

        async def _run() -> tuple[Any, Any]:
            modern_preview = await triage_dispatch_async(ctx, **args_preview)
            modern_execute = await triage_dispatch_async(ctx, **args_execute)
            return modern_preview, modern_execute

        modern_preview, modern_execute = asyncio.run(_run())
    assert modern_preview == legacy_preview
    assert modern_execute == legacy_execute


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
    assert "preview_digest" in state
    assert result.input_requests is not None
    req = result.input_requests[TRIAGE_CONFIRM_INPUT_KEY]
    assert req.method == "elicitation/create"
    assert req.params.mode == "form"  # type: ignore[union-attr]
    schema = req.params.requested_schema  # type: ignore[union-attr]
    props = (
        schema.properties
        if hasattr(schema, "properties")
        else schema.get("properties", {})
    )
    assert "confirm" in props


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


def test_replay_after_consume_is_rejected() -> None:
    request_state = json.dumps(
        {"confirm_token": "tok-used", "preview_digest": "deadbeef"},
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
        request_state=request_state,
    )
    args = _triage_args(dry_run=False)
    with patch("tools.agent_bus._relay", side_effect=_relay_side_effect):

        async def _run() -> Any:
            return await triage_dispatch_async(ctx, **args)

        result = asyncio.run(_run())
    assert isinstance(result, dict)
    detail = result.get("detail")
    if isinstance(detail, dict):
        assert detail.get("code") == "confirm_token_invalid"
    else:
        assert "confirm_token_invalid" in str(result.get("error", ""))


def test_decline_is_no_op() -> None:
    request_state = json.dumps(
        {"confirm_token": "tok-preview-abc", "preview_digest": "abc"},
        separators=(",", ":"),
    )
    ctx = _ctx(
        meta=_modern_meta(elicitation_form=True),
        input_responses={
            TRIAGE_CONFIRM_INPUT_KEY: mcp_types.ElicitResult(action="decline"),
        },
        request_state=request_state,
    )
    args = _triage_args(dry_run=False)
    relay_calls: list[tuple[Any, ...]] = []

    def _no_relay(
        service: str, method: str, path: str, **kwargs: Any
    ) -> dict[str, Any]:
        relay_calls.append((service, method, path, kwargs))
        return _relay_side_effect(service, method, path, **kwargs)

    with patch("tools.agent_bus._relay", side_effect=_no_relay):

        async def _run() -> Any:
            return await triage_dispatch_async(ctx, **args)

        result = asyncio.run(_run())
    assert result == {
        "status": "declined",
        "message": (
            "Triage was not applied. Do not re-ask for confirmation in this turn."
        ),
    }
    assert relay_calls == []


def test_legacy_era_never_returns_input_required() -> None:
    args = _triage_args(dry_run=False)
    ctx = _ctx(meta=_modern_meta(elicitation_form=True), protocol=_LEGACY)
    assert not request_is_modern_era(ctx)  # type: ignore[arg-type]
    assert not _request_declares_form_elicitation(ctx)  # type: ignore[arg-type]
    with patch("tools.agent_bus._relay", side_effect=_relay_side_effect):

        async def _run() -> Any:
            return await triage_dispatch_async(ctx, **args)

        result = asyncio.run(_run())
    assert not isinstance(result, mcp_types.InputRequiredResult)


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
