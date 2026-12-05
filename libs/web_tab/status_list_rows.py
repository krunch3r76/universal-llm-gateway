"""Sync row assembly for web-tab status list mode."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any
from urllib.parse import urlparse

from web_tab import status_list_sources as _sources
from web_tab.connector_plane import observe_connector_plane_from_server
from web_tab.status_report import _binding_conversation_id

_LIST_ROW_CAP = 50
_PASTE_RECEIPT_PREFIX = "paste_receipt:"


def _surface_from_url(url: str | None) -> str | None:
    if not isinstance(url, str) or not url.strip():
        return None
    host = urlparse(url.strip()).netloc.lower()
    if not host:
        return None
    if host == "chatgpt.com":
        return "chatgpt"
    if host == "claude.ai":
        return "claude"
    return host


def _paste_receipt_from_reason(reason: str | None) -> dict[str, Any] | None:
    text = str(reason or "")
    if not text.startswith(_PASTE_RECEIPT_PREFIX):
        return None
    try:
        parsed = json.loads(text[len(_PASTE_RECEIPT_PREFIX) :])
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _delivered_wake_snapshot(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    receipt = _paste_receipt_from_reason(str(row.get("reason") or ""))
    conv = None
    if isinstance(receipt, dict):
        raw = receipt.get("conversation_id")
        conv = raw.strip() if isinstance(raw, str) and raw.strip() else None
    return {
        "created_at": row.get("created_at"),
        "conversation_id": conv,
        "wake_id": row.get("wake_id"),
    }


def _non_delivered_wake_snapshot(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {
        "state": row.get("state"),
        "reason": row.get("reason"),
        "created_at": row.get("created_at"),
    }


def _row_passes_surface_filter(
    *,
    surface_filter: str,
    agent_scope_url: str | None,
    delivered_conversation_id: str | None,
) -> bool:
    if _surface_from_url(agent_scope_url) == surface_filter:
        return True
    if delivered_conversation_id and surface_filter == "chatgpt":
        return True
    return False


def _default_cdp_url() -> str:
    from web_chat_relay.orion_wake import DEFAULT_ORION_CDP_URL

    return DEFAULT_ORION_CDP_URL


def _resolve_row_cdp_url(
    agent_scope: dict[str, Any], wake_payload: dict[str, Any] | None
) -> str:
    scope_cdp = agent_scope.get("cdp_url")
    if isinstance(scope_cdp, str) and scope_cdp.strip():
        return scope_cdp.strip()
    current = (wake_payload or {}).get("current") or {}
    actuation = current.get("actuation") if isinstance(current, dict) else None
    if isinstance(actuation, dict):
        raw = actuation.get("cdp_url")
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return _default_cdp_url()


def collect_list_rows_sync(
    *,
    pairs_fn: Callable[..., list[tuple[str, str]]],
    agent_filter: str | None,
    surface_filter: str | None,
    row_cap: int,
    deadline: float,
    clock: Callable[[], float],
    reader: Callable[[str, str], dict[str, Any]],
    resolver: Callable[[str, str], dict[str, Any] | None],
) -> tuple[list[tuple[dict[str, Any], str | None, str]], int, dict[str, str] | None]:
    """Build list rows on a worker thread (no event-loop sqlite).

    ``pairs_fn`` receives ``agent``, ``deadline``, and ``clock``; no agent filter runs
    after enumeration (D16). The injected deadline is checked only between row pairs;
    each per-row reader opens its own connection.
    """
    cap = max(1, int(row_cap))
    try:
        pairs = pairs_fn(agent=agent_filter or None, deadline=deadline, clock=clock)
    except _sources.ListBudgetExceeded:
        return [], 0, {"reason": "budget"}

    rows_out: list[tuple[dict[str, Any], str | None, str]] = []
    scanned = 0
    truncated: dict[str, str] | None = None
    pair_iter = iter(pairs)
    while True:
        if clock() > deadline:
            truncated = {"reason": "budget"}
            break
        try:
            house_id, agent = next(pair_iter)
        except StopIteration:
            break

        agent_scope = _sources._read_agent_scope_binding(house_id, agent)
        wake_payload = resolver(house_id, agent)
        wake_state = str((wake_payload or {}).get("state") or "unbound")
        delivered_row, non_delivered_row = _sources._wake_ledger_snapshots(
            house_id, agent
        )
        delivered = _delivered_wake_snapshot(delivered_row)
        non_delivered = _non_delivered_wake_snapshot(non_delivered_row)

        passed_surface = True
        if surface_filter:
            delivered_cid = (
                delivered.get("conversation_id")
                if isinstance(delivered, dict)
                else None
            )
            if not _row_passes_surface_filter(
                surface_filter=surface_filter,
                agent_scope_url=agent_scope.get("url"),
                delivered_conversation_id=delivered_cid,
            ):
                passed_surface = False

        attestation = reader(house_id, agent)
        connector = observe_connector_plane_from_server(
            house_id=house_id,
            agent=agent,
            attestation=attestation,
        )
        last_turn = connector.get("last_attested_turn") or {}

        row_surface = _surface_from_url(agent_scope.get("url"))
        if row_surface is None and isinstance(delivered, dict):
            if delivered.get("conversation_id"):
                row_surface = "chatgpt"

        check_cid = agent_scope.get("conversation_id")
        if not check_cid and isinstance(delivered, dict):
            raw = delivered.get("conversation_id")
            check_cid = raw if isinstance(raw, str) else None
        if not check_cid:
            check_cid = _binding_conversation_id(wake_payload)

        cdp_url = _resolve_row_cdp_url(agent_scope, wake_payload)
        scanned += 1

        if not passed_surface:
            continue

        row = {
            "house_id": house_id,
            "agent": agent,
            "surface": row_surface,
            "binding_row_id": agent_scope.get("binding_row_id"),
            "agent_scope_binding_state": agent_scope.get("binding_state"),
            "agent_scope_url": agent_scope.get("url"),
            "agent_scope_conversation_id": agent_scope.get("conversation_id"),
            "wake_resolve_state": wake_state,
            "newest_delivered_wake": delivered,
            "newest_non_delivered_wake": non_delivered,
            "last_attested_turn": last_turn.get("last_attested_turn"),
            "last_attested_as_of": last_turn.get("as_of"),
            "cdp_url": cdp_url,
        }
        rows_out.append((row, check_cid, cdp_url))

        if len(rows_out) == cap:
            try:
                next(pair_iter)
                truncated = {"reason": "cap"}
            except StopIteration:
                pass
            break

    return rows_out, scanned, truncated
