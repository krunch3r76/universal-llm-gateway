"""Async web-tab status list-mode report."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import Any

from web_tab import cdp_port as _cdp_port
from web_tab import connector_plane as _connector
from web_tab import status_list_sources as _sources
from web_tab import status_report as _report
from web_tab.cdp_port import CdpObservationPort
from web_tab.conversation_id import conversation_id_from_url
from web_tab.status_list_rows import _LIST_ROW_CAP, collect_list_rows_sync

_LIST_THREAD_PHASE_S = 30.0
_LIST_TAB_PHASE_S = 8.0


def _tab_open_for_conversation(
    listed: dict[str, Any], conversation_id: str | None
) -> bool | None:
    reachable = listed.get("reachable")
    if reachable is False:
        return None
    if reachable is not True:
        return None
    if not conversation_id:
        return False
    for tab in listed.get("pages") or []:
        if not isinstance(tab, dict):
            continue
        cid = conversation_id_from_url(str(tab.get("url") or ""))
        if cid == conversation_id:
            return True
        if conversation_id in str(tab.get("url") or ""):
            return True
    return False


async def build_status_list_report(
    *,
    agent_filter: str | None = None,
    surface_filter: str | None = None,
    port: CdpObservationPort | None = None,
    attestation_reader: Callable[[str, str], dict[str, Any]] | None = None,
    binding_resolver: Callable[[str, str], dict[str, Any] | None] | None = None,
    pair_enumerator: Callable[..., list[tuple[str, str]]] | None = None,
    row_cap: int = _LIST_ROW_CAP,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Read-only index of houses with binding, wake, attestation, and tab-open hints.

    An injected ``pair_enumerator`` is called with ``agent=``, ``deadline=``, and
    ``clock=`` and must apply ``agent`` filtering itself (D16). No new events (D9).
    """
    enumerate_fn = pair_enumerator or _sources.enumerate_house_agent_tab_index_pairs
    resolver = binding_resolver or _report._resolve_binding
    reader = attestation_reader or _connector.default_attestation_reader
    cap = max(1, int(row_cap))

    deadline = clock() + _LIST_THREAD_PHASE_S
    rows_with_meta, scanned, truncated = await asyncio.to_thread(
        collect_list_rows_sync,
        pairs_fn=enumerate_fn,
        agent_filter=agent_filter,
        surface_filter=surface_filter,
        row_cap=cap,
        deadline=deadline,
        clock=clock,
        reader=reader,
        resolver=resolver,
    )

    rows: list[dict[str, Any]] = []
    if rows_with_meta:
        cdp = port or _cdp_port.default_cdp_port()
        urls = list({cdp_url for _row, _cid, cdp_url in rows_with_meta})

        async def _listed_for(cdp_url: str) -> dict[str, Any]:
            return await asyncio.wait_for(
                asyncio.to_thread(cdp.list_tabs, cdp_url=cdp_url),
                timeout=_LIST_TAB_PHASE_S,
            )

        results = await asyncio.gather(
            *[_listed_for(u) for u in urls], return_exceptions=True
        )
        listed_by_url: dict[str, dict[str, Any] | None] = {}
        for url, result in zip(urls, results, strict=True):
            if isinstance(result, Exception):
                listed_by_url[url] = None
            else:
                listed_by_url[url] = result

        for row, check_cid, cdp_url in rows_with_meta:
            listed = listed_by_url.get(cdp_url)
            if listed is None:
                tab_open = None
            else:
                tab_open = _tab_open_for_conversation(listed, check_cid)
            row["tab_open"] = tab_open
            rows.append(row)

    return {
        "ok": True,
        "mode": "list",
        "plane": "index",
        "rows": rows,
        "count": len(rows),
        "scanned": scanned,
        "truncated": truncated,
    }
