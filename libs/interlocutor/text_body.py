"""Resolve interlocutor steer/spawn text and large-body pointer delivery."""

from __future__ import annotations

import hashlib
from typing import Any

STEER_INLINE_MAX_BYTES = 4096


def _startup_packet_refusal(verdict: dict[str, Any]) -> dict[str, Any]:
    base = str(verdict.get("reason") or "startup packet validation failed")
    return {
        "ok": False,
        "code": str(verdict.get("code") or "startup_packet_invalid"),
        "reason": (
            f"{base}; for non-startup steer/spawn text pass packet_kind=none "
            "(interlocutor op=spawn or spawn_counting_grok_agent)"
        ),
    }


def _read_share_uri(uri: str) -> str:
    from implement_admission.scheme_resolve import resolve_fs_ingress

    ingress = resolve_fs_ingress(uri.strip())
    path = ingress.resolved
    if path is None:
        raise FileNotFoundError(uri)
    if not path.is_file():
        raise FileNotFoundError(uri)
    return path.read_text(encoding="utf-8")


def pointer_body_for_large_text(*, source_uri: str, body_bytes: int) -> str:
    """Short steer body that points at a durable URI instead of inlining bytes."""
    uri = (source_uri or "").strip() or "inline"
    return (
        f"Full commission text ({body_bytes} bytes) is at {uri}. "
        "Read that URI with fs or cortex read before acting."
    )


def read_interlocutor_uri(uri: str) -> str:
    """Read a share URI body (spawn validation reads full commission before pointer paste)."""
    return _read_share_uri(uri).strip()


def resolve_spawn_commission_text(
    *,
    text: str | None,
    text_uri: str | None,
    packet_kind: str | None,
) -> dict[str, Any]:
    """Validate startup packets before spawn; then resolve steer/spawn delivery body."""
    from cursor_bridge.grok_boot_packet import (
        is_commission_pointer_text,
        validate_startup_packet,
    )

    inline = (text or "").strip()
    uri = (text_uri or "").strip()
    if uri and inline:
        return {
            "ok": False,
            "code": "text_uri_conflict",
            "reason": "pass either text or text_uri, not both",
        }

    pk = (packet_kind or "").strip().lower() or None
    if pk is None:
        if uri or inline:
            pk = "startup"
        else:
            pk = None
    if pk is not None and pk not in {"startup", "none"}:
        return {
            "ok": False,
            "code": "packet_kind_invalid",
            "reason": f"packet_kind must be startup or none (got {packet_kind!r})",
        }

    if pk == "none" or pk is None:
        return resolve_interlocutor_text(text=text, text_uri=text_uri)

    if uri:
        try:
            full_body = read_interlocutor_uri(uri)
        except (OSError, ValueError, FileNotFoundError) as exc:
            return {
                "ok": False,
                "code": "text_uri_unreadable",
                "reason": type(exc).__name__,
                "text_uri": uri,
            }
        verdict = validate_startup_packet(full_body)
        if verdict.get("ok") is not True:
            return _startup_packet_refusal(verdict)
        digest = hashlib.sha256(full_body.encode("utf-8")).hexdigest()
        nbytes = len(full_body.encode("utf-8"))
        if nbytes > STEER_INLINE_MAX_BYTES:
            return {
                "ok": True,
                "body": pointer_body_for_large_text(source_uri=uri, body_bytes=nbytes),
                "full_body": full_body,
                "large_delivered_via_pointer": True,
                "text_uri": uri,
                "source_bytes": nbytes,
                "validated_full_body_sha256": digest,
            }
        return {
            "ok": True,
            "body": full_body,
            "text_uri": uri,
            "validated_full_body_sha256": digest,
            "full_body": full_body,
        }

    if is_commission_pointer_text(inline):
        return {
            "ok": False,
            "code": "commission_use_text_uri",
            "reason": (
                "pass the full startup packet via interlocutor spawn text_uri "
                "(or grok_counting_spawn text_uri); pointer-only text is not a packet"
            ),
        }
    verdict = validate_startup_packet(inline)
    if verdict.get("ok") is not True:
        return _startup_packet_refusal(verdict)
    nbytes = len(inline.encode("utf-8"))
    if nbytes > STEER_INLINE_MAX_BYTES:
        return {
            "ok": False,
            "code": "text_too_large",
            "reason": (
                f"validated startup packet is {nbytes} bytes; pass "
                f"interlocutor spawn text_uri for bodies over "
                f"{STEER_INLINE_MAX_BYTES} bytes"
            ),
            "bytes": nbytes,
        }
    return resolve_interlocutor_text(text=text, text_uri=None)


def resolve_interlocutor_text(
    *,
    text: str | None,
    text_uri: str | None,
) -> dict[str, Any]:
    """Merge inline ``text`` and ``text_uri`` into a steer/spawn body."""
    inline = (text or "").strip()
    uri = (text_uri or "").strip()
    if uri and inline:
        return {
            "ok": False,
            "code": "text_uri_conflict",
            "reason": "pass either text or text_uri, not both",
        }
    if not uri and not inline:
        return {"ok": False, "code": "text_required", "reason": "text or text_uri required"}
    if uri:
        try:
            body = _read_share_uri(uri).strip()
        except (OSError, ValueError, FileNotFoundError) as exc:
            return {
                "ok": False,
                "code": "text_uri_unreadable",
                "reason": type(exc).__name__,
                "text_uri": uri,
            }
        source = uri
    else:
        body = inline
        source = "inline"
    nbytes = len(body.encode("utf-8"))
    if nbytes > STEER_INLINE_MAX_BYTES:
        if source == "inline":
            return {
                "ok": False,
                "code": "text_too_large",
                "reason": (
                    f"inline text is {nbytes} bytes; use text_uri for bodies "
                    f"over {STEER_INLINE_MAX_BYTES} bytes"
                ),
                "bytes": nbytes,
            }
        pointer = pointer_body_for_large_text(source_uri=uri, body_bytes=nbytes)
        return {
            "ok": True,
            "body": pointer,
            "full_body": body,
            "large_delivered_via_pointer": True,
            "text_uri": uri,
            "source_bytes": nbytes,
        }
    return {"ok": True, "body": body, "text_uri": uri or None}


__all__ = [
    "STEER_INLINE_MAX_BYTES",
    "pointer_body_for_large_text",
    "read_interlocutor_uri",
    "resolve_interlocutor_text",
    "resolve_spawn_commission_text",
]
