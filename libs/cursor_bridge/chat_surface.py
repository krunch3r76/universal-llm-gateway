"""Read a liaison window and decide whether a wake paste is allowed.

The debug-port page list only names the window (``Grok Bot``, ``Cursor
Agents``). This module reads the page itself: a Sign-in control with no
chat rows is ``signed_out``, and a row list yields the active sidebar
title. The title is the row's title element, not the preview line under
it. ``wake_decision`` then applies ``selection_verdict``. A bus
``TAB_READY`` is not an input. No paste is sent here.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from browser_governance.contract import (
    SUPERVISION_BANNER_SCAN_JS,
    build_supervision_envelope,
    supervision_gate_mode,
)
from browser_governance.events import (
    browser_supervision_error,
    browser_supervision_visibility,
    emit_browser_event,
)

from cursor_bridge.chat_target import (
    chat_title,
    normalize_agent_id,
    selection_verdict,
)

logger = logging.getLogger(__name__)

_EMPTY_BASIS_VALUES = frozenset(
    {
        "messages_present",
        "pending_no_messages",
        "empty_conversation",
        "extractor_miss",
    }
)


def derive_empty_basis(
    *,
    message_turns: list[dict[str, Any]] | None,
    recent_messages: list[str] | None,
    has_active_chat: bool | None,
    generating: bool,
) -> str:
    """Classify why a surface snapshot has no readable turns (observability only)."""
    turns = message_turns or []
    nonempty_turns = [
        t for t in turns if isinstance(t, dict) and str(t.get("text") or "").strip()
    ]
    if nonempty_turns:
        return "messages_present"
    recent = [str(m).strip() for m in (recent_messages or []) if str(m).strip()]
    if recent:
        return "messages_present"
    if has_active_chat is False or has_active_chat is None:
        return "empty_conversation"
    if generating:
        return "pending_no_messages"
    return "extractor_miss"


_PROBE_JS = r"""
(() => {
  const flat = (el) => (el.innerText || el.getAttribute('aria-label') || '')
    .replace(/\s+/g, ' ').trim();
  const labels = [];
  for (const el of document.querySelectorAll('button, a, [role=button]')) {
    const text = flat(el);
    if (text && text.length <= 80) labels.push(text);
    if (labels.length >= 40) break;
  }
  const rowTitle = (el) => {
    const titled = el.querySelector('[class*="agent-item__title"]');
    if (titled) {
      const text = (titled.textContent || '').replace(/\s+/g, ' ').trim();
      if (text) return text;
    }
    const btn = el.querySelector('button[data-agent-id]');
    if (btn && btn.getAttribute('aria-label')) {
      return btn.getAttribute('aria-label').split(',')[0].trim();
    }
    const raw = (el.innerText || '').trim();
    return raw.split('\n')[0].trim();
  };
  const sessionIdFromGlassHref = (href) => {
    const rawHref = String(href || '').trim();
    if (!rawHref) return '';
    const q = rawHref.indexOf('?');
    if (q < 0) return '';
    let raw = rawHref.slice(q + 1);
    try { raw = decodeURIComponent(raw); } catch (_) {}
    try {
      if (raw.startsWith('{')) {
        const obj = JSON.parse(raw);
        return String((obj && (obj.sessionId || obj.agentId)) || '').trim();
      }
    } catch (_) {}
    const m = raw.match(/(?:^|[?&])sessionId=([^&]+)/);
    if (!m) return '';
    try { return decodeURIComponent(m[1]).trim(); } catch (_) { return String(m[1] || '').trim(); }
  };
  const rowAgentId = (el) => {
    if (!el) return '';
    const key = (el.getAttribute && el.getAttribute('data-sidebar-item-key') || '').trim();
    if (key) return key;
    const legacy = (el.getAttribute && (
      el.getAttribute('data-sidebar-file-drop-agent-id')
      || el.getAttribute('data-agent-id')
    ) || '').trim();
    if (legacy) return legacy;
    const btn = el.querySelector ? el.querySelector('[data-agent-id], [data-sidebar-item-key]') : null;
    if (btn) {
      const bid = (
        btn.getAttribute('data-sidebar-item-key')
        || btn.getAttribute('data-agent-id')
        || ''
      ).trim();
      if (bid) return bid;
    }
    const anchors = [];
    if (el.getAttribute && el.getAttribute('href')) anchors.push(el);
    if (el.querySelectorAll) {
      for (const a of el.querySelectorAll('a[href]')) anchors.push(a);
    }
    for (const a of anchors) {
      const sid = sessionIdFromGlassHref(a.getAttribute && a.getAttribute('href'));
      if (sid) return sid;
    }
    return '';
  };
  const rowSelected = (el) => {
    if (el.getAttribute('aria-selected') === 'true') return true;
    if (el.getAttribute('aria-current') === 'true') return true;
    return !!el.querySelector('[aria-current="page"], [aria-selected="true"], [data-active="true"]');
  };
  const items = [];
  let selectionAgentId = '';
  try {
    const root = document.getElementById('root') || document.body.firstElementChild;
    const fk = root ? Object.keys(root).find(k => k.startsWith('__reactContainer') || k.startsWith('__reactFiber')) : null;
    if (fk) {
      const stack = [root[fk]];
      const seen = new Set();
      while (stack.length) {
        const node = stack.pop();
        if (!node || seen.has(node)) continue;
        seen.add(node);
        if (node.memoizedProps?.value?.selection) {
          const sel = node.memoizedProps.value.selection?.snapshots?.get?.();
          selectionAgentId = (sel?.currentAgentId || '').trim();
          break;
        }
        if (node.child) stack.push(node.child);
        if (node.sibling) stack.push(node.sibling);
      }
    }
  } catch (_) {}
  const glassRows = Array.from(document.querySelectorAll('[data-perf-id="glass-sidebar-agent-row"]'));
  const sandButtons = Array.from(document.querySelectorAll('button.sand-agent-item[data-agent-id]'));
  if (glassRows.length > 0) {
    for (const el of glassRows) {
      const trig = el.querySelector('.ui-sidebar-menu-button-trigger[role="button"]');
      const line = trig
        ? (trig.textContent || '').replace(/\s+/g, ' ').trim()
        : rowTitle(el);
      if (!line || line.length > 120) continue;
      const aid = rowAgentId(el);
      const sel =
        el.getAttribute('data-active') === 'true'
        || !!(trig && trig.getAttribute('aria-current') === 'page')
        || rowSelected(el);
      items.push({text: line, selected: sel, agent_id: aid});
      if (items.length >= 40) break;
    }
  } else if (sandButtons.length > 0) {
    for (const btn of sandButtons) {
      const aid = (btn.getAttribute('data-agent-id') || '').trim();
      const line = (btn.getAttribute('aria-label') || '').split(',')[0].trim();
      if (!line || line.length > 120) continue;
      const sel =
        btn.getAttribute('aria-current') === 'page'
        || btn.getAttribute('data-active') === 'true';
      items.push({text: line, selected: sel, agent_id: aid});
      if (items.length >= 40) break;
    }
  } else {
    for (const el of document.querySelectorAll('[role=listitem], [role=treeitem], [role=option]')) {
      if ((el.className || '').includes('mention-menu-item')) continue;
      const line = rowTitle(el);
      if (!line || line.length > 120) continue;
      items.push({text: line, selected: rowSelected(el), agent_id: rowAgentId(el)});
      if (items.length >= 40) break;
    }
  }
  let activeAgentId = '';
  for (const row of items) {
    if (row.selected && row.agent_id) {
      activeAgentId = String(row.agent_id || '').trim();
      break;
    }
  }
  const promptElEarly = document.querySelector('[aria-label="Prompt"][contenteditable="true"]');
  if (!activeAgentId && promptElEarly) {
    activeAgentId = (promptElEarly.getAttribute('data-sidebar-file-drop-editor-agent-id') || '').trim();
  }
  const promptSel = activeAgentId
    ? '[aria-label="Prompt"][contenteditable="true"][data-sidebar-file-drop-editor-agent-id="' + activeAgentId + '"]'
    : '[aria-label="Prompt"][contenteditable="true"]';
  const promptEl = document.querySelector(promptSel);
  const composerDraft = promptEl ? (promptEl.innerText || '').trim() : '';
  const generating = !!Array.from(document.querySelectorAll('button')).find((b) => {
    const lbl = (b.getAttribute('aria-label') || b.getAttribute('title') || '').trim().toLowerCase();
    return lbl === 'stop' || lbl.startsWith('stop ') || lbl.includes('stop generating') || lbl.includes('stop response');
  });
  const composerRoots = Array.from(document.querySelectorAll(
    '[aria-label="Prompt"][contenteditable="true"], textarea, form'
  ));
  const insideComposer = (el) => {
    if (!el) return false;
    for (const root of composerRoots) {
      if (root === el || root.contains(el)) return true;
    }
    const ce = el.closest('[contenteditable="true"], textarea, form');
    return !!(ce && (ce.getAttribute('aria-label') === 'Prompt' || ce.tagName === 'TEXTAREA'));
  };
  const proseEls = Array.from(document.querySelectorAll('.sand-message-prose'))
    .filter((el) => !insideComposer(el))
    .slice(-40);
  const proseUser = (el) => {
    const cls = el.className || '';
    const parent = el.parentElement;
    const pcls = parent ? (parent.className || '') : '';
    return cls.includes('sand-ehausa') || pcls.includes('sand-ufnvkl');
  };
  let message_turns = proseEls.map((el) => ({
    role: proseUser(el) ? 'user' : 'assistant',
    text: (el.innerText || '').trim(),
  }));
  const has_active_chat = !!(promptEl);
  if (message_turns.length === 0 && has_active_chat) {
    // Glass Agents: human bubbles + markdown reply rows (not sand-message-prose).
    const fallbackRoots = Array.from(document.querySelectorAll(
      "[data-testid='assistant-message'], [data-testid='user-message'], "
      + "[data-message-author-role], .markdown, .prose, "
      + ".composer-human-message, "
      + ".agent-transcript-row.agent-transcript-row-markdown"
    )).filter((el) => {
      if (insideComposer(el)) return false;
      const cls = (el.className || '').toString();
      if (cls.includes('agent-transcript-row-activity')) return false;
      if (cls.includes('agent-transcript-row-work-group')) return false;
      if (cls.includes('agent-transcript-activity-group')) return false;
      if (cls.includes('agent-transcript-work-group')) return false;
      return true;
    });
  const roleFromEl = (el) => {
      const attr = (el.getAttribute('data-message-author-role') || '').toLowerCase();
      if (attr === 'user' || attr === 'assistant') return attr;
      const tid = (el.getAttribute('data-testid') || '').toLowerCase();
      if (tid.includes('user')) return 'user';
      if (tid.includes('assistant')) return 'assistant';
      const cls = (el.className || '').toString();
      if (cls.includes('composer-human-message') || cls.includes('ui-agent-transcript-human-bubble')) {
        return 'user';
      }
      if (cls.includes('agent-transcript-row-markdown')) return 'assistant';
      return 'assistant';
    };
    const seen = new Set();
    const merged = [];
    for (const el of fallbackRoots) {
      const text = (el.innerText || '').trim();
      if (!text || text.length > 20000) continue;
      const key = roleFromEl(el) + '\0' + text.slice(0, 200);
      if (seen.has(key)) continue;
      seen.add(key);
      merged.push({ role: roleFromEl(el), text });
      if (merged.length >= 40) break;
    }
    if (merged.length) message_turns = merged;
  }
  const prose = message_turns
    .map((t) => (t.text || '').trim())
    .filter(Boolean)
    .slice(-6);
  let empty_basis = 'empty_conversation';
  const has_turns = message_turns.some((t) => (t.text || '').trim());
  if (has_turns) {
    empty_basis = 'messages_present';
  } else if (!has_active_chat) {
    empty_basis = 'empty_conversation';
  } else if (generating) {
    empty_basis = 'pending_no_messages';
  } else {
    empty_basis = 'extractor_miss';
  }
  return {
    labels,
    items,
    composer_draft: composerDraft,
    generating,
    recent_messages: prose,
    message_turns,
    has_active_chat,
    empty_basis,
    selection_agent_id: selectionAgentId,
  };
})()
"""


def maybe_emit_browser_supervision(
    envelope: dict[str, Any],
    *,
    display: str | None = None,
    cdp_port: int | None = None,
) -> None:
    """Emit observation events in ``observe`` mode only; never raises."""
    if supervision_gate_mode() != "observe":
        return
    surface = str(envelope.get("surface") or "cursor_electron")
    ui = envelope.get("ui_error") if isinstance(envelope.get("ui_error"), dict) else {}
    if ui.get("present") and ui.get("kind"):
        emit_browser_event(
            browser_supervision_error(
                surface=surface,
                display=display,
                cdp_port=cdp_port,
                error_kind=str(ui.get("kind") or "unknown"),
                summary=ui.get("summary") if isinstance(ui.get("summary"), str) else None,
                visibility_state=str(envelope.get("visibility_state") or "unknown"),
                app_health=envelope.get("app_health")
                if isinstance(envelope.get("app_health"), dict)
                else None,
            ),
            source="cursor-bridge",
        )
    visibility = str(envelope.get("visibility_state") or "")
    if visibility == "no_active_chat_transient":
        emit_browser_event(
            browser_supervision_visibility(
                surface=surface,
                display=display,
                cdp_port=cdp_port,
                visibility_state=visibility,
                auth_state=str(envelope.get("auth_state") or "unknown"),
                detail="sidebar_visible_without_active_composer",
            ),
            source="cursor-bridge",
        )


def _supervision_auth_state(state: str, *, signed_out: bool) -> str:
    if state == "signed_out":
        return "signed_out"
    if state == "chat_list":
        return "signed_in"
    return "unknown"


def _supervision_visibility_state(
    *,
    state: str,
    signed_out: bool,
    has_active_chat: bool | None,
) -> str:
    signed_in_shell = state != "signed_out" and not signed_out
    if has_active_chat is False and (state == "chat_list" or signed_in_shell):
        return "no_active_chat_transient"
    if state == "signed_out":
        return "signed_out"
    if state == "chat_list":
        return "chat_list"
    return "unknown"


def classify_surface(
    labels: list[str],
    items: list[dict[str, Any]],
    *,
    composer_draft: str = "",
    generating: bool = False,
    recent_messages: list[str] | None = None,
    message_turns: list[dict[str, Any]] | None = None,
    has_active_chat: bool | None = None,
    ui_banner: dict[str, Any] | None = None,
    selection_agent_id: str = "",
    surface_name: str = "cursor_electron",
    emit_events: bool = False,
    display: str | None = None,
    cdp_port: int | None = None,
) -> dict[str, Any]:
    """Turn a DOM probe into a sidebar observation.

    ``labels`` are button and link texts. ``items`` are rows with ``text``,
    ``selected``, and optional ``agent_id``. A Sign-in label and no rows is
    ``signed_out``. Rows are ``chat_list`` and the selected row yields
    ``active_title`` and ``active_agent_id``. Anything else is ``unknown``
    with no active title. No I/O.
    """
    titles: list[str] = []
    title_counts: dict[str, int] = {}
    agent_ids: dict[str, str] = {}
    active: str | None = None
    active_agent_id: str = ""
    for item in items:
        text = str(item.get("text") or "").strip()
        aid = str(item.get("agent_id") or "").strip()
        if not text:
            continue
        title_counts[text] = title_counts.get(text, 0) + 1
        if text not in titles:
            titles.append(text)
        if aid:
            agent_ids[aid] = text
        if item.get("selected") and active is None:
            active = text
            active_agent_id = aid
    sel_store = str(selection_agent_id or "").strip()
    if (
        not active_agent_id
        and sel_store
        and has_active_chat
        and any(
            str(it.get("agent_id") or "").strip() == sel_store and it.get("selected")
            for it in items
        )
    ):
        active_agent_id = sel_store
        for it in items:
            if str(it.get("agent_id") or "").strip() == sel_store:
                active = str(it.get("text") or "").strip() or active
                break
    elif not active_agent_id and sel_store and has_active_chat and not items:
        active_agent_id = sel_store
    signed_out = any(label.strip().lower() in {"sign in", "log in"} for label in labels)
    if signed_out and not titles:
        state = "signed_out"
        active = None
        active_agent_id = ""
    elif titles:
        state = "chat_list"
    elif has_active_chat and (items or selection_agent_id):
        state = "chat_list"
    else:
        state = "unknown"
        active = None
        active_agent_id = ""
    auth_state = _supervision_auth_state(state, signed_out=signed_out)
    visibility_state = _supervision_visibility_state(
        state=state,
        signed_out=signed_out,
        has_active_chat=has_active_chat,
    )
    supervision = build_supervision_envelope(
        surface=surface_name,
        auth_state=auth_state,
        visibility_state=visibility_state,
        ui_banner=ui_banner,
    )
    empty_basis = derive_empty_basis(
        message_turns=message_turns,
        recent_messages=recent_messages,
        has_active_chat=has_active_chat,
        generating=bool(generating),
    )
    result = {
        "state": state,
        "active_title": active,
        "active_agent_id": active_agent_id,
        "selection_agent_id": sel_store,
        "titles": titles,
        "title_counts": title_counts,
        "agent_ids": agent_ids,
        "composer_draft": composer_draft,
        "generating": bool(generating),
        "recent_messages": list(recent_messages or []),
        "message_turns": list(message_turns or []),
        "has_active_chat": has_active_chat,
        "empty_basis": empty_basis,
        "supervision": supervision,
    }
    if emit_events:
        maybe_emit_browser_supervision(
            supervision, display=display, cdp_port=cdp_port
        )
    return result


def wake_decision(
    surface: dict[str, Any],
    *,
    thread: str = "",
    slug: str = "",
    title: str | None = None,
    agent_id: str | None = None,
) -> dict[str, Any]:
    """Refuse a wake unless ``surface`` shows the exact liaison target.

    ``agent_id`` (when provided) matches ``active_agent_id`` first;
    ``title`` overrides ``"<thread> <slug>"`` when provided. ``signed_out``
    and ``unknown`` fail before the compare. Returns the verdict plus
    ``state`` and ``titles``. No I/O.
    """
    aid = normalize_agent_id(agent_id)
    expected = (
        chat_title(thread, slug, title=title)
        if (title or (thread and slug))
        else ""
    )
    agent_ids_early = dict(surface.get("agent_ids") or {})
    if not expected and aid and aid in agent_ids_early:
        expected = str(agent_ids_early[aid] or "").strip()
    state = str(surface.get("state") or "unknown")
    titles = list(surface.get("titles") or [])
    title_counts = dict(surface.get("title_counts") or {})
    agent_ids = dict(surface.get("agent_ids") or {})
    ambiguous_title = bool(expected and title_counts.get(expected, 0) > 1)
    if ambiguous_title and not (aid and aid in agent_ids):
        logger.warning(
            "wake_decision ambiguous_title expected=%r count=%s",
            expected,
            title_counts.get(expected),
        )
        return {
            "ok": False,
            "reason": "ambiguous_title",
            "state": state,
            "active_title": "",
            "active_agent_id": "",
            "expected_title": expected,
            "expected_agent_id": aid,
            "titles": titles,
        }
    if state != "chat_list":
        return {
            "ok": False,
            "reason": state if state in {"signed_out", "unknown"} else "unknown",
            "state": state,
            "active_title": "",
            "active_agent_id": "",
            "expected_title": expected,
            "expected_agent_id": aid,
            "titles": titles,
        }
    active_aid = str(surface.get("active_agent_id") or "").strip()
    selection_aid = str(surface.get("selection_agent_id") or "").strip()
    if aid and selection_aid == aid and active_aid != aid:
        active_aid = selection_aid
    active_title = str(surface.get("active_title") or "").strip()
    if aid:
        if (
            active_aid != aid
            and expected
            and aid not in agent_ids
            and active_title == expected
        ):
            ok = True
            reason = "match"
        else:
            ok = active_aid == aid
            reason = (
                "match"
                if ok
                else ("no_active_chat" if not active_title else "agent_id_mismatch")
            )
        verdict = {
            "ok": ok,
            "reason": reason,
            "active_title": active_title,
            "active_agent_id": active_aid,
            "expected_title": expected or (surface.get("agent_ids") or {}).get(aid, ""),
            "expected_agent_id": aid,
        }
    else:
        verdict = selection_verdict(active_title, expected)
        verdict["active_agent_id"] = active_aid
        verdict["expected_agent_id"] = ""
    verdict["state"] = state
    verdict["titles"] = titles
    return verdict


async def probe_surface(ws_url: str, *, timeout_s: float = 5.0) -> dict[str, Any]:
    """Classify one page for a caller that already has an event loop.

    The pipeline step uses this. ``read_surface`` starts its own loop and
    cannot be nested under that step. Same probe, same exceptions, no paste.
    """
    return await _read_surface(ws_url, timeout_s=timeout_s)


def read_surface(ws_url: str, *, timeout_s: float = 5.0) -> dict[str, Any]:
    """Evaluate the sidebar probe on one page websocket and classify it.

    ``ws_url`` is ``web_socket_debugger_url`` from ``list_pages``. Raises
    ``TimeoutError`` when the debug port does not answer, and ``RuntimeError``
    when the page evaluation fails. Does not paste or change the page.
    """
    return asyncio.run(_read_surface(ws_url, timeout_s=timeout_s))


async def _evaluate_cdp_js(
    ws_url: str, expression: str, *, msg_id: int, timeout_s: float
) -> Any:
    import websockets

    async with websockets.connect(ws_url, max_size=2_000_000) as ws:
        await ws.send(
            json.dumps(
                {
                    "id": msg_id,
                    "method": "Runtime.evaluate",
                    "params": {"expression": expression, "returnByValue": True},
                }
            )
        )
        raw = await asyncio.wait_for(_response(ws, msg_id), timeout_s)
    return ((raw.get("result") or {}).get("result") or {}).get("value")


async def _read_surface(ws_url: str, *, timeout_s: float) -> dict[str, Any]:
    value = await _evaluate_cdp_js(ws_url, _PROBE_JS, msg_id=1, timeout_s=timeout_s)
    if not isinstance(value, dict):
        raise RuntimeError(f"surface probe failed: {value!r}")
    ui_banner: dict[str, Any] | None = None
    if supervision_gate_mode() == "observe":
        try:
            banner_raw = await _evaluate_cdp_js(
                ws_url,
                SUPERVISION_BANNER_SCAN_JS,
                msg_id=2,
                timeout_s=timeout_s,
            )
            if isinstance(banner_raw, dict):
                ui_banner = banner_raw
        except asyncio.CancelledError:
            raise
        except Exception:
            ui_banner = None
    labels = [str(x) for x in value.get("labels") or []]
    items = [x for x in value.get("items") or [] if isinstance(x, dict)]
    turns_raw = value.get("message_turns") or []
    message_turns = [
        {"role": str(t.get("role") or ""), "text": str(t.get("text") or "")}
        for t in turns_raw
        if isinstance(t, dict)
    ]
    has_active_chat_raw = value.get("has_active_chat")
    has_active_chat = (
        bool(has_active_chat_raw) if isinstance(has_active_chat_raw, bool) else None
    )
    probe_empty_basis = str(value.get("empty_basis") or "").strip()
    result = classify_surface(
        labels,
        items,
        composer_draft=str(value.get("composer_draft") or ""),
        generating=bool(value.get("generating")),
        recent_messages=[str(x) for x in value.get("recent_messages") or []],
        message_turns=message_turns,
        has_active_chat=has_active_chat,
        ui_banner=ui_banner,
        selection_agent_id=str(value.get("selection_agent_id") or ""),
        emit_events=False,
    )
    if probe_empty_basis in _EMPTY_BASIS_VALUES:
        result["empty_basis"] = probe_empty_basis
    sel_id = str(value.get("selection_agent_id") or "").strip()
    if sel_id:
        result["selection_agent_id"] = sel_id
    # Glass keeps aria-label "Stop generation" visible after completion; prefer
    # agent run_state when the probe claimed generating.
    agent_id = str(
        result.get("active_agent_id") or result.get("selection_agent_id") or ""
    ).strip()
    if agent_id and result.get("generating"):
        try:
            from cursor_bridge.glass_agent_run_state import probe_agent_run_state

            run = await probe_agent_run_state(ws_url, agent_id)
            if (
                isinstance(run, dict)
                and run.get("ok")
                and run.get("running") is False
            ):
                result["generating"] = False
                result["empty_basis"] = derive_empty_basis(
                    message_turns=message_turns,
                    recent_messages=[str(x) for x in result.get("recent_messages") or []],
                    has_active_chat=has_active_chat,
                    generating=False,
                )
        except Exception:
            pass
    try:
        maybe_emit_browser_supervision(result["supervision"])
    except Exception:
        pass
    return result


async def select_sidebar_target(
    ws_url: str,
    *,
    expected_title: str = "",
    expected_agent_id: str = "",
    timeout_s: float = 5.0,
) -> dict[str, Any]:
    """Click a sidebar row by Molten/legacy agent id or exact title in the page DOM."""
    import websockets

    from cursor_bridge.glass_services_js import GLASS_SIDEBAR_ROW_ID_FN

    js = (
        "((targetId, targetTitle) => {\n"
        f"{GLASS_SIDEBAR_ROW_ID_FN}\n"
        "  const rowTitle = (el) => {\n"
        "    const titled = el.querySelector('[class*=\"agent-item__title\"]');\n"
        "    if (titled) {\n"
        "      const text = (titled.textContent || '').replace(/\\s+/g, ' ').trim();\n"
        "      if (text) return text;\n"
        "    }\n"
        "    const glassTrig = el.querySelector('.ui-sidebar-menu-button-trigger[role=\"button\"]');\n"
        "    if (glassTrig) {\n"
        "      const text = (glassTrig.textContent || '').replace(/\\s+/g, ' ').trim();\n"
        "      if (text) return text;\n"
        "    }\n"
        "    const raw = (el.innerText || '').trim();\n"
        "    return raw.split('\\n')[0].trim();\n"
        "  };\n"
        "  const rowNodes = () => {\n"
        "    const glass = document.querySelectorAll('[data-perf-id=\"glass-sidebar-agent-row\"]');\n"
        "    if (glass.length > 0) return glass;\n"
        "    const keyed = document.querySelectorAll('li[data-sidebar-item-key], [data-sidebar-item-key]');\n"
        "    if (keyed.length > 0) return keyed;\n"
        "    return document.querySelectorAll('[role=listitem], [role=treeitem]');\n"
        "  };\n"
        "  const rowClickTarget = (el) =>\n"
        "    el.querySelector('.ui-sidebar-menu-button-trigger[role=\"button\"]')\n"
        "    || el.querySelector('a[href*=\"sessionId\"], a[href*=\"chat/agent\"]')\n"
        "    || el.querySelector('button[data-agent-id]')\n"
        "    || el.querySelector('button, a, [role=button]')\n"
        "    || el;\n"
        "  let titleMatches = 0;\n"
        "  for (const el of rowNodes()) {\n"
        "    const title = rowTitle(el);\n"
        "    if (targetTitle && title === targetTitle) titleMatches += 1;\n"
        "  }\n"
        "  if (targetTitle && titleMatches > 1 && !targetId) {\n"
        "    return {clicked: false, reason: 'ambiguous_title'};\n"
        "  }\n"
        "  if (targetId) {\n"
        "    const byId = findGlassSidebarRowByAgentId(targetId);\n"
        "    if (byId) {\n"
        "      const btn = rowClickTarget(byId);\n"
        "      const aid = glassSidebarAgentId(byId);\n"
        "      const title = rowTitle(byId);\n"
        "      btn.click();\n"
        "      return {clicked: true, matched_by: 'agent_id', title, agent_id: aid};\n"
        "    }\n"
        "  }\n"
        "  for (const el of rowNodes()) {\n"
        "    const btn = rowClickTarget(el);\n"
        "    const aid = glassSidebarAgentId(el);\n"
        "    const title = rowTitle(el);\n"
        "    if (!targetId && targetTitle && title === targetTitle) {\n"
        "      btn.click();\n"
        "      return {clicked: true, matched_by: 'title', title, agent_id: aid};\n"
        "    }\n"
        "  }\n"
        "  if (targetId && targetTitle && titleMatches === 1) {\n"
        "    for (const el of rowNodes()) {\n"
        "      const btn = rowClickTarget(el);\n"
        "      const aid = glassSidebarAgentId(el);\n"
        "      const title = rowTitle(el);\n"
        "      if (title === targetTitle) {\n"
        "        btn.click();\n"
        "        return {clicked: true, matched_by: 'title_fallback', title, agent_id: aid};\n"
        "      }\n"
        "    }\n"
        "  }\n"
        "  return {clicked: false};\n"
        "})("
        + json.dumps(expected_agent_id)
        + ", "
        + json.dumps(expected_title)
        + ")"
    )
    async with websockets.connect(ws_url, max_size=2_000_000) as ws:
        await ws.send(
            json.dumps(
                {
                    "id": 1,
                    "method": "Runtime.evaluate",
                    "params": {"expression": js, "returnByValue": True},
                }
            )
        )
        raw = await asyncio.wait_for(_response(ws, 1), timeout_s)
    value = ((raw.get("result") or {}).get("result") or {}).get("value")
    return value if isinstance(value, dict) else {"clicked": False}


async def _response(ws: Any, mid: int) -> dict[str, Any]:
    while True:
        msg = json.loads(await ws.recv())
        if msg.get("id") == mid:
            return msg
