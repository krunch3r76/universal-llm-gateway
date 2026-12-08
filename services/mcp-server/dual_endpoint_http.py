"""Dual MCP streamable-HTTP mounts — ``/mcp/life`` + ``/mcp/code``.

Each mount is a separate FastMCP instance with a surface-filtered ``tools/list``.
Bare ``/mcp`` is intentionally absent after cutover.

D-P0 era policy lives here, not on ``FastMCP(...)``: 4.2.4 has no protocol-version
parameter. An explicit ``mcp-protocol-version`` outside the common set is
rejected with the SDK ``-32022`` helper before the modern classifier runs.
A missing header stays on the SDK handshake path.
"""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from typing import TYPE_CHECKING

from endpoint_surface import MCP_CODE_PATH, MCP_LIFE_PATH, surface_from_path
from mcp.shared.inbound import (
    ERROR_CODE_HTTP_STATUS,
    MCP_PROTOCOL_VERSION_HEADER,
    unsupported_protocol_version_rejection,
)
from starlette.applications import Starlette
from starlette.routing import Mount
from starlette.types import ASGIApp, Receive, Scope, Send

if TYPE_CHECKING:
    from fastmcp import FastMCP

MCP_ENDPOINT_PATHS = frozenset({MCP_LIFE_PATH, MCP_CODE_PATH})

# D-P0 common set, oldest to newest. Both mounts advertise this set.
# A missing header is not tested against it.
COMMON_PROTOCOL_VERSIONS: tuple[str, ...] = ("2025-11-25", "2026-07-28")
_PROTOCOL_HEADER = MCP_PROTOCOL_VERSION_HEADER.encode("ascii")
# Header-absent ``initialize`` bodies at these protocol versions replay unchanged.
_HEADERLESS_RETAINED_BODY_VERSIONS: frozenset[str] = frozenset(COMMON_PROTOCOL_VERSIONS)
# Unsupported handshake proposals in the body are rewritten before the SDK sees them.
_HEADERLESS_REWRITE_TARGET = "2025-11-25"

# Provisional caller idle limits per mount (F6); override when measured.
_SURFACE_CALLER_LIMIT_S: dict[str, float] = {
    "code": float(os.environ.get("MCP_SURFACE_CONNECTION_LIMIT_CODE", "60")),
    "life": float(os.environ.get("MCP_SURFACE_CONNECTION_LIMIT_LIFE", "120")),
}
# ``rag_search`` block wait per stamped mount. Measured on connector MCP mounts:
# the connection closes at 60 s with no payload; the longest normal search return
# observed was 58 s; each call carries 2–4 s of caller-side overhead. Keep the
# budget below the 60 s limit with headroom for that overhead.
_RAG_SEARCH_WAIT_BUDGET_S: dict[str, float] = {
    "code": 50.0,
    "life": 50.0,
}


def surface_caller_limit_s(surface: str | None) -> float:
    """Return the provisional tool-connection idle limit for an MCP mount surface."""
    if surface in _SURFACE_CALLER_LIMIT_S:
        return _SURFACE_CALLER_LIMIT_S[surface]
    return float(os.environ.get("MCP_RAG_SEARCH_WAIT_S", "90"))


def rag_search_wait_budget_s(surface: str | None) -> float:
    """Block budget for ``rag_search`` wait on the stamped mount surface."""
    if surface in _RAG_SEARCH_WAIT_BUDGET_S:
        return _RAG_SEARCH_WAIT_BUDGET_S[surface]
    return float(os.environ.get("MCP_RAG_SEARCH_WAIT_S", "90"))


class SurfaceStampMiddleware:
    """Stamp ``scope['mcp_surface']`` from the mount prefix before tool dispatch."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            surface = surface_from_path(scope.get("path", ""))
            if surface is not None:
                scope["mcp_surface"] = surface
        await self._app(scope, receive, send)


class ProtocolEraMiddleware:
    """Apply the D-P0 protocol set on one mount.

    Zero ``mcp-protocol-version`` headers, or more than one, are passed
    through. Header-absent traffic keeps the SDK handshake, including its
    counter-offer, and is not turned into ``-32022``. One header whose value
    is in ``COMMON_PROTOCOL_VERSIONS`` is passed through. Any other single
    header is ``unsupported_protocol_version_rejection`` (``-32022``, HTTP
    status from ``ERROR_CODE_HTTP_STATUS``) with ``supported`` equal to the
    common set. That runs before the SDK modern classifier, which otherwise
    answers ``-32602`` when the body is not a modern envelope.
    """

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        values = [
            value for key, value in scope.get("headers", []) if key == _PROTOCOL_HEADER
        ]
        if len(values) == 0:
            body, replay_receive = await _read_request_body(receive)
            replay_scope = scope
            if scope.get("method", "").upper() == "POST" and body:
                rewritten = _maybe_rewrite_headerless_initialize_body(body)
                if rewritten is not body:
                    replay_scope = _scope_with_content_length(scope, len(rewritten))
                    replay_receive = _replay_then_delegate(rewritten, receive)
            await self._app(replay_scope, replay_receive, send)
            return
        if len(values) != 1:
            await self._app(scope, receive, send)
            return
        requested = values[0].decode("latin-1").strip()
        if requested in COMMON_PROTOCOL_VERSIONS:
            await self._app(scope, receive, send)
            return
        rejection = unsupported_protocol_version_rejection(
            requested,
            supported_modern_versions=COMMON_PROTOCOL_VERSIONS,
        )
        if rejection is None:
            await self._app(scope, receive, send)
            return
        payload = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": await _jsonrpc_id(receive),
                "error": {
                    "code": rejection.code,
                    "message": rejection.message,
                    "data": rejection.data,
                },
            }
        ).encode()
        await send(
            {
                "type": "http.response.start",
                "status": ERROR_CODE_HTTP_STATUS.get(rejection.code, 400),
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(payload)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": payload})


async def _read_request_body(receive: Receive) -> tuple[bytes, Receive]:
    """Drain the HTTP request body and return bytes plus a replay ``receive``."""
    chunks: list[bytes] = []
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            break
        if message["type"] != "http.request":
            continue
        body = message.get("body", b"")
        if body:
            chunks.append(body)
        if not message.get("more_body", False):
            break
    payload = b"".join(chunks)
    return payload, _replay_then_delegate(payload, receive)


def _replay_then_delegate(body: bytes, original_receive: Receive) -> Receive:
    """Replay one full HTTP request body, then delegate to the original receive."""

    sent = False

    async def replay() -> dict:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return await original_receive()

    return replay


def _scope_with_content_length(scope: Scope, length: int) -> Scope:
    """Return a scope copy whose ``content-length`` matches ``length``."""
    headers = [
        (key, value)
        for key, value in scope.get("headers", [])
        if key != b"content-length"
    ]
    headers.append((b"content-length", str(length).encode("ascii")))
    return {**scope, "headers": headers}


def _maybe_rewrite_headerless_initialize_body(body: bytes) -> bytes:
    """Rewrite non-retained ``initialize`` proposals before the app handshake."""
    try:
        decoded = json.loads(body)
    except (json.JSONDecodeError, UnicodeError):
        return body
    if not isinstance(decoded, dict) or decoded.get("method") != "initialize":
        return body
    params = decoded.get("params")
    if not isinstance(params, dict):
        return body
    proposed = params.get("protocolVersion")
    if not isinstance(proposed, str):
        return body
    if proposed in _HEADERLESS_RETAINED_BODY_VERSIONS:
        return body
    params = {**params, "protocolVersion": _HEADERLESS_REWRITE_TARGET}
    rewritten = {**decoded, "params": params}
    return json.dumps(rewritten, separators=(",", ":")).encode()


async def _jsonrpc_id(receive: Receive) -> str | int | float | None:
    """Return a JSON-RPC id from the request body, or ``None`` when it has none."""
    body, _ = await _read_request_body(receive)
    try:
        decoded = json.loads(body)
    except (json.JSONDecodeError, UnicodeError):
        return None
    if not isinstance(decoded, dict) or "id" not in decoded:
        return None
    ident = decoded["id"]
    if isinstance(ident, bool) or ident is None:
        return None
    if isinstance(ident, (str, int, float)):
        return ident
    return None


def build_dual_endpoint_app(
    life_mcp: FastMCP,
    code_mcp: FastMCP,
) -> Starlette:
    """Build parent Starlette app with life + code sub-mounts (inner path ``/``).

    Each mount is wrapped in ``ProtocolEraMiddleware``. Session-manager
    lifespan stays on the unwrapped FastMCP apps.
    """
    life_app = life_mcp.http_app(
        transport="streamable-http",
        stateless_http=True,
        path="/",
    )
    code_app = code_mcp.http_app(
        transport="streamable-http",
        stateless_http=True,
        path="/",
    )

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        """Run both mounted FastMCP session managers with the parent app."""
        async with AsyncExitStack() as stack:
            await stack.enter_async_context(life_app.lifespan(app))
            await stack.enter_async_context(code_app.lifespan(app))
            yield

    routes = [
        Mount(MCP_LIFE_PATH, app=ProtocolEraMiddleware(life_app)),
        Mount(MCP_CODE_PATH, app=ProtocolEraMiddleware(code_app)),
    ]
    app = Starlette(routes=routes, lifespan=lifespan)
    return app


def is_mcp_endpoint_path(path: str) -> bool:
    """True when ``path`` is under a dual-endpoint MCP streamable-HTTP mount.

    Accepts exact mounts and subpaths (streamable-HTTP may append suffixes);
    trailing slashes are normalized. Bare ``/mcp`` is not a live mount.
    """
    if not path:
        return False
    normalized = path.rstrip("/") or "/"
    if normalized in MCP_ENDPOINT_PATHS:
        return True
    return surface_from_path(normalized) is not None
