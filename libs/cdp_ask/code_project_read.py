"""Read-only inspection of an existing claude.ai/code/project tab.

Lists targets, attaches one exact match, and evaluates a registered read
script. It does not create a tab, navigate, scroll, or write the composer.
"""

from __future__ import annotations

import socket
from typing import Any

from chat_harvest.models import ClassifyOk, claude_code_project_key
from chat_harvest.readonly_cdp import (
    CODE_PROJECT_READ_SCRIPT,
    ReadonlyCDP,
    bridge_dial_url,
)

_HOUSE_9343 = {
    "display": ":13",
    "profile": "~/.gateway/claude-ai-io",
    "unit": "io-agent-claude.service",
    "basis": "configured",
    "source": "config/web_tab/houses.yaml anthropic_console",
}


def _binding(requested: str, tab: dict[str, Any] | None) -> dict[str, Any]:
    row = tab or {}
    recorded = {
        "id": row.get("id") or row.get("targetId"),
        "title": row.get("title"),
        "url": row.get("url"),
    }
    binding: dict[str, Any] = {
        "requested_cdp_url": requested,
        "dial_cdp_url": bridge_dial_url(requested),
        "execution_hostname": socket.gethostname(),
        "tab": {key: value for key, value in recorded.items() if value},
    }
    if requested.endswith(":9343"):
        binding["house"] = dict(_HOUSE_9343)
    return binding


def _envelope(
    classified: ClassifyOk,
    *,
    outcome: str,
    code: str | None,
    reason: str | None,
    cdp_url: str,
    tab: dict[str, Any] | None,
    looked: bool,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "outcome": outcome,
        "site": classified.site,
        "conversation_id": classified.conversation_id,
        "url": classified.url,
        "opened_on_demand": False,
        "code": code,
        "reason": reason,
        "binding": _binding(cdp_url, tab),
        "observation": {
            "looked": looked,
            "source": "dom.observation",
            "content_kind": "untrusted_page_text",
        },
    }
    if extra:
        body.update(extra)
    return body


def read_code_project(classified: ClassifyOk, cdp_url: str) -> dict[str, Any]:
    """Return mounted committed turns and the composer draft, or a refusal."""
    cdp = ReadonlyCDP(cdp_url)
    try:
        targets = cdp.list_page_targets()
    except OSError as exc:
        return _envelope(
            classified,
            outcome="unreachable",
            code="unreachable",
            reason=str(exc),
            cdp_url=cdp_url,
            tab=None,
            looked=False,
        )
    key = (classified.project_id, classified.thread_id)
    matches = [
        target
        for target in targets
        if claude_code_project_key(target.get("url") or "") == key
    ]
    if len(matches) > 1:
        return _envelope(
            classified,
            outcome="refused",
            code="ambiguous",
            reason="more than one matching claude.ai/code/project tab",
            cdp_url=cdp_url,
            tab=None,
            looked=False,
            extra={
                "tabs": [
                    {
                        "id": item.get("id"),
                        "title": item.get("title"),
                        "url": item.get("url"),
                    }
                    for item in matches
                ]
            },
        )
    if not matches:
        login = [
            target
            for target in targets
            if "/login" in (target.get("url") or "")
            and "claude.ai" in (target.get("url") or "")
        ]
        if login:
            return _envelope(
                classified,
                outcome="unauthenticated",
                code="unauthenticated",
                reason="claude.ai login page is open and the project tab is not",
                cdp_url=cdp_url,
                tab=login[0],
                looked=False,
            )
        return _envelope(
            classified,
            outcome="no_tab",
            code="no_tab",
            reason="no matching claude.ai/code/project tab",
            cdp_url=cdp_url,
            tab=None,
            looked=False,
        )
    target = matches[0]
    conn = None
    try:
        conn = cdp._page_connection(target)
        raw = cdp.evaluate(conn, CODE_PROJECT_READ_SCRIPT, {"limit": 40})
    except OSError as exc:
        return _envelope(
            classified,
            outcome="unreachable",
            code="unreachable",
            reason=str(exc),
            cdp_url=cdp_url,
            tab=target,
            looked=False,
        )
    finally:
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass
    if not isinstance(raw, dict):
        return _envelope(
            classified,
            outcome="refused",
            code="unreadable",
            reason="code project read did not return an object",
            cdp_url=cdp_url,
            tab=target,
            looked=False,
        )
    if raw.get("login_wall"):
        return _envelope(
            classified,
            outcome="unauthenticated",
            code="unauthenticated",
            reason="project tab is a login wall",
            cdp_url=cdp_url,
            tab=target,
            looked=True,
        )
    draft = raw.get("draft_page_text")
    draft_text = draft if isinstance(draft, str) else ""
    turns = raw.get("turns") if isinstance(raw.get("turns"), list) else []
    return _envelope(
        classified,
        outcome="observed",
        code=None,
        reason=None,
        cdp_url=cdp_url,
        tab=target,
        looked=True,
        extra={
            "mounted_only": True,
            "mounted_turn_count": raw.get("mounted_turn_count"),
            "draft": {
                "page_text": draft_text,
                "characters": len(draft_text),
            },
            "turns": turns,
        },
    )
