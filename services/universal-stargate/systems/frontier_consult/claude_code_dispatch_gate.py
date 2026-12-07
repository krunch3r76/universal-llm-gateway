"""Refuse claude.ai/code dispatch when route policy prohibits it."""

from __future__ import annotations

from typing import Any

from implement_admission import claude_code_dispatch as ccd_policy
from implement_admission.claude_code_dispatch import (
    claude_code_dispatch_ruling_uri,
    claude_code_dispatch_toggle_key,
    is_claude_code_surface,
)
from universal_protocol.errors import ProtocolError

from .admission import FrontierEndpointError
from .cursor_sdk_generate_signals import publish_frontier_event
from .events import DispatchClaudecodeRefused

__all__ = [
    "reject_claude_code_dispatch_if_prohibited",
    "resolve_claude_surface_for_dispatch",
]


def _protocol_envelope(*, toggle_value: str) -> dict[str, Any]:
    key = claude_code_dispatch_toggle_key()
    ruling = claude_code_dispatch_ruling_uri()
    message = (
        f"claude-code dispatch is prohibited "
        f"(config {key}={toggle_value}; ruling {ruling})"
    )
    return ProtocolError(
        code="CLAUDE_CODE_DISPATCH_PROHIBITED",
        message=message,
        source="stargate",
        retryable=False,
        data={
            "toggle": key,
            "toggle_value": toggle_value,
            "ruling_uri": ruling,
        },
    ).to_dict()


def _normalize_requested(claude_surface: str | None) -> str | None:
    if not isinstance(claude_surface, str):
        return None
    stripped = claude_surface.strip().lower()
    return stripped if stripped in {"cowork", "code"} else stripped or None


def reject_claude_code_dispatch_if_prohibited(
    *,
    request_id: str,
    claude_surface: str | None,
    model: str | None,
    entry: str = "team_dispatch_cdp_generate",
) -> None:
    """Raise 422 when ``claude_surface=code`` and policy mode is ``prohibit``."""
    if not is_claude_code_surface(claude_surface):
        return
    if not ccd_policy.claude_code_dispatch_prohibited():
        return
    toggle_value = ccd_policy.load_claude_code_dispatch_mode()
    publish_frontier_event(
        DispatchClaudecodeRefused(
            request_id=request_id,
            claude_surface="code",
            model=model,
            entry=entry,
            code="CLAUDE_CODE_DISPATCH_PROHIBITED",
        )
    )
    envelope = _protocol_envelope(toggle_value=toggle_value)
    raise FrontierEndpointError(
        request_id=request_id,
        field="claude_surface",
        reason=str(envelope["message"]),
        status_code=422,
        code="CLAUDE_CODE_DISPATCH_PROHIBITED",
        details=envelope,
    )


def resolve_claude_surface_for_dispatch(
    *,
    request_id: str,
    claude_surface: str | None,
    model: str | None,
    entry: str = "team_dispatch_cdp_generate",
) -> tuple[str | None, dict[str, Any]]:
    """Apply prohibit gate, then return effective surface and admit report fields."""
    reject_claude_code_dispatch_if_prohibited(
        request_id=request_id,
        claude_surface=claude_surface,
        model=model,
        entry=entry,
    )
    requested = _normalize_requested(claude_surface)
    if is_claude_code_surface(requested):
        mode = ccd_policy.load_claude_code_dispatch_mode()
        effective_raw = ccd_policy.effective_claude_surface(claude_surface, mode=mode)
    else:
        mode = None
        effective_raw = requested
    effective_report = effective_raw if effective_raw is not None else "cowork"

    report: dict[str, Any] = {
        "claude_surface_requested": requested,
        "claude_surface_effective": effective_report,
    }
    if mode == "chat" and is_claude_code_surface(requested):
        report["claude_surface_redirect"] = {
            "toggle": claude_code_dispatch_toggle_key(),
            "toggle_value": mode,
        }
        from universal_logging import get_logger

        get_logger(__name__).info(
            "claude_surface redirect to chat: request_id=%s "
            "requested=%s effective=%s mode=%s",
            request_id,
            requested,
            effective_report,
            mode,
        )

    return effective_raw, report
