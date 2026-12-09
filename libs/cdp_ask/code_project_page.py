"""CDP tab match and live code-project page reads."""

from __future__ import annotations

import hashlib
import unicodedata
from typing import Any

from chat_harvest.dom_observation_request import InvalidCdpUrl, validate_cdp_url
from chat_harvest.models import (
    ClassifyOk,
    ClassifyRefuse,
    classify_chat_url,
    claude_code_project_key,
)
from chat_harvest.readonly_cdp import ReadonlyCDP, bridge_dial_url
from claude_bundles.cdp_registry.tab_rows_reopen import select_page_by_target_id
from claude_bundles.compose_attest import approval_mode_chip, compose_mode_fingerprint
from claude_bundles.skills_ui_panel import connect_cdp
from web_chat_relay.grok_session import DEFAULT_CDP_URL

_COLLECT_JS = """
() => {
  const composer = document.querySelector('[data-testid="code-prompt-input"]');
  const draft = composer ? (composer.innerText || composer.textContent || '') : '';
  let modelAria = '';
  for (const el of document.querySelectorAll('button, [role="button"]')) {
    const aria = (el.getAttribute('aria-label') || '').trim();
    if (/^Model:/i.test(aria)) {
      modelAria = aria;
      break;
    }
  }
  let stopVisible = false;
  for (const el of document.querySelectorAll('button, [role="button"]')) {
    if (el.offsetParent === null) continue;
    const aria = (el.getAttribute('aria-label') || '').trim();
    const testid = el.getAttribute('data-testid') || '';
    const name = aria || (el.innerText || '').trim();
    const stopName = /^(stop generating|stop response|stop)$/i.test(name);
    const stopTid = /(?:^|[-_])stop(?:$|[-_])/i.test(testid);
    if (stopName || stopTid) {
      stopVisible = true;
      break;
    }
  }
  let dialogVisible = false;
  for (const el of document.querySelectorAll('[role="dialog"]')) {
    if (el.offsetParent !== null) {
      dialogVisible = true;
      break;
    }
  }
  const turns = [];
  for (const el of document.querySelectorAll('[data-turn-key]')) {
    const key = el.getAttribute('data-turn-key') || '';
    const text = (el.innerText || el.textContent || '').trim();
    if (key) turns.push({ key, text });
  }
  return { draft, modelAria, stopVisible, dialogVisible, turns };
}
"""


def normalize_project_text(text: str) -> str:
    return unicodedata.normalize("NFC", text or "").rstrip()


def payload_sha256(text: str) -> str:
    return hashlib.sha256(normalize_project_text(text).encode()).hexdigest()


def classify_project(url: str) -> ClassifyOk | dict[str, Any]:
    classified = classify_chat_url(url)
    if isinstance(classified, ClassifyRefuse):
        return {
            "outcome": "refused",
            "code": classified.code,
            "reason": classified.reason,
        }
    if classified.url_kind != "claude_code_project":
        return {
            "outcome": "refused",
            "code": "unsupported_url",
            "reason": "url is not a claude.ai/code/project conversation",
        }
    return classified


def resolve_cdp(cdp_url: str | None) -> str | dict[str, Any]:
    try:
        return validate_cdp_url((cdp_url or "").strip() or DEFAULT_CDP_URL)
    except InvalidCdpUrl:
        return {
            "outcome": "refused",
            "code": "invalid_cdp_url",
            "reason": "cdp_url must be loopback http",
        }


def matching_targets(validated_cdp: str, project_url: str) -> list[dict[str, str]]:
    key = claude_code_project_key(project_url)
    if key is None:
        return []
    targets = ReadonlyCDP(validated_cdp).list_page_targets()
    out: list[dict[str, str]] = []
    for row in targets:
        if row.get("type") != "page":
            continue
        page_url = row.get("url") or ""
        if claude_code_project_key(page_url) == key:
            tid = str(row.get("id") or "").strip()
            if tid:
                out.append({"target_id": tid, "url": page_url})
    return out


def tab_resolution(
    validated_cdp: str, project_url: str, *, want_target_id: str | None = None
) -> dict[str, Any]:
    try:
        matches = matching_targets(validated_cdp, project_url)
    except OSError as exc:
        return {"outcome": "unreachable", "code": "unreachable", "reason": str(exc)}
    if not matches:
        return {"outcome": "no_tab", "code": "no_tab", "reason": "no matching tab"}
    if want_target_id:
        tid = want_target_id.strip()
        exact = [m for m in matches if m["target_id"] == tid]
        if not exact:
            return {
                "outcome": "conflict",
                "code": "conflict",
                "reason": "target_id does not match an open project tab",
            }
        return {"outcome": "ok", "match": exact[0]}
    if len(matches) > 1:
        return {
            "outcome": "ambiguous",
            "code": "ambiguous",
            "reason": "multiple matching project tabs",
        }
    return {"outcome": "ok", "match": matches[0]}


def permission_refused(chip: str, dialog_visible: bool) -> bool:
    if dialog_visible:
        return True
    return chip in ("manual", "unknown")


async def read_live(page: Any) -> dict[str, Any]:
    dom = await page.evaluate(_COLLECT_JS)
    fp = await compose_mode_fingerprint(page)
    chip = approval_mode_chip(fp)
    norm_draft = normalize_project_text(str(dom.get("draft") or ""))
    return {
        "url": page.url,
        "target_id": getattr(page, "target_id", None) or "",
        "model_aria": str(dom.get("modelAria") or ""),
        "generation": "generating" if dom.get("stopVisible") else "idle",
        "permission": "dialog" if dom.get("dialogVisible") else chip,
        "approval_chip": chip,
        "dialog_visible": bool(dom.get("dialogVisible")),
        "draft_text": norm_draft,
        "draft_sha256": payload_sha256(norm_draft)
        if norm_draft
        else payload_sha256(""),
        "draft_len": len(norm_draft),
        "turns": list(dom.get("turns") or []),
        "stop_visible": bool(dom.get("stopVisible")),
    }


async def attach_page(validated_cdp: str, target_id: str) -> tuple[Any, Any]:
    dial = bridge_dial_url(validated_cdp)
    pw, _browser, ctx, _page0 = await connect_cdp(dial)
    page = await select_page_by_target_id(ctx, target_id)
    return page, pw


def find_existing_turn(turns: list[dict[str, Any]], payload: str) -> str | None:
    norm_payload = normalize_project_text(payload)
    for row in turns:
        if normalize_project_text(str(row.get("text") or "")) == norm_payload:
            key = str(row.get("key") or "").strip()
            if key:
                return key
    return None


async def await_committed_turn(
    page: Any,
    norm_payload: str,
    *,
    prev_turns: list[dict[str, Any]],
    budget_s: float = 8.0,
) -> str | None:
    seen = {str(t.get("key") or "") for t in prev_turns}
    steps = int(budget_s / 0.25)
    for _ in range(steps):
        live = await read_live(page)
        for row in live["turns"]:
            key = str(row.get("key") or "")
            if key and key not in seen:
                if normalize_project_text(str(row.get("text") or "")) == norm_payload:
                    if live["draft_text"] != norm_payload:
                        return key
        await page.wait_for_timeout(250)
    return None
