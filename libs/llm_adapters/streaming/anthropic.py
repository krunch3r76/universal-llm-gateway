"""Anthropic SSE reducer to raw Anthropic message dict shape."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from sse.protocols import SSEMessage, SSEProviderError


@dataclass
class _AnthropicState:
    """Mutable reducer state for a single Anthropic stream."""

    content: list[dict[str, Any]] = field(default_factory=list)
    usage: dict[str, int] = field(
        default_factory=lambda: {
            "input_tokens": 0,
            "output_tokens": 0,
            "thinking_tokens": 0,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
        }
    )
    model: str = ""
    id: str = ""
    stop_reason: str | None = None
    stop_details: Any | None = None
    _block_type: str | None = None
    _text_buf: str = ""
    _partial_json: str = ""
    _thinking_buf: str = ""
    _thinking_signature: str | None = None
    _tool_id: str | None = None
    _tool_name: str | None = None
    _mcp_server_name: str | None = None
    _mcp_result_tool_use_id: str | None = None
    _mcp_result_is_error: bool = False
    _mcp_result_content: Any | None = None
    _redacted_data: str | None = None
    container: dict[str, Any] | None = None


class AnthropicReducer:
    """Reduce Anthropic SSE events to raw Anthropic Messages API response shape."""

    DEFAULT_STALL_TIMEOUT: float = 60.0

    def initial_state(self) -> _AnthropicState:
        return _AnthropicState()

    def reduce(self, state: _AnthropicState, event: SSEMessage) -> bool:
        payload = self._parse_payload(event)
        event_type = str(payload.get("type") or "")
        if not event_type:
            return False

        if event_type == "message_start":
            self._on_message_start(state, payload)
        elif event_type == "content_block_start":
            self._on_content_block_start(state, payload)
        elif event_type == "content_block_delta":
            self._on_content_block_delta(state, payload)
        elif event_type == "content_block_stop":
            self._on_content_block_stop(state)
        elif event_type == "message_delta":
            self._on_message_delta(state, payload)
        elif event_type == "message_stop":
            return True
        return False

    def terminal_error(self, state: _AnthropicState, event: SSEMessage) -> None:
        _ = state
        try:
            payload = self._parse_payload(event)
        except Exception:
            payload = {"raw": event.data}
        raise SSEProviderError(f"Anthropic stream error: {payload}")

    @staticmethod
    def to_terminal_dict(state: _AnthropicState) -> dict[str, Any]:
        """Convert reducer state to raw Anthropic response dict shape."""
        payload: dict[str, Any] = {
            "id": state.id,
            "model": state.model,
            "stop_reason": state.stop_reason,
            "type": "message",
            "content": state.content,
            "usage": state.usage,
        }
        if state.stop_details is not None:
            payload["stop_details"] = state.stop_details
        if state.container:
            payload["container"] = state.container
        return payload

    @staticmethod
    def _parse_payload(event: SSEMessage) -> dict[str, Any]:
        if isinstance(event.data, dict):
            return event.data
        try:
            loaded = json.loads(event.data)
        except json.JSONDecodeError:
            return {}
        return loaded if isinstance(loaded, dict) else {}

    @staticmethod
    def _on_message_start(state: _AnthropicState, payload: dict[str, Any]) -> None:
        message = payload.get("message")
        if not isinstance(message, dict):
            return
        state.id = str(message.get("id") or "")
        state.model = str(message.get("model") or "")
        state.stop_reason = message.get("stop_reason")
        container = message.get("container")
        if isinstance(container, dict):
            state.container = dict(container)
        usage = message.get("usage")
        if isinstance(usage, dict):
            AnthropicReducer._overwrite_usage_fields(state, usage)

    @staticmethod
    def _overwrite_usage_fields(state: _AnthropicState, usage: dict[str, Any]) -> None:
        """Merge usage counts by overwrite when keys are present (message_delta is cumulative)."""
        for key in (
            "input_tokens",
            "cache_read_input_tokens",
            "cache_creation_input_tokens",
        ):
            if key in usage:
                state.usage[key] = int(usage.get(key) or 0)

    @staticmethod
    def _on_content_block_start(
        state: _AnthropicState, payload: dict[str, Any]
    ) -> None:
        block = payload.get("content_block")
        if not isinstance(block, dict):
            return
        block_type = str(block.get("type") or "")
        state._block_type = block_type or None
        state._text_buf = ""
        state._partial_json = ""
        state._thinking_buf = ""
        state._thinking_signature = None
        state._tool_id = None
        state._tool_name = None
        state._mcp_server_name = None
        state._mcp_result_tool_use_id = None
        state._mcp_result_is_error = False
        state._mcp_result_content = None
        state._redacted_data = None

        if block_type in {"tool_use", "mcp_tool_use"}:
            state._tool_id = str(block.get("id") or "")
            state._tool_name = str(block.get("name") or "")
            if block_type == "mcp_tool_use":
                server = block.get("server_name")
                state._mcp_server_name = str(server) if server else None
                inp = block.get("input")
                if isinstance(inp, dict) and inp:
                    state._partial_json = json.dumps(inp)
        elif block_type == "mcp_tool_result":
            state._mcp_result_tool_use_id = str(block.get("tool_use_id") or "")
            state._mcp_result_is_error = bool(block.get("is_error"))
            content = block.get("content")
            if content is not None:
                state._mcp_result_content = content
                if isinstance(content, str):
                    state._text_buf = content
        elif block_type == "thinking":
            signature = block.get("signature")
            state._thinking_signature = (
                str(signature) if isinstance(signature, str) else None
            )
        elif block_type == "redacted_thinking":
            redacted = block.get("data")
            if isinstance(redacted, str):
                state._redacted_data = redacted

    @staticmethod
    def _on_content_block_delta(
        state: _AnthropicState, payload: dict[str, Any]
    ) -> None:
        delta = payload.get("delta")
        if not isinstance(delta, dict):
            return
        delta_type = str(delta.get("type") or "")
        if delta_type == "text_delta":
            state._text_buf += str(delta.get("text") or "")
        elif delta_type == "input_json_delta":
            state._partial_json += str(delta.get("partial_json") or "")
        elif delta_type == "thinking_delta":
            state._thinking_buf += str(delta.get("thinking") or "")
        elif delta_type == "signature_delta":
            signature = delta.get("signature")
            state._thinking_signature = (
                str(signature) if isinstance(signature, str) else None
            )

    @staticmethod
    def _on_content_block_stop(state: _AnthropicState) -> None:
        block = AnthropicReducer._finalize_block(state)
        if block is not None:
            state.content.append(block)
        state._block_type = None
        state._text_buf = ""
        state._partial_json = ""
        state._thinking_buf = ""
        state._thinking_signature = None
        state._tool_id = None
        state._tool_name = None
        state._mcp_server_name = None
        state._mcp_result_tool_use_id = None
        state._mcp_result_is_error = False
        state._mcp_result_content = None
        state._redacted_data = None

    @staticmethod
    def _finalize_block(state: _AnthropicState) -> dict[str, Any] | None:
        if state._block_type == "text":
            return {"type": "text", "text": state._text_buf}
        if state._block_type in {"tool_use", "mcp_tool_use"}:
            assembled_input: dict[str, Any]
            partial = state._partial_json.strip()
            if not partial:
                assembled_input = {}
            else:
                try:
                    loaded = json.loads(partial)
                except json.JSONDecodeError:
                    assembled_input = {}
                else:
                    assembled_input = loaded if isinstance(loaded, dict) else {}
            block_type = state._block_type or "tool_use"
            block: dict[str, Any] = {
                "type": block_type,
                "id": state._tool_id,
                "name": state._tool_name,
                "input": assembled_input,
            }
            if block_type == "mcp_tool_use" and state._mcp_server_name:
                block["server_name"] = state._mcp_server_name
            return block
        if state._block_type == "mcp_tool_result":
            if state._mcp_result_content is not None:
                result_content: Any = state._mcp_result_content
            else:
                result_content = state._text_buf
            return {
                "type": "mcp_tool_result",
                "tool_use_id": state._mcp_result_tool_use_id,
                "is_error": state._mcp_result_is_error,
                "content": result_content,
            }
        if state._block_type == "thinking":
            return {
                "type": "thinking",
                "thinking": state._thinking_buf,
                "signature": state._thinking_signature,
            }
        if state._block_type == "redacted_thinking":
            return {"type": "redacted_thinking", "data": state._redacted_data or ""}
        return None

    @staticmethod
    def _on_message_delta(state: _AnthropicState, payload: dict[str, Any]) -> None:
        delta = payload.get("delta")
        if isinstance(delta, dict):
            stop_reason = delta.get("stop_reason")
            state.stop_reason = str(stop_reason) if stop_reason is not None else None
            if "stop_details" in delta:
                state.stop_details = delta.get("stop_details")
            container = delta.get("container")
            if isinstance(container, dict):
                merged = dict(state.container or {})
                merged.update(container)
                state.container = merged
        usage = payload.get("usage")
        if not isinstance(usage, dict):
            return
        if "output_tokens" in usage:
            state.usage["output_tokens"] = int(usage.get("output_tokens") or 0)
        if "thinking_tokens" in usage:
            state.usage["thinking_tokens"] = int(usage.get("thinking_tokens") or 0)
        AnthropicReducer._overwrite_usage_fields(state, usage)
