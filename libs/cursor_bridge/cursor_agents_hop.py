"""Headless CDP hop that opens a Cursor Agents tab on Glass (:8, orion-node, jupiter).

``fire_ide_hop`` calls ``launch_cursor_agents_tab``. A createComposer
fallback whose submit race is won by the timer is an unconfirmed submit:
``ok`` true and ``delivered`` false, so the hop still waits for land.
Confirmed submits and eval failures keep their existing shapes. This
module talks to the Glass debug port and does not SSH.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

from cursor_bridge.cdp_pages import list_pages
from cursor_bridge.cursor_window_config import cdp_origin_for_gui_host
from cursor_bridge.glass_services_js import (
    GLASS_SERVICE_MAP_FN,
    GLASS_SIDEBAR_ROW_ID_FN,
    launch_new_agent_tab_js,
)

# Display :8 Molten 3.32.24 reports "Grok Build". Keep the other shell titles.
_GLASS_CDP_PAGE_TITLE = "Grok Build"
_CURSOR_GLASS_TITLES = frozenset(
    {_GLASS_CDP_PAGE_TITLE, "Grok Build Agents", "Cursor Agents"}
)


def cursor_debug_url_for_gui_host(gui_host: str | None) -> str:
    """Map a GUI host label to the local CDP origin for Cursor Agents."""
    return cdp_origin_for_gui_host(gui_host)


def _model_pick_from_glass_launch(
    glass_launch: dict[str, Any] | None,
    *,
    model_query: str,
) -> dict[str, Any]:
    """Map JS ``model_pick`` facts to the hop-level relay (no hardcoded ok:True)."""
    if not str(model_query or "").strip():
        return {"ok": True, "skipped": True}
    raw = glass_launch.get("model_pick") if isinstance(glass_launch, dict) else None
    if not isinstance(raw, dict):
        return {"ok": False, "model_query": model_query, "status": "unverified"}
    status = str(raw.get("status") or "")
    launch_ok = isinstance(glass_launch, dict) and glass_launch.get("ok") is True
    ok = status == "hit" and launch_ok
    out: dict[str, Any] = {
        "ok": ok,
        "model_query": model_query,
        "status": status,
        "requested": raw.get("requested"),
        "applied_model_id": raw.get("applied_model_id"),
        "tried": raw.get("tried"),
    }
    if status in ("not_in_catalog", "catalog_unavailable"):
        out["ok"] = False
    return out


def pick_chat_page(
    pages: list[dict[str, str]], *, surface: str = "cursor"
) -> dict[str, str] | None:
    """Pick the debug page for ``surface`` (cursor → Grok Build shell)."""
    del surface  # cursor-only for now
    named = [
        p
        for p in pages
        if p.get("title") in _CURSOR_GLASS_TITLES and p.get("web_socket_debugger_url")
    ]
    if len(named) == 1:
        return named[0]
    # Ignore about:blank siblings so a Grok Build Agents + blank pair still resolves.
    usable = [
        p
        for p in pages
        if p.get("web_socket_debugger_url")
        and (p.get("title") or "") != "about:blank"
        and (p.get("url") or "") != "about:blank"
    ]
    return usable[0] if len(usable) == 1 else None


def _agent_repository_snapshot_js() -> str:
    """CDP expression: list agent header ids from ``agentRepositoryService``."""
    return (
        "(async () => {\n"
        f"{GLASS_SERVICE_MAP_FN}\n"
        f"{GLASS_SIDEBAR_ROW_ID_FN}\n"
        "  const sidebarIds = () => {\n"
        "    const ids = [];\n"
        "    const seen = new Set();\n"
        "    for (const el of document.querySelectorAll(\n"
        "      '[data-perf-id=\"glass-sidebar-agent-row\"], li[data-sidebar-item-key], [data-sidebar-item-key]'\n"
        "    )) {\n"
        "      const id = glassSidebarAgentId(el);\n"
        "      if (!id || seen.has(id)) continue;\n"
        "      seen.add(id);\n"
        "      ids.push(id);\n"
        "    }\n"
        "    return ids;\n"
        "  };\n"
        "  const anchor = document.querySelector('[data-perf-id=\"glass-sidebar-agent-row\"]')"
        " || document.querySelector('li[data-sidebar-item-key]')"
        " || document.querySelector('[aria-label=\"Prompt\"][contenteditable=\"true\"]');\n"
        "  if (!anchor) return {ok: false, reason: 'no_anchor'};\n"
        "  const byId = glassServiceMap(anchor);\n"
        "  if (!byId) {\n"
        "    const ids = sidebarIds();\n"
        "    return ids.length ? {ok: true, ids, persist_path: 'sidebar_dom'} : {ok: false, reason: 'no_services'};\n"
        "  }\n"
        "  const repo = byId.get('agentRepositoryService');\n"
        "  if (!repo) {\n"
        "    const ids = sidebarIds();\n"
        "    return ids.length ? {ok: true, ids, persist_path: 'sidebar_dom'} : {ok: false, reason: 'no_repo'};\n"
        "  }\n"
        "  let headers = [];\n"
        "  if (typeof repo.getAgentHeaders === 'function') {\n"
        "    try { headers = repo.getAgentHeaders() || []; } catch (e) { headers = []; }\n"
        "  }\n"
        "  const ids = [];\n"
        "  for (const h of headers) {\n"
        "    const id = String((h && (h.id || h.agentId || h.composerId)) || '').trim();\n"
        "    if (id) ids.push(id);\n"
        "  }\n"
        "  if (!ids.length) {\n"
        "    for (const id of sidebarIds()) ids.push(id);\n"
        "  }\n"
        "  return {ok: true, ids};\n"
        "})()"
    )


def launch_cursor_agents_tab(
    message: str,
    *,
    debug_url: str | None = None,
    model_query: str = "",
    model_knobs: dict[str, str] | None = None,
    timeout_s: float = 15.0,
    gui_host: str | None = None,
    requested_agent_id: str | None = None,
    strict_catalog_model: bool = False,
) -> dict[str, Any]:
    """Open a Glass agent tab, apply model knobs, and submit the hop message.

    Returns ``ok`` true when createAgent confirms the submit, and also when
    the createComposer fallback's submit race is won by the timer. That
    timer case is unconfirmed (``delivered`` false, ``race_winner``
    ``timer``) so ``fire_ide_hop`` still waits for land instead of failing
    at keystroke. Debug-port and page misses return ``ok`` false. Side
    effect: one CDP evaluate against the Cursor Agents page for ``gui_host``.
    """
    origin = debug_url or cursor_debug_url_for_gui_host(gui_host)
    try:
        pages = list_pages(origin, timeout_s=min(timeout_s, 5.0))
    except OSError as exc:
        return {
            "ok": False,
            "reason": "debug_unreachable",
            "detail": type(exc).__name__,
            "model_query": model_query,
        }
    page = pick_chat_page(pages, surface="cursor")
    if page is None:
        return {"ok": False, "reason": "no_page", "pages": len(pages), "model_query": model_query}
    ws_url = page["web_socket_debugger_url"]
    agent_id = (requested_agent_id or "").strip() or str(uuid.uuid4())
    return asyncio.run(
        _launch_async(
            ws_url,
            message,
            page,
            timeout_s=timeout_s,
            model_query=model_query,
            model_knobs=model_knobs,
            requested_agent_id=agent_id,
            strict_catalog_model=strict_catalog_model,
        )
    )


async def _launch_async(
    ws_url: str,
    message: str,
    page: dict[str, str],
    *,
    timeout_s: float,
    model_query: str = "",
    model_knobs: dict[str, str] | None = None,
    requested_agent_id: str = "",
    strict_catalog_model: bool = False,
) -> dict[str, Any]:
    """Run the Glass launch expression and map a timer win to unconfirmed.

    ``race_winner`` ``timer`` on the createComposer fallback means the
    submit went out and was not confirmed. The return is ``ok`` true with
    ``delivered`` false and no keystroke phase, so ``fire_ide_hop`` marks
    the hop fired and waits for land. Other ``ok`` false results stay
    keystroke failures. Promise-collected and eval-timeout recovery is
    unchanged and does not run for a timer win.
    """
    import websockets

    expression = launch_new_agent_tab_js(
        message,
        model_query,
        model_knobs,
        requested_agent_id=requested_agent_id,
        strict_catalog_model=strict_catalog_model,
    )
    async with websockets.connect(ws_url, max_size=2_000_000) as ws:
        pre_ids: set[str] = set()
        snap = await _eval_await(ws, 1, _agent_repository_snapshot_js(), min(timeout_s, 5.0))
        if isinstance(snap, dict) and snap.get("ok"):
            pre_ids = {str(i).strip() for i in (snap.get("ids") or []) if str(i).strip()}
        result: Any = None
        launch_err: str | None = None
        try:
            result = await _eval_await(ws, 2, expression, timeout_s)
        except (TimeoutError, RuntimeError) as exc:
            launch_err = str(exc)

        def _launch_failure_recoverable(err: str | None, payload: Any) -> bool:
            blob = " ".join(
                part
                for part in (
                    err or "",
                    str(payload) if payload is not None else "",
                    json.dumps(payload) if isinstance(payload, dict) else "",
                )
                if part
            ).lower()
            return "promise was collected" in blob or "timeout" in blob

        timer_win = isinstance(result, dict) and result.get("race_winner") == "timer"
        if not timer_win and _launch_failure_recoverable(launch_err, result):
            recovered = await _recover_launch_after_eval_failure(
                ws,
                requested_agent_id=requested_agent_id,
                pre_ids=pre_ids,
                timeout_s=min(timeout_s, 5.0),
            )
            if recovered:
                result = recovered

        if result is None:
            return {
                "ok": False,
                "reason": "launch_eval_failed",
                "phase": "keystroke",
                "model_query": model_query,
                "detail": launch_err,
                "requested_agent_id": requested_agent_id,
            }
        if not isinstance(result, dict):
            return {
                "ok": False,
                "reason": "launch_eval_failed",
                "model_query": model_query,
                "result": result,
            }
        if result.get("race_winner") == "timer":
            editor_id = str(
                result.get("editor_agent_id") or result.get("agent_id") or ""
            ).strip()
            return {
                "ok": True,
                "delivered": False,
                "race_winner": "timer",
                "reason": str(result.get("reason") or "delivery_unconfirmed"),
                "transport": "cdp_cursor_agents",
                "page_title": page.get("title"),
                "editor_agent_id": editor_id,
                "model_query": model_query,
                "model_pick": _model_pick_from_glass_launch(
                    result, model_query=model_query
                ),
                "send_fallback_clicked": False,
                "glass_launch": result,
                "requested_agent_id": requested_agent_id,
            }
        if not result.get("ok") and _launch_failure_recoverable(None, result):
            recovered = await _recover_launch_after_eval_failure(
                ws,
                requested_agent_id=requested_agent_id,
                pre_ids=pre_ids,
                timeout_s=min(timeout_s, 5.0),
            )
            if recovered:
                result = recovered
            else:
                result.setdefault("model_query", model_query)
                result.setdefault("phase", "keystroke")
                return result
        if not result.get("ok"):
            result.setdefault("model_query", model_query)
            result.setdefault("phase", "keystroke")
            result["model_pick"] = _model_pick_from_glass_launch(
                result, model_query=model_query
            )
            return result
    editor_id = str(result.get("editor_agent_id") or result.get("agent_id") or "").strip()
    return {
        "ok": True,
        "transport": "cdp_cursor_agents",
        "page_title": page.get("title"),
        "editor_agent_id": editor_id,
        "model_query": model_query,
        "model_pick": _model_pick_from_glass_launch(result, model_query=model_query),
        "send_fallback_clicked": False,
        "glass_launch": result,
        "requested_agent_id": requested_agent_id,
    }


async def _recover_launch_after_eval_failure(
    ws: Any,
    *,
    requested_agent_id: str,
    pre_ids: set[str],
    timeout_s: float,
) -> dict[str, Any] | None:
    """Treat GC/timeout as success when the requested agent header already exists."""
    check_js = (
        "(async () => {\n"
        f"{GLASS_SERVICE_MAP_FN}\n"
        f"  const target = {json.dumps(requested_agent_id)};\n"
        "  const anchor = document.querySelector('[data-perf-id=\"glass-sidebar-agent-row\"]')"
        " || document.querySelector('[aria-label=\"Prompt\"][contenteditable=\"true\"]');\n"
        "  if (!anchor) return {ok: false};\n"
        "  const byId = glassServiceMap(anchor);\n"
        "  if (!byId) return {ok: false};\n"
        "  const repo = byId.get('agentRepositoryService');\n"
        "  if (!repo || typeof repo.getAgentHeader !== 'function') return {ok: false};\n"
        "  try {\n"
        "    const h = repo.getAgentHeader(target);\n"
        "    if (h) return {ok: true, agent_id: target, method: 'recovered_after_gc'};\n"
        "  } catch (e) {}\n"
        "  return {ok: false};\n"
        "})()"
    )
    header = await _eval_await(ws, 90, check_js, timeout_s)
    if isinstance(header, dict) and header.get("ok"):
        return {
            "ok": True,
            "agent_id": header.get("agent_id") or requested_agent_id,
            "editor_agent_id": header.get("agent_id") or requested_agent_id,
            "method": header.get("method") or "recovered_after_gc",
        }
    snap = await _eval_await(ws, 91, _agent_repository_snapshot_js(), timeout_s)
    if not isinstance(snap, dict) or not snap.get("ok"):
        return None
    post_ids = {str(i).strip() for i in (snap.get("ids") or []) if str(i).strip()}
    matched = requested_agent_id if requested_agent_id in post_ids else None
    if matched:
        return {
            "ok": True,
            "agent_id": matched,
            "editor_agent_id": matched,
            "method": "recovered_after_gc",
        }
    return None


async def _eval(ws: Any, mid: int, expression: str, timeout_s: float) -> Any:
    await ws.send(
        json.dumps(
            {
                "id": mid,
                "method": "Runtime.evaluate",
                "params": {"expression": expression, "returnByValue": True},
            }
        )
    )
    raw = await asyncio.wait_for(_recv_id(ws, mid), timeout_s)
    return ((raw.get("result") or {}).get("result") or {}).get("value")


async def _eval_await(ws: Any, mid: int, expression: str, timeout_s: float) -> Any:
    await ws.send(
        json.dumps(
            {
                "id": mid,
                "method": "Runtime.evaluate",
                "params": {
                    "expression": expression,
                    "awaitPromise": True,
                    "returnByValue": True,
                },
            }
        )
    )
    raw = await asyncio.wait_for(_recv_id(ws, mid), timeout_s)
    return ((raw.get("result") or {}).get("result") or {}).get("value")


async def _recv_id(ws: Any, mid: int) -> dict[str, Any]:
    while True:
        msg = json.loads(await ws.recv())
        if msg.get("id") == mid:
            if msg.get("error"):
                raise RuntimeError(msg["error"])
            return msg


from cursor_bridge.cursor_agents_archive import (  # noqa: E402
    _GLASS_ROW_PROBE_JS,
    _archive_agent_js,
    _archive_async,
    _archive_on_ws,
    _cursor_agents_ws_url,
    _list_root_sidebar_rows_js,
    _prune_predecessors_async,
    _rename_agent_row_js,
    _rename_agent_title_js,
    _root_row_pattern,
    _select_agent_js,
    archive_cursor_agents_tab,
    prune_cursor_agents_predecessors,
    rename_agent_row_in_sidebar,
    rename_cursor_agents_sidebar_title,
)

__all__ = [
    "_GLASS_ROW_PROBE_JS",
    "_archive_agent_js",
    "_archive_async",
    "_archive_on_ws",
    "_cursor_agents_ws_url",
    "_eval",
    "_eval_await",
    "_list_root_sidebar_rows_js",
    "_prune_predecessors_async",
    "_recv_id",
    "_select_agent_js",
    "archive_cursor_agents_tab",
    "cursor_debug_url_for_gui_host",
    "launch_cursor_agents_tab",
    "list_pages",
    "pick_chat_page",
    "prune_cursor_agents_predecessors",
    "rename_agent_row_in_sidebar",
    "rename_cursor_agents_sidebar_title",
    "_rename_agent_row_js",
    "_rename_agent_title_js",
    "_root_row_pattern",
]
