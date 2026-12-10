"""Overflow tool — assemble and validate Grok Bot startup packets (N5)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from cursor_bridge.grok_boot_packet import (
    PacketError,
    assemble_startup_packet,
    validate_startup_packet,
)
from interlocutor.text_body import read_interlocutor_uri

if TYPE_CHECKING:
    from fastmcp import FastMCP


def _handle_assemble(arguments: dict[str, Any]) -> dict[str, Any]:
    template_text = str(arguments.get("template_text") or "").strip()
    if not template_text:
        return {
            "ok": False,
            "code": "missing_template_text",
            "reason": "template_text is required",
        }
    if "first_seat" not in arguments:
        return {
            "ok": False,
            "code": "startup_packet_invalid",
            "reason": "first_seat (bool) is required",
        }
    first_seat = bool(arguments["first_seat"])
    work_fields = arguments.get("work_fields")
    if not isinstance(work_fields, dict):
        return {
            "ok": False,
            "code": "missing_work_fields",
            "reason": "work_fields object required (work_key, ask, acceptance)",
        }
    try:
        body = assemble_startup_packet(
            template_text=template_text,
            first_seat=first_seat,
            readiness_receipt_uri=arguments.get("readiness_receipt_uri"),
            readiness_receipt_sha=arguments.get("readiness_receipt_sha"),
            work_fields=work_fields,
        )
    except PacketError as exc:
        return {"ok": False, "code": exc.code, "reason": exc.reason}
    verdict = validate_startup_packet(body)
    if verdict.get("ok") is not True:
        return {
            "ok": False,
            "code": "assemble_validate_mismatch",
            "reason": str(verdict.get("reason") or "assembled body failed validate"),
            "validate_code": verdict.get("code"),
        }
    return {"ok": True, "body": body}


def _handle_validate(arguments: dict[str, Any]) -> dict[str, Any]:
    body = arguments.get("body")
    text_uri = str(arguments.get("text_uri") or "").strip()
    if body and text_uri:
        return {
            "ok": False,
            "code": "text_uri_conflict",
            "reason": "pass body or text_uri, not both",
        }
    if text_uri:
        try:
            body = read_interlocutor_uri(text_uri)
        except (OSError, ValueError, FileNotFoundError) as exc:
            return {
                "ok": False,
                "code": "text_uri_unreadable",
                "reason": type(exc).__name__,
            }
    if not isinstance(body, str) or not body.strip():
        return {
            "ok": False,
            "code": "startup_packet_invalid",
            "reason": "body or text_uri required",
        }
    return validate_startup_packet(body)


def grok_boot_packet_dispatch(
    op: Literal["assemble", "validate"],
    arguments: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Shared entry for overflow assemble|validate."""
    args = dict(arguments or {})
    if op == "assemble":
        return _handle_assemble(args)
    if op == "validate":
        return _handle_validate(args)
    return {"ok": False, "code": "startup_packet_invalid", "reason": f"unknown op {op!r}"}


def register_grok_boot_packet_tool(mcp: FastMCP) -> None:
    """Register grok_boot_packet on the MCP instance (Code overflow catalog)."""

    @mcp.tool(title="Grok Boot Packet")
    def grok_boot_packet(
        op: Literal["assemble", "validate"],
        template_text: str | None = None,
        first_seat: bool | None = None,
        readiness_receipt_uri: str | None = None,
        readiness_receipt_sha: str | None = None,
        work_fields: dict[str, Any] | None = None,
        body: str | None = None,
        text_uri: str | None = None,
    ) -> dict[str, Any]:
        """Assemble or validate a Grok Bot startup packet (caller-supplied template text)."""
        arguments: dict[str, Any] = {}
        if template_text is not None:
            arguments["template_text"] = template_text
        if first_seat is not None:
            arguments["first_seat"] = first_seat
        if readiness_receipt_uri is not None:
            arguments["readiness_receipt_uri"] = readiness_receipt_uri
        if readiness_receipt_sha is not None:
            arguments["readiness_receipt_sha"] = readiness_receipt_sha
        if work_fields is not None:
            arguments["work_fields"] = work_fields
        if body is not None:
            arguments["body"] = body
        if text_uri is not None:
            arguments["text_uri"] = text_uri
        return grok_boot_packet_dispatch(op, arguments)
