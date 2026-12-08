"""Product-chat harvest and probe — site-neutral, no CSE lane identity."""

from __future__ import annotations

import asyncio

from chat_harvest.claude_chat_adapter import execute_claude_harvest
from chat_harvest.dom_observation_request import InvalidCdpUrl, validate_cdp_url
from chat_harvest.grok_adapter import execute_grok_harvest
from chat_harvest.models import (
    ClassifyOk,
    ClassifyRefuse,
    classify_chat_url,
    claude_code_project_key,
)
from chat_harvest.readonly_cdp import ReadonlyCDP, bridge_dial_url
from web_chat_relay.grok_session import DEFAULT_CDP_URL

from cdp_ask.chat_session_events import emit, mcp_chat_session_harvested
from cdp_ask.chat_session_models import ChatHarvestRequest, ChatHarvestResponse


def _emit_harvested(response: ChatHarvestResponse) -> None:
    if not response.site:
        return
    conflict_ordinal = response.conflict.ordinal if response.conflict else None
    emit(
        mcp_chat_session_harvested(
            site=response.site,
            conversation_id=response.conversation_id or "",
            outcome=response.outcome,
            turn_count=response.turn_count,
            archive_uri=response.archive_uri,
            archive_sha256=response.archive_sha256,
            code=response.code,
            conflict_ordinal=conflict_ordinal,
            opened_on_demand=response.opened_on_demand,
        )
    )


def _should_emit_harvested(
    req: ChatHarvestRequest, response: ChatHarvestResponse
) -> bool:
    return not req.metadata_only or response.opened_on_demand


def _probe_binding(
    requested_cdp_url: str,
    *,
    tab: dict | None,
    tabs: list[dict] | None = None,
) -> dict:
    import socket

    row = tab or {}
    recorded = {
        "id": row.get("id") or row.get("targetId"),
        "title": row.get("title"),
        "url": row.get("url"),
    }
    binding: dict = {
        "requested_cdp_url": requested_cdp_url,
        "dial_cdp_url": bridge_dial_url(requested_cdp_url),
        "execution_hostname": socket.gethostname(),
        "tab": {k: v for k, v in recorded.items() if v},
    }
    if tabs:
        binding["tabs"] = [
            {
                "id": item.get("id") or item.get("targetId"),
                "title": item.get("title"),
                "url": item.get("url"),
            }
            for item in tabs
        ]
    if requested_cdp_url.endswith(":9343"):
        binding["house"] = {
            "display": ":13",
            "profile": "~/.gateway/claude-ai-io",
            "unit": "io-agent-claude.service",
            "basis": "configured",
            "source": "config/web_tab/houses.yaml anthropic_console",
        }
    return binding


async def _probe_claude_code_project(
    classified: ClassifyOk,
    cdp_url: str,
) -> ChatHarvestResponse:
    try:
        validated = validate_cdp_url((cdp_url or "").strip() or DEFAULT_CDP_URL)
    except InvalidCdpUrl:
        return ChatHarvestResponse(
            outcome="refused",
            site=classified.site,
            conversation_id=classified.conversation_id,
            url=classified.url,
            code="invalid_cdp_url",
            reason="cdp_url must be loopback http",
        )
    try:
        targets = await asyncio.to_thread(ReadonlyCDP(validated).list_page_targets)
    except OSError as exc:
        return ChatHarvestResponse(
            outcome="unreachable",
            site=classified.site,
            conversation_id=classified.conversation_id,
            url=classified.url,
            code="unreachable",
            reason=str(exc),
            tab_present=None,
            binding=_probe_binding(validated, tab=None),
        )
    key = (classified.project_id, classified.thread_id)
    matches = [t for t in targets if claude_code_project_key(t.get("url") or "") == key]
    if len(matches) > 1:
        return ChatHarvestResponse(
            outcome="refused",
            site=classified.site,
            conversation_id=classified.conversation_id,
            url=classified.url,
            code="ambiguous",
            reason="more than one matching claude.ai/code/project tab",
            tab_present=True,
            binding=_probe_binding(validated, tab=None, tabs=matches),
        )
    if len(matches) == 1:
        return ChatHarvestResponse(
            outcome="harvested",
            site=classified.site,
            conversation_id=classified.conversation_id,
            url=classified.url,
            tab_present=True,
            binding=_probe_binding(validated, tab=matches[0]),
        )
    login = [
        t
        for t in targets
        if "/login" in (t.get("url") or "") and "claude.ai" in (t.get("url") or "")
    ]
    if login:
        return ChatHarvestResponse(
            outcome="unauthenticated",
            site=classified.site,
            conversation_id=classified.conversation_id,
            url=classified.url,
            code="unauthenticated",
            reason="claude.ai login page is open and the project tab is not",
            tab_present=False,
            binding=_probe_binding(validated, tab=login[0]),
        )
    return ChatHarvestResponse(
        outcome="no_tab",
        site=classified.site,
        conversation_id=classified.conversation_id,
        url=classified.url,
        code="no_tab",
        reason="no matching claude.ai/code/project tab",
        tab_present=False,
        binding=_probe_binding(validated, tab=None),
    )


async def execute_harvest(req: ChatHarvestRequest) -> ChatHarvestResponse:
    """Full harvest: classify, attach, archive transcript, optional inline view.

    ``claude_code_project`` URLs are probe/observe only. Full harvest returns
    ``claude_code_project_harvest_unsupported``; paste uses
    ``claude_code_project_paste_unsupported`` (see ``chat_session_paste``).
    Both refuse codes return HTTP 200 with a refused body (D4), not 409.
    """
    classified = classify_chat_url(req.url, site=req.site)
    if isinstance(classified, ClassifyRefuse):
        return ChatHarvestResponse(
            outcome="refused",
            code=classified.code,
            reason=classified.reason,
        )

    cdp_url = (req.cdp_url or "").strip() or DEFAULT_CDP_URL

    if classified.url_kind == "claude_code_project":
        if not req.metadata_only:
            return ChatHarvestResponse(
                outcome="refused",
                site=classified.site,
                conversation_id=classified.conversation_id,
                url=classified.url,
                code="claude_code_project_harvest_unsupported",
                reason=("claude.ai/code/project URLs support probe and observe only"),
            )
        return await _probe_claude_code_project(classified, cdp_url)

    if not classified.conversation_id:
        return ChatHarvestResponse(
            outcome="no_conversation",
            site=classified.site,
            conversation_id="",
            url=classified.url,
        )

    if classified.site == "grok":
        result = await execute_grok_harvest(
            url=classified.url,
            site=classified.site,
            conversation_id=classified.conversation_id,
            cdp_url=cdp_url,
            include_turns=req.include_turns,
            limit=req.limit,
            after_turn=req.after_turn,
            supersede=req.supersede,
            metadata_only=req.metadata_only,
        )
        if _should_emit_harvested(req, result):
            _emit_harvested(result)
        return result

    if classified.site == "claude":
        result = await execute_claude_harvest(
            url=classified.url,
            site=classified.site,
            conversation_id=classified.conversation_id,
            cdp_url=cdp_url,
            include_turns=req.include_turns,
            limit=req.limit,
            after_turn=req.after_turn,
            supersede=req.supersede,
            metadata_only=req.metadata_only,
        )
        if _should_emit_harvested(req, result):
            _emit_harvested(result)
        return result

    return ChatHarvestResponse(
        outcome="refused",
        site=classified.site,
        conversation_id=classified.conversation_id,
        url=classified.url,
        code="unsupported_site",
        reason=f"unsupported site for harvest: {classified.site!r}",
    )


async def execute_probe(req: ChatHarvestRequest) -> ChatHarvestResponse:
    """Metadata-only probe — no archive; emits when open-on-demand mints a tab."""
    probe_req = req.model_copy(update={"metadata_only": True})
    return await execute_harvest(probe_req)
