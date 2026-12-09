"""Shared claim-address shape text for team_dispatch Field descriptions and 422 messages."""

from __future__ import annotations

_ADDRESS_EXAMPLE_GROK_BOT = (
    '{"kind":"grok_bot","agent_id":"<uuid>","display":"8"}'
)

# Served on team_dispatch op=claim (MCP Field) and ADDRESS_UNREACHABLE_SHAPE refusals.
ADDRESS_SHAPE_SUMMARY = (
    'Accepted claim address: kind "cursor_sdk" with dispatch_id '
    "(optional worker_thread, worktree); kind "
    '"cursor_ide" with gui_host (optional tab, agent_id); kind "cdp" with '
    "thread_id (optional chat_url, registration_id); kind "
    '"api_role" with thread_id; kind "grok_bot" with agent_id '
    "(optional app, display, tab_url, hidden); or cdp_url with target_id; "
    f"or tab_url alone. Example: {_ADDRESS_EXAMPLE_GROK_BOT}"
)

CLAIM_ADDRESS_FIELD_DESCRIPTION = (
    f"{ADDRESS_SHAPE_SUMMARY} Invalid → 422 ADDRESS_UNREACHABLE_SHAPE."
)