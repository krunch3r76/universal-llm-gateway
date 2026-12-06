"""Per-request MCP elicitation capability helpers (SEP-2322 / blueprint PP-4, E-9)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from fastmcp.server.context import Context
from mcp_types import CLIENT_CAPABILITIES_META_KEY
from mcp_types.version import MODERN_PROTOCOL_VERSIONS


def _client_capabilities_from_ctx(ctx: Context) -> Mapping[str, Any] | None:
    rc = ctx.request_context
    if rc is None:
        return None
    meta = rc.meta
    if not isinstance(meta, Mapping):
        return None
    caps = meta.get(CLIENT_CAPABILITIES_META_KEY)
    if isinstance(caps, Mapping):
        return caps
    return None


def request_is_modern_era(ctx: Context) -> bool:
    """True when the negotiated protocol supports MRTR ``InputRequiredResult``."""
    rc = ctx.request_context
    if rc is None:
        return False
    return rc.protocol_version in MODERN_PROTOCOL_VERSIONS


def _request_declares_form_elicitation(ctx: Context) -> bool:
    """True when this request's ``_meta`` declares form elicitation (E-7 gate).

      MCP 2026-07-28 ``Elicitation.form`` is ``JSONObject | None`` — declared only when
      the ``form`` key is present with an object value (``{}`` included); booleans and
    other non-objects do not count.
    """
    if not request_is_modern_era(ctx):
        return False
    caps = _client_capabilities_from_ctx(ctx)
    if caps is None:
        return False
    elicitation = caps.get("elicitation")
    if not isinstance(elicitation, Mapping):
        return False
    if "form" not in elicitation:
        return False
    form = elicitation.get("form")
    return isinstance(form, Mapping)
