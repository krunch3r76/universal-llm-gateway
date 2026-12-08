"""MCP chat_session tool — thin httpx relay to Jupiter CDP-ask chat-session routes.

Ops: harvest (read), probe (read), observe (read), paste (write),
code_project_preflight (read), code_project_submit (write). Product-chat URLs —
grok.com, claude.ai/chat, and claude.ai/code/project/chan_* (optional ?thread=cmsg_*;
probe and observe only; harvest and paste refuse). No claude_bundles, web_chat_relay, or chat_harvest
imports — relay only per [universal:mcp].
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlparse

from mcp_events import record

from tools.relay import _relay

if TYPE_CHECKING:
    from fastmcp import FastMCP


def _delegate_io_claude_house(cdp_url: str | None) -> bool:
    """True when this process is the mcp bridge client and the URL is the io Claude house.

    Jupiter's loopback is not that browser. The gateway forwarder is the
    existing route, and only the bridge client may dial it.
    """
    raw = (cdp_url or "").strip()
    if not raw:
        return False
    parsed = urlparse(raw)
    if parsed.scheme != "http" or parsed.hostname not in ("127.0.0.1", "localhost"):
        return False
    if parsed.port != 9343:
        return False
    from cursor_bridge.cdp_gateway_forwarder import (
        local_ipv4_addresses,
        on_docker_bridge,
    )

    return on_docker_bridge(local_ipv4_addresses())


def register_chat_session_tool(mcp: FastMCP) -> None:
    """Register the chat_session relay on both /mcp/life and /mcp/code."""

    @mcp.tool(title="Chat Session")
    def chat_session(
        op: Literal[
            "harvest",
            "probe",
            "observe",
            "paste",
            "code_project_preflight",
            "code_project_submit",
        ],
        url: str | None = None,
        site: Literal["grok", "claude"] | None = None,
        metadata_only: bool = False,
        include_turns: Literal["none", "last", "range"] = "none",
        limit: int = 10,
        after_turn: int | None = None,
        supersede: bool = False,
        cdp_url: str | None = None,
        prompt_text: str | None = None,
        prompt_uri: str | None = None,
        prompt_path: str | None = None,
        grant: Literal["explicit", "operator"] | None = None,
        wait_reply: bool = False,
        match_terms: list[str] | None = None,
        max_nodes: int | None = None,
        open_on_demand: bool | None = None,
        target_id: str | None = None,
        model_aria: str | None = None,
        draft_sha256: str | None = None,
        payload: str | None = None,
        payload_sha256: str | None = None,
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        """Product-chat harvest, metadata probe, DOM observe, and grant-gated paste.

        Targets grok.com, claude.ai/chat, and claude.ai/code/project/chan_* URLs
        (optional ``?thread=cmsg_*``) via ``/v1/chat-session/*``. Project URLs accept
        ``probe`` and ``observe`` only; ``harvest`` and ``paste`` refuse with structured codes.
        The ``observe`` op returns page text under ``page_text`` keys as untrusted content.
        Cowork CSE URLs must use ``cse_session`` instead.
        """
        if op == "harvest":
            body = {
                k: v
                for k, v in {
                    "url": url,
                    "site": site,
                    "metadata_only": metadata_only,
                    "include_turns": include_turns,
                    "limit": limit,
                    "after_turn": after_turn,
                    "supersede": supersede,
                    "cdp_url": cdp_url,
                }.items()
                if v is not None and v != ""
            }
            result = _relay("POST", "/v1/chat-session/harvest", json_body=body)
            record(
                "mcp.chat_session.harvest",
                outcome=result.get("outcome"),
                site=result.get("site"),
            )
            return result

        if op == "probe":
            body = {
                k: v
                for k, v in {
                    "url": url,
                    "site": site,
                    "metadata_only": metadata_only,
                    "include_turns": include_turns,
                    "limit": limit,
                    "after_turn": after_turn,
                    "supersede": supersede,
                    "cdp_url": cdp_url,
                }.items()
                if v is not None and v != ""
            }
            if _delegate_io_claude_house(cdp_url):
                from tools.chat_session_io_house import run_probe

                return run_probe(body)
            return _relay("POST", "/v1/chat-session/probe", json_body=body)

        if op == "observe":
            body = {
                k: v
                for k, v in {
                    "url": url,
                    "site": site,
                    "cdp_url": cdp_url,
                    "match_terms": match_terms,
                    "max_nodes": max_nodes,
                    "open_on_demand": open_on_demand,
                }.items()
                if v is not None and v != ""
            }
            if _delegate_io_claude_house(cdp_url):
                from tools.chat_session_io_house import run_observe

                return run_observe(body)
            return _relay("POST", "/v1/chat-session/observe", json_body=body)

        if op == "code_project_preflight":
            body = {
                k: v
                for k, v in {
                    "url": url,
                    "grant": grant,
                    "cdp_url": cdp_url,
                }.items()
                if v is not None and v != ""
            }
            if _delegate_io_claude_house(cdp_url):
                from tools.chat_session_io_house import run_preflight

                return run_preflight(body)
            return _relay(
                "POST", "/v1/chat-session/code-project/preflight", json_body=body
            )

        if op == "code_project_submit":
            body = {
                k: v
                for k, v in {
                    "url": url,
                    "grant": grant,
                    "cdp_url": cdp_url,
                    "target_id": target_id,
                    "model_aria": model_aria,
                    "draft_sha256": draft_sha256,
                    "payload": payload,
                    "payload_sha256": payload_sha256,
                    "operation_id": operation_id,
                }.items()
                if v is not None and v != ""
            }
            if _delegate_io_claude_house(cdp_url):
                from tools.chat_session_io_house import run_submit

                return run_submit(body)
            return _relay(
                "POST", "/v1/chat-session/code-project/submit", json_body=body
            )

        body = {
            k: v
            for k, v in {
                "url": url,
                "site": site,
                "prompt_text": prompt_text,
                "prompt_uri": prompt_uri,
                "prompt_path": prompt_path,
                "grant": grant,
                "cdp_url": cdp_url,
                "wait_reply": wait_reply,
            }.items()
            if v is not None and v != "" and v is not False
        }
        result = _relay("POST", "/v1/chat-session/paste", json_body=body)
        record(
            "mcp.chat_session.paste",
            ok=result.get("ok"),
            site=result.get("site"),
        )
        return result
