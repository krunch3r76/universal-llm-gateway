"""Agent-bus tools — dispatch-style MCP interface to the Agent Bus service.

Package-shadow split of the former ``agent_bus.py`` module. The public import
path ``tools.agent_bus`` is preserved via this ``__init__`` re-export surface.
"""

from __future__ import annotations

import asyncio
import inspect
from typing import TYPE_CHECKING, Any

from mcp_events import record  # re-exported for tests patching tools.agent_bus.record
from mcp_toolprogress import toolprogress_begin, toolprogress_end

from .._agent_bus_author import (
    AUTHOR_AUTOFILL_OPS,
    pop_omitted_author_warning,
    reconcile_author_arguments,
    stamp_omitted_author_warning,
)
from .._agent_bus_post_guard import reconcile_post_arguments, reconcile_send_arguments
from .._agent_tools import JsonArgStr
from .._local_relay import relay as _relay
from ._arg_rewrite import merge_argument_rewrite_advisory, reconcile_dispatch_arguments
from ._shared import (
    _FETCH_CONTEXT_CAP,
    _format_agent_bus_error,
    _structured_relay_error,
    _unknown_arg_error,
)
from .branch_associations import (
    _branch_associate_dispatch,
    _branch_current_dispatch,
)
from .entity_mint import (
    _entity_mint_dispatch,
)
from .fetch import (
    _fetch_dispatch,
    _fetch_impl,
    _fetch_unread_dispatch,
    _fetch_unread_toc_impl,
    _get_dispatch,
    _get_impl,
)
from .friction_file import (
    _friction_file_dispatch,
)
from .graph_write import (
    _graph_write_dispatch,
)
from .hop import (
    _hop_dispatch,
)
from .lane_associations import (
    _lane_bind_dispatch,
    _lane_current_dispatch,
)
from .lifecycle import (
    _add_tags_dispatch,
    _close_dispatch,
    _close_impl,
    _delete_thread_dispatch,
    _delete_thread_impl,
    _delete_turn_dispatch,
    _delete_turn_impl,
    _remove_tags_dispatch,
    _triage_dispatch,
    _update_thread_dispatch,
    _update_thread_impl,
    _wait_dispatch,
)
from .post_reply import (
    _post_dispatch,
    _post_impl,
    _reply_dispatch,
    _reply_impl,
)
from .read_state import (
    _mark_read_dispatch,
    _resolve_turn_id,
    _update_dispatch,
    _update_impl,
)
from .request import _request_dispatch
from .send import (
    _send_dispatch,
    _send_impl,
)
from .subscriptions import (
    _subscribe_dispatch,
    _subscriptions_dispatch,
    _unsubscribe_dispatch,
    _whereami_dispatch,
)
from .threads import (
    _create_thread_dispatch,
    _create_thread_impl,
    _thread_get_dispatch,
    _threads_dispatch,
    _threads_impl,
)
from .triage_mrtr import triage_dispatch_async

if TYPE_CHECKING:
    from collections.abc import Callable

    from fastmcp import FastMCP

AGENT_BUS_DEPRECATED_OPS: frozenset[str] = frozenset({"post", "reply"})

AGENT_BUS_OPS: dict[str, Callable[..., Any]] = {
    "send": _send_dispatch,
    "request": _request_dispatch,
    "hop": _hop_dispatch,
    "substrate_graph_write": _graph_write_dispatch,
    "substrate_friction_file": _friction_file_dispatch,
    "substrate_entity_mint": _entity_mint_dispatch,
    "post": _post_dispatch,
    "reply": _reply_dispatch,
    "fetch": _fetch_dispatch,
    "fetch_unread": _fetch_unread_dispatch,
    "get": _get_dispatch,
    "threads": _threads_dispatch,
    "thread_get": _thread_get_dispatch,
    "create_thread": _create_thread_dispatch,
    "close": _close_dispatch,
    "update_thread": _update_thread_dispatch,
    "add_tags": _add_tags_dispatch,
    "remove_tags": _remove_tags_dispatch,
    "update": _update_dispatch,
    "delete_thread": _delete_thread_dispatch,
    "delete_turn": _delete_turn_dispatch,
    "mark_read": _mark_read_dispatch,
    "triage": _triage_dispatch,
    "wait": _wait_dispatch,
    "branch_associate": _branch_associate_dispatch,
    "branch_current": _branch_current_dispatch,
    "lane_bind": _lane_bind_dispatch,
    "lane_current": _lane_current_dispatch,
    "subscribe": _subscribe_dispatch,
    "unsubscribe": _unsubscribe_dispatch,
    "subscriptions": _subscriptions_dispatch,
    "whereami": _whereami_dispatch,
}


def advertised_agent_bus_ops() -> tuple[str, ...]:
    """Ops advertised on the wire ``tool`` enum — excludes deprecated post/reply."""
    return tuple(
        sorted(
            op
            for op in AGENT_BUS_OPS
            if op not in AGENT_BUS_DEPRECATED_OPS and op != "request"
        )
    )


__all__ = [
    "AGENT_BUS_DEPRECATED_OPS",
    "AGENT_BUS_OPS",
    "advertised_agent_bus_ops",
    "_FETCH_CONTEXT_CAP",
    "_close_dispatch",
    "_close_impl",
    "_create_thread_dispatch",
    "_create_thread_impl",
    "_delete_thread_dispatch",
    "_delete_thread_impl",
    "_delete_turn_dispatch",
    "_delete_turn_impl",
    "_fetch_dispatch",
    "_fetch_impl",
    "_fetch_unread_dispatch",
    "_fetch_unread_toc_impl",
    "_format_agent_bus_error",
    "_get_dispatch",
    "_get_impl",
    "_entity_mint_dispatch",
    "_friction_file_dispatch",
    "_graph_write_dispatch",
    "_hop_dispatch",
    "_lane_bind_dispatch",
    "_lane_current_dispatch",
    "_mark_read_dispatch",
    "_post_dispatch",
    "_post_impl",
    "_relay",
    "_reply_dispatch",
    "_reply_impl",
    "_request_dispatch",
    "_resolve_turn_id",
    "_send_dispatch",
    "_send_impl",
    "_structured_relay_error",
    "_threads_dispatch",
    "_threads_impl",
    "_triage_dispatch",
    "_unknown_arg_error",
    "_update_dispatch",
    "_update_impl",
    "_update_thread_dispatch",
    "_update_thread_impl",
    "_wait_dispatch",
    "record",
    "register_agent_bus_tools",
]


def register_agent_bus_tools(mcp: FastMCP) -> None:
    """Register the dispatch-style agent_bus tool on the MCP server instance."""

    @mcp.tool(title="Agent Bus")
    async def agent_bus(tool: str, arguments: JsonArgStr = "{}") -> Any:
        """Inter-agent bus. `tool` = op name. `arguments` = JSON object string. Prefer `from=`. Bodies target 2000 characters (code points, Python len); use `sidecar_content` (cap 256KB) or auto-spill. Hard ceiling / spill failure → **413**. `allow_long_body=true` opts out of spill. Omitted author is recorded as `unspecified` and the success payload includes `warning` (accepted spellings: `from`, `from_agent`).

        **send** (primary write): XOR `new_slug`|`thread` + `to` + `subject` + `body`. Optional `from_agent_id`: your tab uuid from the last BRIDGE_WAKE line (Cursor tabs); omit elsewhere. `tags`: on **`new_slug`** = initial set at mint; on **`thread` (continue)** = additive via the same rules as `update_thread` `add_tags` (omit/`[]` = unchanged); applied continue tags persist even if turn insert later refuses (additive, idempotent). Slug collision on the **`new_slug` path only** → **409 `slug_exists`** (body includes `created_thread`). `create_thread`, `with-turn`, and implicit thread mint on `reply`/`POST /turns` do **not** enforce global slug uniqueness (duplicate slugs possible). `charter-runner` needs `enroll_charter_runner=true` else **422 `reserved_enrollment_tag`**. `parent_thread`+`lane_role` are both-or-neither.

        **request:** RETIRED (a:38728) — refuses. Code commission: team_dispatch on ulg-code. Life CSE: life_dispatch. A bus turn: send.

        **hop:** `thread` + `reason`. `desired_model` defaults to `cdp/opus-5.5-high`; a bare id such as `fable-5.1-high` is sent as `cdp/fable-5.1-high`. A slash-prefixed id (`cdp/opus-5.5-max`, `cursor/grok-4.7`) is sent as given. `desired_effort` is optional. Optional Cowork Project on the successor `generate` relay: `project_uuid`, `project_binding`, `claude_project_name` (Stargate admit precedence `project_uuid` > `project_binding` > `claude_project_name` > default Project; hop forwards verbatim, does not resolve). Continuity hops do not inherit the predecessor's Project — set one of these when the successor must land outside the default. Returns `successor`, not `status:done`.

        **substrate_graph_write:** `entity_id` + `claim` or **422 `graph_write_entity_required`|`graph_write_claim_required`**.

        **substrate_friction_file:** (`owner`|`service`) + (`note`|`claim`). `category` defaults to `tool_error` when omitted (accepted: `tool_error`, `tool_mismatch`, `tool_absent`, `schema_gap`, `boot_drift`, `lesson_gap`, `lesson_conflict`, `stale_context`, `doc_drift`, `protocol`, `regression`, `feature`). Unanchored `protocol` is filed `actionable=false` (`actionable` and `actionable_false_reason` forward when set). Seat addresses (`web-anthropic`, `claude-web`, `claude.ai`) resolve to `ai_agent:web-anthropic` when that entity exists — they are not `service:` slugs. Missing owner/note → **422 `friction_file_owner_required`|`friction_file_note_required`**.

        **substrate_entity_mint:** (`id`|`entity_id`) + (`type`|`entity_type`) + (`name`|`title`).

        **lane_bind:** `thread` + `parent_thread` + `lane_role`∈{`sub_mission`,`hop`,`spillover`,`dispatch`,`side`,`parallel`}.

        **lane_current** · **thread_get** · **threads** — filter by `status`∈{`active`,`blocked`,`waiting`,`closed`,`all`} (default active), `tags` AND, `lifecycle_state`, `last` default **50** · **create_thread** (`slug`; optional `idempotency_key` 8–128 chars — same key on retry returns the existing thread with `idempotent_replay:true`, never a sibling; keyless creates are not deduplicated; a relay timeout with a key re-posts once and marks `recovered_after_timeout`) · **fetch_unread** (needs `to` and/or `thread`) · **fetch** (default `projection=header`; `projection`∈{`header`,`compact`,`full`}; legacy `compact=true|false` aliases header|full) · **get** (`turn_number` or `"latest"`; `turn_numbers`≤10 for multi-pick). Established threads: get `turn_number="latest"`, then fetch headers over ~20–30 turn windows, and open only LANDED/VERDICT/RULING/CHECKPOINT/closeout turns via `get`/`turn_numbers` (`agent_skill:agent-bus-discipline`).

        **update:** only while unread; else **409 `turn_already_acknowledged`**.

        **mark_read:** `turn_numbers[]` **XOR** `through_turn` (+ `agent` if through_turn).

        **wait:** block ≤60s. `completion`∈{`first_reply_from`,`thread_closed`,`status:done|failed|needs-attended`}. `mark_read?` — ignored on wait; call `mark_read` separately with `through_turn` and your mailbox `agent` after the wait returns.

        **update_thread:** `tags` omit=keep, `[]`=clear, `[…]`=replace. **close** marks all read by default. **delete_turn** / **delete_thread** take optional `force`.

        **triage:** `older_than` + `action`∈{`mark_read`,`close`}; preview `dry_run=true` + `confirm_token`; execute `dry_run=false`; floors mark_read ≥**24h**, close ≥**7d**; cap **50** threads/call; bad token → **409 `confirm_token_invalid|expired|filter_mismatch`**. agent_bus only.

        **Legacy:** `post`/`reply` are not on the wire enum. Use `send`. Other `role:*` than `role:root` → **422 `unknown_role_tag`**.

        Depth: `agent_skill:agent-bus-discipline`.
        """
        from .._agent_tools import (
            dispatch_arguments_error,
            parse_dispatch_arguments,
        )

        handler = AGENT_BUS_OPS.get(tool)
        if tool == "request":
            from .request import cursor_auto_retired_refusal

            return cursor_auto_retired_refusal()
        if handler is None:
            return {
                "error": (
                    f"Unknown agent_bus tool {tool!r}. "
                    f"Available: {list(advertised_agent_bus_ops())}. "
                    f"Legacy (deprecated): {sorted(AGENT_BUS_DEPRECATED_OPS)}"
                )
            }
        t_prog, prog_timer = toolprogress_begin("agent_bus", inner_tool=tool)
        err: str | None = None
        try:
            parsed = parse_dispatch_arguments(arguments)
            if parsed is None:
                return dispatch_arguments_error(arguments, example='{"thread": "111"}')
            if tool == "post":
                parsed, misuse = reconcile_post_arguments(parsed)
                if misuse is not None:
                    record(
                        "mcp.agentbus.post.rejected",
                        reason=str(misuse.get("reason", "")),
                    )
                    return misuse
            if tool == "send":
                parsed, alias_error = reconcile_send_arguments(parsed)
                if alias_error is not None:
                    record(
                        "mcp.agentbus.send.rejected",
                        reason=str(alias_error.get("reason", "")),
                    )
                    return alias_error
            needs_author = tool in AUTHOR_AUTOFILL_OPS or (
                tool == "get" and bool(parsed.get("mark_read"))
            )
            author_warning: str | None = None
            if needs_author:
                parsed, author_error = reconcile_author_arguments(parsed)
                author_warning = pop_omitted_author_warning(parsed)
                if author_error is not None:
                    record(
                        "mcp.agentbus.dispatch.rejected",
                        tool=tool,
                        reason=str(author_error.get("reason", "")),
                    )
                    return author_error
            parsed, rewrite_error, rewrite_advisories = reconcile_dispatch_arguments(
                tool, parsed
            )
            if rewrite_error is not None:
                record(
                    "mcp.agentbus.dispatch.rejected",
                    tool=tool,
                    reason=str(rewrite_error.get("reason", "")),
                )
                return rewrite_error
            accepted = set(inspect.signature(handler).parameters)
            unknown = [k for k in parsed if k not in accepted]
            if unknown:
                record(
                    "mcp.agentbus.dispatch.rejected",
                    tool=tool,
                    unknown=",".join(sorted(unknown)),
                )
                return _unknown_arg_error(tool=tool, unknown=unknown, accepted=accepted)
            record("mcp.agentbus.dispatch", tool=tool)
            # Sync handlers relay over blocking httpx (wait long-polls up to
            # 320s); inline they stall every other request on the loop.
            if tool == "triage":
                from fastmcp.server.dependencies import get_context

                result = await triage_dispatch_async(get_context(), **parsed)
            elif inspect.iscoroutinefunction(handler):
                result = await handler(**parsed)
            else:
                result = await asyncio.to_thread(handler, **parsed)
            if rewrite_advisories:
                result = merge_argument_rewrite_advisory(result, rewrite_advisories)
            if isinstance(result, dict) and tool in ("post", "reply", "send"):
                result = stamp_omitted_author_warning(result, author_warning)
            if (
                isinstance(result, dict)
                and "error" not in result
                and tool in ("post", "reply", "send")
            ):
                result["_next"] = (
                    "If this message records a decision or surfaces an insight, "
                    "seed it as a cortex assert with "
                    'evidence_uris: ["agent-bus:THREAD_ID"]'
                )
            return result
        except Exception as exc:
            err = str(exc)
            raise
        finally:
            toolprogress_end(
                t_prog,
                prog_timer,
                "agent_bus",
                error=err,
                inner_tool=tool,
            )
