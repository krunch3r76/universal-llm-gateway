"""MRTR confirm path for agent_bus triage (blueprint E-1 pilot)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from typing import Any

import mcp_types
from fastmcp.server.context import Context

from .._agent_bus_author import resolve_dispatch_from_agent
from .elicitation import _request_declares_form_elicitation
from .lifecycle import _triage_dispatch, _triage_impl

logger = logging.getLogger(__name__)

TRIAGE_CONFIRM_INPUT_KEY = "confirm"


def triage_arguments_digest(
    *,
    from_agent: str,
    older_than: str,
    status: str | None,
    action: str,
) -> str:
    """Digest of material triage filter args (MCP-layer bind; not candidate-set)."""
    material = {
        "action": action,
        "from_agent": from_agent,
        "older_than": older_than,
        "status": status,
    }
    blob = json.dumps(material, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()


def _preview_message(preview: dict[str, Any]) -> str:
    total = int(preview.get("total_candidates") or 0)
    capped = bool(preview.get("capped"))
    suffix = " (preview capped at 50 threads)" if capped else ""
    return (
        f"Confirm agent-bus triage: {total} matching thread(s){suffix}. "
        "Approve only if you intend to apply this bulk action."
    )


def _encode_request_state(*, confirm_token: str, arguments_digest: str) -> str:
    return json.dumps(
        {"confirm_token": confirm_token, "arguments_digest": arguments_digest},
        separators=(",", ":"),
    )


def _decode_request_state(request_state: str | None) -> dict[str, str] | None:
    if not request_state:
        return None
    try:
        parsed = json.loads(request_state)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    token = parsed.get("confirm_token")
    digest = parsed.get("arguments_digest")
    if (
        not isinstance(token, str)
        or not token
        or not isinstance(digest, str)
        or not digest
    ):
        return None
    return {"confirm_token": token, "arguments_digest": digest}


def _approval_state_mismatch() -> dict[str, Any]:
    return {
        "error": (
            "triage: requestState does not match this call's triage parameters; "
            "run dry_run again for a fresh confirmation"
        ),
        "reason": "approval_state_mismatch",
        "code": "approval_state_mismatch",
    }


def _verify_arguments_digest(
    state: dict[str, str],
    *,
    from_agent: str,
    older_than: str,
    status: str | None,
    action: str,
) -> dict[str, Any] | None:
    expected = triage_arguments_digest(
        from_agent=from_agent,
        older_than=older_than,
        status=status,
        action=action,
    )
    if state["arguments_digest"] != expected:
        return _approval_state_mismatch()
    return None


def _input_required_for_preview(
    preview: dict[str, Any],
    *,
    from_agent: str,
    older_than: str,
    status: str | None,
    action: str,
) -> mcp_types.InputRequiredResult:
    confirm_token = str(preview["confirm_token"])
    digest = triage_arguments_digest(
        from_agent=from_agent,
        older_than=older_than,
        status=status,
        action=action,
    )
    schema = mcp_types.ElicitRequestedSchema(
        type="object",
        properties={
            "confirm": {
                "type": "boolean",
                "title": "Confirm triage",
                "description": "Set true to execute this bulk triage action.",
            }
        },
        required=["confirm"],
    )
    form = mcp_types.ElicitRequestFormParams(
        message=_preview_message(preview),
        mode="form",
        requested_schema=schema,
    )
    elicit = mcp_types.ElicitRequest(
        method="elicitation/create",
        params=form,
    )
    return mcp_types.InputRequiredResult(
        result_type="input_required",
        input_requests={TRIAGE_CONFIRM_INPUT_KEY: elicit},
        request_state=_encode_request_state(
            confirm_token=confirm_token,
            arguments_digest=digest,
        ),
    )


def _negative_mrtr_result(action: str) -> dict[str, Any]:
    return {
        "status": action,
        "message": (
            "Triage was not applied. Do not re-ask for confirmation in this turn."
        ),
    }


def _parse_elicit_response(raw: Any) -> mcp_types.ElicitResult | None:
    if isinstance(raw, mcp_types.ElicitResult):
        return raw
    if isinstance(raw, dict):
        try:
            return mcp_types.ElicitResult.model_validate(raw)
        except Exception:
            return None
    return None


def _triage_mrtr_retry(
    *,
    from_agent: str,
    older_than: str,
    status: str | None,
    action: str,
    dry_run: bool,
    confirm_token: str | None,
    input_responses: mcp_types.InputResponses | None,
    request_state: str | None,
) -> dict[str, Any] | mcp_types.InputRequiredResult:
    _ = dry_run, confirm_token
    state = _decode_request_state(request_state)
    if state is None:
        return {
            "error": "triage: approval reference is invalid",
            "reason": "approval_invalid",
            "code": "approval_invalid",
        }

    mismatch = _verify_arguments_digest(
        state,
        from_agent=from_agent,
        older_than=older_than,
        status=status,
        action=action,
    )
    if mismatch is not None:
        return mismatch

    response = None
    if input_responses:
        response = _parse_elicit_response(input_responses.get(TRIAGE_CONFIRM_INPUT_KEY))

    if response is None:
        return {
            "error": "triage: missing elicitation response for confirm",
            "reason": "approval_invalid",
            "code": "approval_invalid",
        }

    if response.action == "cancel":
        return _negative_mrtr_result("cancelled")
    if response.action == "decline":
        return _negative_mrtr_result("declined")

    if response.action != "accept":
        return {
            "error": f"triage: unexpected elicitation action {response.action!r}",
            "reason": "approval_invalid",
            "code": "approval_invalid",
        }

    content = response.content or {}
    if content.get("confirm") is not True:
        return _negative_mrtr_result("declined")

    token = state["confirm_token"]
    return _triage_impl(
        from_agent=from_agent,
        older_than=older_than,
        status=status,
        action=action,
        dry_run=False,
        confirm_token=token,
    )


def _triage_mrtr_initial_execute(
    *,
    from_agent: str,
    older_than: str,
    status: str | None,
    action: str,
) -> dict[str, Any] | mcp_types.InputRequiredResult:
    preview = _triage_impl(
        from_agent=from_agent,
        older_than=older_than,
        status=status,
        action=action,
        dry_run=True,
        confirm_token=None,
    )
    if not isinstance(preview, dict) or preview.get("error"):
        return preview
    if "confirm_token" not in preview:
        return preview
    return _input_required_for_preview(
        preview,
        from_agent=from_agent,
        older_than=older_than,
        status=status,
        action=action,
    )


def _resolve_triage_kwargs(
    kwargs: dict[str, Any],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Validate triage dispatch args; return (resolved, error)."""
    from_agent, author_err = resolve_dispatch_from_agent(
        str(kwargs.get("from_agent", ""))
    )
    if author_err is not None:
        return None, author_err
    older_than = str(kwargs.get("older_than", ""))
    if not older_than:
        return None, {
            "error": "triage requires: older_than (str, e.g. '7d' or ISO8601)"
        }
    action = str(kwargs.get("action", "mark_read"))
    if action not in ("mark_read", "close"):
        return None, {
            "error": "triage: action must be mark_read or close",
            "reason": "invalid_triage_action",
        }
    status = kwargs.get("status")
    if status is not None and not isinstance(status, str):
        status = str(status)
    resolved = {
        "from_agent": from_agent,
        "older_than": older_than,
        "status": status,
        "action": action,
        "dry_run": bool(kwargs.get("dry_run", True)),
        "confirm_token": kwargs.get("confirm_token"),
    }
    if resolved["confirm_token"] is not None and not isinstance(
        resolved["confirm_token"], str
    ):
        resolved["confirm_token"] = str(resolved["confirm_token"])
    return resolved, None


async def triage_dispatch_async(ctx: Context, **kwargs: Any) -> Any:
    """Triage dispatcher with optional MRTR confirm when the client declares form elicitation."""
    resolved, err = _resolve_triage_kwargs(kwargs)
    if err is not None:
        return err
    assert resolved is not None

    use_mrtr = _request_declares_form_elicitation(ctx)
    input_responses = ctx.input_responses
    request_state = ctx.request_state
    if use_mrtr and (
        input_responses is not None or (request_state and str(request_state).strip())
    ):
        return await asyncio.to_thread(
            _triage_mrtr_retry,
            input_responses=input_responses,
            request_state=request_state,
            **resolved,
        )

    if use_mrtr and not resolved["dry_run"] and not resolved["confirm_token"]:
        return await asyncio.to_thread(
            _triage_mrtr_initial_execute,
            from_agent=resolved["from_agent"],
            older_than=resolved["older_than"],
            status=resolved["status"],
            action=resolved["action"],
        )

    return await asyncio.to_thread(_triage_dispatch, **kwargs)
