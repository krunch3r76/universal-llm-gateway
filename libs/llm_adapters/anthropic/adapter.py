"""Anthropic Messages API adapter class.

MCP tool calling uses client-side tool resolution (tool_use blocks executed locally
by the caller's tool loop).  The ``mcp_servers`` Connector field is never injected
automatically; it only appears if the caller explicitly passes it via
``provider_options`` (OAuth/web-only pattern).
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any

from universal_logging import get_logger

from llm_adapters._mcp_entry import (
    ANTHROPIC_AGENTIC_MCP_TOOLS,
    anthropic_mcp_server_entry,
    anthropic_mcp_toolset,
    cache_control_breakpoint_count,
    resolve_anthropic_callback_token,
    resolve_mcp_env,
)
from llm_adapters.anthropic._helpers import (
    _build_anthropic_output_format,
    _build_anthropic_thinking,
    _build_anthropic_tool,
    _dedupe_preserve_order,
    _is_claude4_model,
)
from llm_adapters.capability_dispatch import resolve_dispatch

if TYPE_CHECKING:
    from llm_adapters import FrontierRequest, LLMRequest

logger = get_logger(__name__)

_ANTHROPIC_VERSION = "2023-06-01"
_ANTHROPIC_BETA_MCP = "mcp-client-2025-11-20"
_ANTHROPIC_BETA_INTERLEAVED = "interleaved-thinking-2025-05-14"
_ANTHROPIC_BETA_CONTEXT = "context-management-2025-06-27"
_ANTHROPIC_BETA_COMPACT = "compact-2026-01-12"
_ANTHROPIC_BETA_FAST = "fast-mode-2026-02-01"
_ANTHROPIC_BETA_CODE_EXEC = "code-execution-2025-08-25"
_ANTHROPIC_BETA_SKILLS = "skills-2025-10-02"
_CODE_EXEC_TOOL = {"type": "code_execution_20250825", "name": "code_execution"}
_THINKING_BLOCK_TYPES = frozenset({"thinking", "redacted_thinking"})


def _join_content_text_segments(content: list[Any] | None) -> str:
    """Join text blocks, splitting at non-thinking non-text blocks with blank lines."""
    segments: list[str] = []
    current: list[str] = []
    for block in content or []:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            current.append(str(block.get("text", "")))
        elif btype in _THINKING_BLOCK_TYPES:
            continue
        else:
            if current:
                segments.append("".join(current))
                current = []
    if current:
        segments.append("".join(current))
    return "\n\n".join(part for part in segments if part)


class AnthropicAdapter:
    """Anthropic Messages API — x-api-key auth, client-side tool resolution."""

    def __init__(self, *, api_key: str, base_url: str | None = None) -> None:
        self._api_key = api_key
        self._base = (
            base_url or os.getenv("ANTHROPIC_BASE_URL", "https://api.anthropic.com")
        ).rstrip("/")

    @property
    def provider_label(self) -> str:
        return "anthropic"

    def build_request(
        self,
        req: LLMRequest,
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        resolved_max_tokens = resolve_dispatch(
            req.model, requested_max_output=req.max_tokens
        ).max_output.resolved
        if req.max_tokens is not None and resolved_max_tokens != req.max_tokens:
            logger.info(
                "Clamped Anthropic max_tokens from %d to %d for model=%s",
                req.max_tokens,
                resolved_max_tokens,
                req.model,
            )
        headers: dict[str, str] = {
            "x-api-key": self._api_key,
            "anthropic-version": _ANTHROPIC_VERSION,
            "content-type": "application/json",
        }
        body: dict[str, Any] = {
            "model": req.model,
            "max_tokens": resolved_max_tokens,
            "messages": req.messages,
        }
        if req.system:
            body["system"] = req.system
        if req.temperature is not None:
            body["temperature"] = req.temperature
        if req.top_p is not None:
            body["top_p"] = req.top_p
        if req.stop_sequences is not None:
            body["stop_sequences"] = req.stop_sequences
        url = f"{self._base}/v1/messages"
        return url, headers, body

    def build_frontier_request(
        self,
        req: FrontierRequest,
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        headers: dict[str, str] = {
            "x-api-key": self._api_key,
            "anthropic-version": _ANTHROPIC_VERSION,
            "content-type": "application/json",
        }
        body: dict[str, Any] = {
            "model": req.model,
            "messages": list(req.messages),
        }
        if req.system:
            body["system"] = req.system
        if req.temperature is not None:
            body["temperature"] = req.temperature
        if req.top_p is not None:
            body["top_p"] = req.top_p
        if req.stop_sequences is not None:
            body["stop_sequences"] = req.stop_sequences

        thinking_config = _build_anthropic_thinking(req.thinking)
        if thinking_config is not None:
            body["thinking"] = thinking_config
        # Pure consumer: ``req.max_tokens`` is the resolved int from the single
        # ``CapabilityDispatch`` boundary (cross-knob budget bump + ceiling
        # clamp already applied upstream in ``gen_params``).
        body["max_tokens"] = req.max_tokens

        if req.remote_mcp:
            if req.mcp_tool_loop:
                raise ValueError(
                    "remote_mcp=True is mutually exclusive with mcp_tool_loop=True"
                )
            # Anthropic's MCP descriptor lives in body["mcp_servers"], never in
            # req.tools. Any tool present alongside remote_mcp=True is a client-
            # side function that cannot fire (loop disabled) — fail loudly.
            if req.tools:
                raise ValueError(
                    "remote_mcp=True rejects any req.tools for Anthropic "
                    "(client-side tools cannot fire with the loop disabled)"
                )
            url, _admin_token = resolve_mcp_env()
            token = resolve_anthropic_callback_token()
            server_entry = anthropic_mcp_server_entry(url, token)
            existing_servers = body.get("mcp_servers") or []
            body["mcp_servers"] = [*existing_servers, server_entry]
            # Anthropic (2026-04) requires each defined mcp_servers entry to be
            # referenced by an `mcp_toolset` tool; otherwise the API 400s with
            # "MCP server '<name>' is defined but not referenced". The adapter
            # synthesizes this entry — caller-supplied req.tools is still
            # rejected above (strict contract intact).
            # Frontier dispatch (team_dispatch to remote-connector cards) has
            # no header profile and no contract-named tool list on
            # FrontierRequest, so it uses the agentic set. The shared helper
            # is the same JSON the cloud-proxy inject path builds.
            body["tools"] = [
                *(body.get("tools") or []),
                anthropic_mcp_toolset(
                    server_entry["name"],
                    ANTHROPIC_AGENTIC_MCP_TOOLS,
                    existing_breakpoints=cache_control_breakpoint_count(body),
                ),
            ]
        else:
            tools_list: list[dict[str, Any]] = []
            if req.tools:
                for t in req.tools:
                    mapped_tool = _build_anthropic_tool(t)
                    if mapped_tool is not None:
                        tools_list.append(mapped_tool)
            if tools_list:
                body["tools"] = tools_list
        if req.tool_choice is not None:
            body["tool_choice"] = req.tool_choice

        output_config: dict[str, Any] = {}
        if req.response_format:
            output_config["format"] = _build_anthropic_output_format(
                req.response_format
            )
        if req.effort is not None and thinking_config is not None:
            output_config["effort"] = req.effort
        elif req.effort is not None:
            logger.info(
                "Stripping effort=%s for model=%s (no thinking config)",
                req.effort,
                req.model,
            )
        if output_config:
            body["output_config"] = output_config

        opts = (req.provider_options or {}).get("anthropic", {})
        for key, value in opts.items():
            if key == "betas":
                continue
            if key == "output_config" and isinstance(value, dict):
                merged = dict(value)
                merged.update(body.get("output_config", {}))
                body["output_config"] = merged
                continue
            if key not in body:
                body[key] = value

        auto_betas: list[str] = []
        if thinking_config is not None and _is_claude4_model(req.model):
            auto_betas.append(_ANTHROPIC_BETA_INTERLEAVED)

        context_management = body.get("context_management")
        if isinstance(context_management, dict):
            auto_betas.append(_ANTHROPIC_BETA_CONTEXT)
            edits = context_management.get("edits")
            if isinstance(edits, list) and any(
                isinstance(edit, dict)
                and str(edit.get("type", "")).startswith("compact")
                for edit in edits
            ):
                auto_betas.append(_ANTHROPIC_BETA_COMPACT)

        if opts.get("speed") == "fast":
            auto_betas.append(_ANTHROPIC_BETA_FAST)

        # mcp_servers beta — only fires if caller explicitly passed mcp_servers
        # via provider_options (OAuth/Connector escape hatch, not auto-injected)
        if body.get("mcp_servers"):
            auto_betas.append(_ANTHROPIC_BETA_MCP)

        if req.skills_mount:
            container_skills: list[dict[str, Any]] = []
            for entry in req.skills_mount:
                if not isinstance(entry, dict):
                    continue
                skill_id = entry.get("skill_id")
                if not skill_id:
                    continue
                kind = str(entry.get("type") or "custom")
                container_skills.append(
                    {
                        "type": kind,
                        "skill_id": skill_id,
                        "version": str(entry.get("version") or "latest"),
                    }
                )
            if container_skills:
                container = dict(body.get("container") or {})
                container["skills"] = container_skills
                body["container"] = container
                tools_list = list(body.get("tools") or [])
                if not any(
                    isinstance(t, dict) and t.get("name") == "code_execution"
                    for t in tools_list
                ):
                    tools_list.append(_CODE_EXEC_TOOL)
                body["tools"] = tools_list
                auto_betas.extend([_ANTHROPIC_BETA_CODE_EXEC, _ANTHROPIC_BETA_SKILLS])

        explicit_betas = opts.get("betas", [])
        if isinstance(explicit_betas, list):
            beta_values = [*explicit_betas, *auto_betas]
        else:
            beta_values = auto_betas
        if beta_values:
            headers["anthropic-beta"] = ",".join(_dedupe_preserve_order(beta_values))

        url = f"{self._base}/v1/messages"
        return url, headers, body

    def parse_frontier_response(self, response_data: dict[str, Any]) -> dict[str, Any]:
        thinking_parts: list[str] = []
        thinking_blocks: list[dict[str, Any]] = []
        tool_calls: list[dict[str, Any]] = []
        server_tool_calls: list[dict[str, Any]] = []

        for block in response_data.get("content") or []:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "thinking":
                thinking_blocks.append(block)
                thinking_parts.append(str(block.get("thinking", "")))
            elif btype == "redacted_thinking":
                thinking_blocks.append(block)
            elif btype == "tool_use":
                tool_calls.append(
                    {
                        "id": block.get("id"),
                        "name": block.get("name"),
                        "input": block.get("input"),
                    }
                )
            elif btype == "mcp_tool_use":
                tool_calls.append(
                    {
                        "id": block.get("id"),
                        "name": block.get("name"),
                        "input": block.get("input"),
                        "server_name": block.get("server_name"),
                        "kind": "mcp_tool_use",
                    }
                )
                server_tool_calls.append(block)
            elif btype == "mcp_tool_result":
                server_tool_calls.append(block)
            elif btype in {
                "server_tool_use",
                "web_search_tool_result",
                "web_fetch_tool_result",
                "code_execution_tool_result",
            }:
                server_tool_calls.append(block)

        # Anthropic's `usage` block per the Messages API reference
        # (https://docs.anthropic.com/en/api/messages) contains exactly:
        # input_tokens, output_tokens, cache_creation_input_tokens,
        # cache_read_input_tokens. There is no separate `thinking_tokens`
        # field — thinking is included inside `output_tokens` and "is counted
        # towards your max_tokens limit" per the extended-thinking doc
        # (https://docs.anthropic.com/en/docs/build-with-claude/extended-thinking).
        # The streaming SSE `message_delta.usage` payload also follows this
        # shape; see the documented examples at
        # https://docs.anthropic.com/en/api/messages-streaming
        # We therefore report `reasoning_tokens=None` (OpenAI-convention field
        # absent for this provider). Anthropic's thinking cost is fully
        # accounted for inside `output_tokens` — do NOT treat None as zero
        # cost. To detect whether thinking occurred, inspect the structured
        # `thinking` field below rather than `usage.reasoning_tokens`.
        u = response_data.get("usage") or {}
        usage: dict[str, Any] = {
            "input_tokens": int(u.get("input_tokens") or 0),
            "output_tokens": int(u.get("output_tokens") or 0),
            "reasoning_tokens": None,
            "cached_tokens": int(u.get("cache_read_input_tokens") or 0) or None,
            "cache_write_tokens": int(u.get("cache_creation_input_tokens") or 0)
            or None,
        }

        thinking: dict[str, Any] | None = None
        if thinking_blocks:
            thinking = {
                "text": "".join(thinking_parts) or None,
                "encrypted_content": None,
                # Anthropic does not report a thinking-token count separately
                # from output_tokens (see comment above). None = "not reported
                # by this provider", not "zero".
                "tokens": None,
                "blocks": thinking_blocks,
            }

        container_raw = response_data.get("container")
        container_id: str | None = None
        if isinstance(container_raw, dict):
            cid = container_raw.get("id")
            container_id = str(cid) if cid else None

        parsed: dict[str, Any] = {
            "content": _join_content_text_segments(response_data.get("content")),
            "model": str(response_data.get("model", "")),
            "provider": "anthropic",
            "usage": usage,
            "thinking": thinking,
            "finish_reason": response_data.get("stop_reason"),
            "tool_calls": tool_calls or None,
            "server_tool_calls": server_tool_calls or None,
            "response_id": response_data.get("id"),
            "container_id": container_id,
            "raw": response_data,
        }
        # Forward provider-supplied stop_details when present (e.g. refusal
        # category/explanation). Do not invent the field when absent.
        if "stop_details" in response_data:
            parsed["stop_details"] = response_data["stop_details"]
        return parsed

    def append_pause_turn_continuation(
        self,
        body: dict[str, Any],
        raw_response: dict[str, Any],
    ) -> None:
        """Append assistant turn and reuse ``container.id`` after ``pause_turn``."""
        body["messages"].append(
            {
                "role": "assistant",
                "content": raw_response.get("content", []),
            }
        )
        container = raw_response.get("container")
        if isinstance(container, dict):
            container_id = container.get("id")
            if container_id:
                body.setdefault("container", {})["id"] = container_id

    def append_tool_round(
        self,
        body: dict[str, Any],
        raw_response: dict[str, Any],
        tool_results: list[dict[str, Any]],
    ) -> None:
        """Append assistant content + tool_result blocks for the next Anthropic turn."""
        body["messages"].append(
            {
                "role": "assistant",
                "content": raw_response.get("content", []),
            }
        )
        result_blocks: list[dict[str, Any]] = []
        for tr in tool_results:
            block: dict[str, Any] = {
                "type": "tool_result",
                "tool_use_id": tr["id"],
                "content": tr["content"],
            }
            if tr.get("ok") is False:
                block["is_error"] = True
            result_blocks.append(block)
        body["messages"].append({"role": "user", "content": result_blocks})

    def strip_tools(self, body: dict[str, Any]) -> None:
        """Remove tool inventory from the body for a no-tools synthesis turn.

        Drops ``tools``, ``tool_choice``, and ``mcp_servers`` so the next
        request sent to Anthropic carries no tool inventory. The conversation
        history (assistant ``tool_use`` blocks + user ``tool_result`` blocks
        already in ``messages``) is preserved so the model can summarize from
        what it learned.
        """
        body.pop("tools", None)
        body.pop("tool_choice", None)
        body.pop("mcp_servers", None)

    def append_exhaustion_advisory(self, body: dict[str, Any], text: str) -> None:
        """Append a final user message carrying the exhaustion advisory.

        Anthropic accepts consecutive ``user`` messages (the prior message is
        typically a ``user`` carrying ``tool_result`` blocks from the last
        round); the API concatenates them as the assistant's next prompt.
        """
        messages = body.setdefault("messages", [])
        messages.append({"role": "user", "content": text})

    def extract_text(self, response_data: dict[str, Any]) -> str:
        return _join_content_text_segments(response_data.get("content"))

    def extract_usage(self, response_data: dict[str, Any]) -> dict[str, int]:
        u = response_data.get("usage") or {}
        return {
            "input_tokens": int(u.get("input_tokens") or 0),
            "output_tokens": int(u.get("output_tokens") or 0),
        }
