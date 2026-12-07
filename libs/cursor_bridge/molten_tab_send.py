"""Send one Molten tab turn with a catalog model id and report routed-model read-back.

Nothing may require or gate on ``observed.match`` (Kaywan, 2026-12-05). A confirmed
send (``delivery == sent_confirmed``) stays ok-true even when read-back or model
comparison fails.

Read-back reads the tab's ``latestRequestId`` before the turn, then calls
``confirm_routed_model``, which joins the post-turn request id to a daemon.log routing
row on ``generationUUID`` and ``conversationId``. A join miss reports ``unknown``.
Neither ``match`` nor ``mismatch`` is proof: either can be false, and the reported
``generation_id`` and ``routed_model`` can belong to another turn, or name a model
other than the one that served this turn, when (a) ``latestRequestId`` equals another
routing row's ``generationUUID`` for this conversation; (b) anything else on the
session (another send, or a still-running earlier turn) moves ``latestRequestId``
between the baseline read and confirm, so callers must hold the session idle and
serialized for the whole window; (c) the routing row's ``modelId`` records the
host's selection at dispatch rather than the model that served the turn; or (d) the
tab's ``latestRequestId`` lags a turn, so the pre-turn read predates the previous
turn's id and the post-turn read returns that previous turn's id. While the confirm
module's ``_PRODUCTION_SUFFIX_TABLE`` is empty, a requested id ending in one of its
``_DECORATION_TAIL_MARKERS`` that is not equal to the row's ``modelId`` reports
``unknown`` (``unconfirmed_unknown_decoration``), never ``mismatch``, whatever model
the row names; any other requested id is compared literally.

Opens no browser connection; callers inject ``evaluate_js``. Default catalog fetch
hits GIW; inject ``catalog=`` for offline tests.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Final

from cursor_bridge.molten_hop_model import (
    fetch_cursor_catalog,
    list_catalog_model_ids,
    validate_hop_model_effort,
)
from cursor_bridge.molten_interactions_send_js import interactions_send_expression
from cursor_bridge.molten_tab_model_confirm import (
    confirm_routed_model,
    read_latest_request_id,
)

_VERB: Final[str] = "molten-tab-send-v1"
_SURFACE: Final[str] = "molten.tab"
_END_STATE_NAME: Final[str] = "turn_sent"
_MODE: Final[str] = "agent"
_POLL_MS: Final[int] = 15000
_HANDOFF_NEEDLE: Final[str] = ""
_DETAIL_MAX_LEN: Final[int] = 400

_SEND_NOT_ACCEPTED: Final[frozenset[str]] = frozenset(
    {
        "startup_shared",
        "no_link_bridges",
        "no_interactions_send",
        "no_conversation_open",
        "interactions_send_rejected",
    }
)
_SENT_NOT_CONFIRMED: Final[frozenset[str]] = frozenset(
    {"conversation_open_rejected", "no_visible_user_turn"}
)

_EVIDENCE_KEYS: Final[tuple[str, ...]] = (
    "send",
    "catalog",
    "read_back",
    "error",
)

_FALLBACK_INTERNAL_ERROR: Final[dict[str, Any]] = {
    "ok": False,
    "verb": _VERB,
    "surface": _SURFACE,
    "step": "internal_error",
    "requested": {
        "session_id": "<unrepresentable>",
        "model": "<unrepresentable>",
        "model_params": None,
        "message_id": None,
        "mode": _MODE,
        "poll_ms": _POLL_MS,
        "handoff_needle": _HANDOFF_NEEDLE,
        "read_back": False,
    },
    "observed": {
        "delivery": "unknown",
        "message_id": None,
        "generation_id": None,
        "routed_model": None,
        "match": "unknown",
    },
    "end_state": {
        "name": _END_STATE_NAME,
        "reached": False,
        "elapsed_ms": 0,
        "attempts": 1,
    },
    "evidence": {
        "send": None,
        "catalog": None,
        "read_back": None,
        "error": {"type": "Exception", "message": "<envelope build failed>"},
    },
}

def _null_evidence() -> dict[str, Any]:
    return dict.fromkeys(_EVIDENCE_KEYS, None)


def _text_digest(text: str) -> dict[str, int | str]:
    raw = text.encode("utf-8", "surrogatepass")
    return {"length": len(text), "sha256": hashlib.sha256(raw).hexdigest()}


def _safe_echo(value: Any) -> Any:
    try:
        json.dumps(value)
        return value
    except Exception:
        pass
    try:
        return repr(value)
    except Exception:
        return "<unrepresentable>"


def _safe_exc_fields(exc: BaseException) -> tuple[str, str]:
    try:
        name = type(exc).__name__
    except Exception:
        name = "Exception"
    try:
        message = str(exc)
    except Exception:
        message = "<message unavailable>"
    return name, message


def _elapsed_ms_since(t0: float) -> int:
    return int((time.time() - t0) * 1000)


def _redact_text_fragments(
    value: str, *, text: str, needle: str, prefix: str
) -> str:
    """Replace message-derived substrings with ``{length, sha256}`` JSON objects."""
    out = value
    for piece in (text, needle, prefix):
        if not piece:
            continue
        meta = json.dumps(_text_digest(piece), separators=(",", ":"))
        forms = {
            piece,
            json.dumps(piece)[1:-1],
            json.dumps(piece, ensure_ascii=False)[1:-1],
            repr(piece)[1:-1],
        }
        for form in sorted(forms, key=len, reverse=True):
            if form and form in out:
                out = out.replace(form, meta)
    return out


def _truncate_detail(detail: str) -> str:
    if len(detail) <= _DETAIL_MAX_LEN:
        return detail
    return detail[:_DETAIL_MAX_LEN] + "…"


def _sanitize_error_message(message: str, *, text: str, needle: str, prefix: str) -> str:
    return _truncate_detail(
        _redact_text_fragments(message, text=text, needle=needle, prefix=prefix)
    )


class _SendProgress:
    """Delivery and partial envelope state for floor ``internal_error`` envelopes."""

    def __init__(self) -> None:
        self.text: str = ""
        self.needle: str = ""
        self.prefix: str = ""
        self.delivery: str | None = None
        self.reached: bool = False
        self.message_id: str | None = None
        self.generation_id: str | None = None
        self.routed_model: str | None = None
        self.match: str = "unknown"
        self.requested: dict[str, Any] | None = None
        self.evidence_send: dict[str, Any] | None = None
        self.evidence_catalog: dict[str, Any] | None = None
        self.evidence_read_back: dict[str, Any] | None = None
        self.baseline_generation_id: str | None = None
        self.binding_basis: str | None = None


def _end_state(*, reached: bool, elapsed_ms: int) -> dict[str, Any]:
    return {
        "name": _END_STATE_NAME,
        "reached": reached,
        "elapsed_ms": elapsed_ms,
        "attempts": 1,
    }


def _envelope(
    *,
    step: str,
    ok: bool,
    requested: dict[str, Any],
    observed: dict[str, Any],
    end_state: dict[str, Any],
    evidence: dict[str, Any],
) -> dict[str, Any]:
    return {
        "ok": ok,
        "verb": _VERB,
        "surface": _SURFACE,
        "step": step,
        "requested": requested,
        "observed": observed,
        "end_state": end_state,
        "evidence": evidence,
    }


def _observed(
    *,
    delivery: str,
    message_id: str | None = None,
    generation_id: str | None = None,
    routed_model: str | None = None,
    match: str = "unknown",
) -> dict[str, Any]:
    return {
        "delivery": delivery,
        "message_id": message_id,
        "generation_id": generation_id,
        "routed_model": routed_model,
        "match": match,
    }


def _delivery_table(
    step: str,
) -> tuple[bool, str, bool]:
    """Return (ok, delivery, reached) for a terminal step."""
    if step == "turn_sent":
        return True, "sent_confirmed", True
    if step == "read_back_unavailable":
        return True, "sent_confirmed", True
    if step == "sent_not_confirmed":
        return False, "sent_not_confirmed", True
    if step == "send_evaluation_failed":
        return False, "unknown", False
    if step in {
        "send_not_accepted",
        "invalid_session_id",
        "invalid_text",
        "empty_text",
        "invalid_model_id",
        "catalog_unavailable",
    }:
        return False, "not_sent", False
    if step == "internal_error":
        return False, "unknown", False
    return False, "not_sent", False


def _invalid_session_id(session_id: Any) -> bool:
    try:
        if not isinstance(session_id, str):
            return True
        return not session_id.strip()
    except Exception:
        return True


def _normalize_message_id(message_id: Any) -> str | None:
    if message_id is None:
        return None
    try:
        if not isinstance(message_id, str):
            return None
        stripped = message_id.strip()
        return stripped if stripped else None
    except Exception:
        return None


def _coerce_read_back(read_back: Any) -> bool:
    return read_back is True


def _normalize_daemon_log(daemon_log: str | Path | None) -> Path | None:
    if daemon_log is None:
        return None
    return Path(daemon_log)


def _catalog_invalid(catalog: Any) -> str | None:
    if catalog is None:
        return None
    try:
        if not isinstance(catalog, dict):
            return "catalog_unavailable"
        models = catalog.get("models")
        if not isinstance(models, list):
            return "catalog_unavailable"
    except Exception:
        return "catalog_unavailable"
    return None


def _send_evidence_from_js(
    js: dict[str, Any], *, text: str, needle: str, prefix: str
) -> dict[str, Any]:
    user_texts = js.get("userTexts")
    count = len(user_texts) if isinstance(user_texts, list) else None
    reason = js.get("reason")
    detail_raw = js.get("detail")
    detail_out: str | None = None
    if isinstance(detail_raw, str):
        detail_out = _truncate_detail(
            _redact_text_fragments(detail_raw, text=text, needle=needle, prefix=prefix)
        )
    elif detail_raw is not None:
        try:
            blob = json.dumps(detail_raw)
        except Exception:
            blob = repr(detail_raw)
        detail_out = _truncate_detail(
            _redact_text_fragments(blob, text=text, needle=needle, prefix=prefix)
        )
    msg_id = js.get("messageId")
    return {
        "reason": reason,
        "message_id": msg_id if isinstance(msg_id, str) else None,
        "transport": js.get("transport")
        if isinstance(js.get("transport"), str)
        else None,
        "user_row_count": count,
        "visible_basis": "needle_in_any_user_row",
        "detail": detail_out,
        "message_text": _text_digest(text),
    }


def _classify_js_step(js: dict[str, Any]) -> tuple[str, str]:
    ok = js.get("ok")
    if ok is True:
        return "turn_sent", "sent_confirmed"
    reason = js.get("reason")
    reason_s = reason if isinstance(reason, str) else ""
    if reason_s in _SENT_NOT_CONFIRMED:
        return "sent_not_confirmed", "sent_not_confirmed"
    if reason_s in _SEND_NOT_ACCEPTED:
        return "send_not_accepted", "not_sent"
    if ok is False:
        return "send_not_accepted", "unknown"
    return "send_not_accepted", "not_sent"


def _append_routing_line(
    log_path: Path,
    *,
    session_id: str,
    generation_id: str,
    model_id: str,
) -> None:
    marker = (
        "@anysphere/agent-host:turn-routing: Selected Agent Host turn runtime"
    )
    payload = json.dumps(
        {
            "conversationId": session_id,
            "generationUUID": generation_id,
            "modelId": model_id,
            "actionCase": "chat",
            "disposition": "routed",
            "reason": "model_selected",
            "runtime": "agent",
        },
        separators=(",", ":"),
    )
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(f"{marker} {payload}\n")


def _read_back_reason_for_confirm_step(confirm_step: str) -> str | None:
    if confirm_step in {"confirmed_match", "confirmed_mismatch"}:
        return None
    if confirm_step == "unconfirmed_no_baseline":
        return "no_baseline"
    if confirm_step == "unconfirmed_stale_id":
        return "stale_id"
    if confirm_step in {
        "unconfirmed_id_absent",
        "unconfirmed_no_id",
        "unconfirmed_unknown_decoration",
    }:
        return confirm_step
    if confirm_step in {
        "invalid_session_id",
        "invalid_model_id",
        "alias_unresolved",
    }:
        return confirm_step
    if confirm_step == "internal_error":
        return "internal_error"
    return confirm_step


def _observed_from_confirm(
    *,
    message_id: str | None,
    confirm: dict[str, Any],
) -> dict[str, Any]:
    confirm_step = confirm.get("step")
    cobs = confirm.get("observed") if isinstance(confirm.get("observed"), dict) else {}
    if confirm_step == "confirmed_match":
        req_id = cobs.get("request_id")
        gen = req_id if isinstance(req_id, str) else None
        slug_obj = cobs.get("model_observed")
        slug = (
            slug_obj.get("slug")
            if isinstance(slug_obj, dict) and isinstance(slug_obj.get("slug"), str)
            else None
        )
        return _observed(
            delivery="sent_confirmed",
            message_id=message_id,
            generation_id=gen,
            routed_model=slug,
            match="match",
        )
    if confirm_step == "confirmed_mismatch":
        req_id = cobs.get("request_id")
        gen = req_id if isinstance(req_id, str) else None
        slug_obj = cobs.get("model_observed")
        slug = (
            slug_obj.get("slug")
            if isinstance(slug_obj, dict) and isinstance(slug_obj.get("slug"), str)
            else None
        )
        return _observed(
            delivery="sent_confirmed",
            message_id=message_id,
            generation_id=gen,
            routed_model=slug,
            match="mismatch",
        )
    return _observed(
        delivery="sent_confirmed",
        message_id=message_id,
        generation_id=None,
        routed_model=None,
        match="unknown",
    )


def _read_back_evidence_from_confirm(
    *,
    confirm: dict[str, Any],
    baseline_request_id: str | None,
) -> dict[str, Any]:
    confirm_step = confirm.get("step") if isinstance(confirm.get("step"), str) else ""
    joined_id: str | None = None
    if confirm_step in {"confirmed_match", "confirmed_mismatch"}:
        cobs = confirm.get("observed")
        if isinstance(cobs, dict):
            req_id = cobs.get("request_id")
            if isinstance(req_id, str) and req_id.strip():
                joined_id = req_id.strip()
    selector: dict[str, Any] | None
    if joined_id is not None:
        selector = {"generation_id": joined_id}
    else:
        selector = None
    return {
        "selector": selector,
        "baseline_generation_id": baseline_request_id,
        "binding_basis": confirm_step,
        "probe_step": None,
        "probe_evidence": None,
        "reason": _read_back_reason_for_confirm_step(confirm_step),
        "error": None,
        "confirm": confirm,
    }


def map_send_outcome_from_confirm(
    *,
    confirm: dict[str, Any],
    requested: dict[str, Any],
    message_id: str | None,
    baseline_request_id: str | None,
    send_evidence: dict[str, Any] | None,
    catalog_evidence: dict[str, Any] | None,
    elapsed_ms: int,
) -> dict[str, Any]:
    """Map a confirm envelope into send's post-success read-back outcome."""
    confirm_step = confirm.get("step")
    if confirm_step in {"confirmed_match", "confirmed_mismatch"}:
        rb = _read_back_evidence_from_confirm(
            confirm=confirm, baseline_request_id=baseline_request_id
        )
        return _envelope(
            step="turn_sent",
            ok=True,
            requested=requested,
            observed=_observed_from_confirm(message_id=message_id, confirm=confirm),
            end_state=_end_state(reached=True, elapsed_ms=elapsed_ms),
            evidence={
                "send": send_evidence,
                "catalog": catalog_evidence,
                "read_back": rb,
                "error": None,
            },
        )
    rb = _read_back_evidence_from_confirm(
        confirm=confirm, baseline_request_id=baseline_request_id
    )
    return _envelope(
        step="read_back_unavailable",
        ok=True,
        requested=requested,
        observed=_observed_from_confirm(message_id=message_id, confirm=confirm),
        end_state=_end_state(reached=True, elapsed_ms=elapsed_ms),
        evidence={
            "send": send_evidence,
            "catalog": catalog_evidence,
            "read_back": rb,
            "error": None,
        },
    )


def _post_send_read_back_unavailable(
    progress: _SendProgress,
    *,
    elapsed_ms: int,
    reason: str,
    error: dict[str, Any] | None = None,
) -> dict[str, Any]:
    assert progress.requested is not None
    return _envelope(
        step="read_back_unavailable",
        ok=True,
        requested=progress.requested,
        observed=_observed(
            delivery="sent_confirmed",
            message_id=progress.message_id,
            generation_id=progress.generation_id,
            routed_model=progress.routed_model
            if isinstance(progress.routed_model, str)
            else None,
            match="unknown",
        ),
        end_state=_end_state(reached=True, elapsed_ms=elapsed_ms),
        evidence={
            "send": progress.evidence_send,
            "catalog": progress.evidence_catalog,
            "read_back": {
                **(progress.evidence_read_back or {}),
                "selector": (progress.evidence_read_back or {}).get("selector"),
                "baseline_generation_id": progress.baseline_generation_id,
                "binding_basis": (progress.evidence_read_back or {}).get(
                    "binding_basis"
                ),
                "probe_step": None,
                "probe_evidence": None,
                "confirm": (progress.evidence_read_back or {}).get("confirm"),
                "reason": reason,
                "error": error,
            },
            "error": None,
        },
    )


def _internal_error_envelope(
    progress: _SendProgress,
    *,
    t0: float,
    exc: BaseException,
    text: str,
    needle: str,
    prefix: str,
) -> dict[str, Any]:
    delivery = progress.delivery or "unknown"
    reached = progress.reached
    if delivery == "sent_confirmed":
        rb_type, rb_msg = _safe_exc_fields(exc)
        return _post_send_read_back_unavailable(
            progress,
            elapsed_ms=_elapsed_ms_since(t0),
            reason="internal_error",
            error={
                "type": rb_type,
                "message": _sanitize_error_message(
                    rb_msg, text=text, needle=needle, prefix=prefix
                ),
            },
        )
    if delivery not in {"not_sent", "unknown", "sent_not_confirmed"}:
        delivery = "unknown"
    err_type, err_msg = _safe_exc_fields(exc)
    err_msg = _sanitize_error_message(
        err_msg, text=text, needle=needle, prefix=prefix
    )
    requested = progress.requested or {
        "session_id": "<unrepresentable>",
        "model": "<unrepresentable>",
        "model_params": None,
        "message_id": None,
        "mode": _MODE,
        "poll_ms": _POLL_MS,
        "handoff_needle": _HANDOFF_NEEDLE,
        "read_back": False,
    }
    ok = False
    return _envelope(
        step="internal_error",
        ok=ok,
        requested=requested,
        observed=_observed(
            delivery=delivery,
            message_id=progress.message_id,
            generation_id=progress.generation_id,
            routed_model=progress.routed_model,
            match=progress.match,
        ),
        end_state=_end_state(reached=reached, elapsed_ms=_elapsed_ms_since(t0)),
        evidence={
            "send": progress.evidence_send,
            "catalog": progress.evidence_catalog,
            "read_back": progress.evidence_read_back,
            "error": {"type": err_type, "message": err_msg},
        },
    )


def _early_out(
    *,
    step: str,
    requested: dict[str, Any],
    evidence: dict[str, Any],
    t0: float,
    message_id: str | None = None,
) -> dict[str, Any]:
    ok, delivery, reached = _delivery_table(step)
    if step == "internal_error":
        ok, delivery, reached = False, "unknown", False
    return _envelope(
        step=step,
        ok=ok,
        requested=requested,
        observed=_observed(delivery=delivery, message_id=message_id),
        end_state=_end_state(reached=reached, elapsed_ms=_elapsed_ms_since(t0)),
        evidence=evidence,
    )


def _requested_block(
    *,
    session_id: str,
    model: str,
    model_params: list[dict[str, str]] | None,
    message_id: str | None,
    read_back: bool,
) -> dict[str, Any]:
    return {
        "session_id": session_id,
        "model": model,
        "model_params": model_params,
        "message_id": message_id,
        "mode": _MODE,
        "poll_ms": _POLL_MS,
        "handoff_needle": _HANDOFF_NEEDLE,
        "read_back": read_back,
    }


def send_with_model(
    session_id: str,
    text: str,
    model: str,
    *,
    evaluate_js: Callable[[str], dict[str, Any]],
    catalog: dict[str, Any] | None = None,
    message_id: str | None = None,
    read_back: bool = True,
    daemon_log: str | Path | None = None,
) -> dict[str, Any]:
    """Send one agent-mode turn with a validated catalog model id; never raises."""
    t0 = time.time()
    progress = _SendProgress()
    try:
        return _send_with_model_body(
            session_id,
            text,
            model,
            evaluate_js=evaluate_js,
            catalog=catalog,
            message_id=message_id,
            read_back=read_back,
            daemon_log=daemon_log,
            t0=t0,
            progress=progress,
        )
    except Exception as exc:
        try:
            return _internal_error_envelope(
                progress,
                t0=t0,
                exc=exc,
                text=progress.text,
                needle=progress.needle,
                prefix=progress.prefix,
            )
        except Exception:
            return dict(_FALLBACK_INTERNAL_ERROR)


def _send_with_model_body(
    session_id: str,
    text: str,
    model: str,
    *,
    evaluate_js: Callable[[str], dict[str, Any]],
    catalog: dict[str, Any] | None,
    message_id: str | None,
    read_back: bool,
    daemon_log: str | Path | None,
    t0: float,
    progress: _SendProgress,
) -> dict[str, Any]:
    read_back_flag = _coerce_read_back(read_back)
    norm_message_id = _normalize_message_id(message_id)
    log_path = _normalize_daemon_log(daemon_log)

    if _invalid_session_id(session_id):
        ev = _null_evidence()
        ev["error"] = None
        return _early_out(
            step="invalid_session_id",
            requested=_requested_block(
                session_id=_safe_echo(session_id),
                model=_safe_echo(model),
                model_params=None,
                message_id=norm_message_id,
                read_back=read_back_flag,
            ),
            evidence=ev,
            t0=t0,
        )

    assert isinstance(session_id, str)
    sid = session_id.strip()

    if not isinstance(text, str):
        ev = _null_evidence()
        return _early_out(
            step="invalid_text",
            requested=_requested_block(
                session_id=sid,
                model=_safe_echo(model),
                model_params=None,
                message_id=norm_message_id,
                read_back=read_back_flag,
            ),
            evidence=ev,
            t0=t0,
        )

    stripped_text = text.strip()
    needle = stripped_text[:80]
    prefix = stripped_text[:120]
    progress.text = stripped_text
    progress.needle = needle
    progress.prefix = prefix
    if not stripped_text:
        ev = _null_evidence()
        return _early_out(
            step="empty_text",
            requested=_requested_block(
                session_id=sid,
                model=_safe_echo(model),
                model_params=None,
                message_id=norm_message_id,
                read_back=read_back_flag,
            ),
            evidence=ev,
            t0=t0,
        )

    try:
        model_ok = isinstance(model, str) and bool(model.strip())
    except Exception:
        model_ok = False
    if not model_ok:
        ev = _null_evidence()
        return _early_out(
            step="invalid_model_id",
            requested=_requested_block(
                session_id=sid,
                model=_safe_echo(model),
                model_params=None,
                message_id=norm_message_id,
                read_back=read_back_flag,
            ),
            evidence=ev,
            t0=t0,
        )

    model_id = model.strip()  # isinstance(model, str) verified above
    cat_err = _catalog_invalid(catalog)
    if cat_err:
        req = _requested_block(
            session_id=sid,
            model=model_id,
            model_params=None,
            message_id=norm_message_id,
            read_back=read_back_flag,
        )
        ev = _null_evidence()
        ev["catalog"] = {"source": None, "allowed_ids": None, "error": "invalid_catalog_shape"}
        return _early_out(step=cat_err, requested=req, evidence=ev, t0=t0)

    cat_source = "injected"
    resolved_catalog: dict[str, Any] | None = catalog
    catalog_evidence: dict[str, Any] = {
        "source": cat_source,
        "allowed_ids": None,
        "error": None,
    }
    if catalog is None:
        cat_source = "fetched"
        catalog_evidence["source"] = cat_source
        try:
            resolved_catalog = fetch_cursor_catalog()
            if _catalog_invalid(resolved_catalog):
                raise ValueError("invalid_catalog_shape")
        except Exception as exc:
            err_type, err_msg = _safe_exc_fields(exc)
            catalog_evidence["error"] = {
                "type": err_type,
                "message": _sanitize_error_message(
                    err_msg, text=stripped_text, needle=needle, prefix=prefix
                ),
            }
            req = _requested_block(
                session_id=sid,
                model=model_id,
                model_params=None,
                message_id=norm_message_id,
                read_back=read_back_flag,
            )
            ev = _null_evidence()
            ev["catalog"] = catalog_evidence
            return _early_out(
                step="catalog_unavailable", requested=req, evidence=ev, t0=t0
            )

    assert resolved_catalog is not None
    try:
        wire_model = validate_hop_model_effort(
            model_id, None, catalog=resolved_catalog
        )
    except ValueError as exc:
        allowed = list_catalog_model_ids(resolved_catalog)
        err_type, err_msg = _safe_exc_fields(exc)
        catalog_evidence["allowed_ids"] = allowed
        catalog_evidence["error"] = {
            "type": err_type,
            "message": _sanitize_error_message(
                err_msg, text=stripped_text, needle=needle, prefix=prefix
            ),
        }
        req = _requested_block(
            session_id=sid,
            model=model_id,
            model_params=None,
            message_id=norm_message_id,
            read_back=read_back_flag,
        )
        ev = _null_evidence()
        ev["catalog"] = catalog_evidence
        return _early_out(
            step="invalid_model_id", requested=req, evidence=ev, t0=t0
        )

    model_params = wire_model.get("params")
    if not isinstance(model_params, list):
        model_params = []

    req = _requested_block(
        session_id=sid,
        model=model_id,
        model_params=model_params,
        message_id=norm_message_id,
        read_back=read_back_flag,
    )
    progress.requested = req
    progress.evidence_catalog = catalog_evidence
    progress.delivery = "not_sent"

    baseline_request_id: str | None = None
    if read_back_flag:
        baseline_request_id, _baseline_lri = read_latest_request_id(evaluate_js, sid)
        progress.baseline_generation_id = baseline_request_id

    expression = interactions_send_expression(
        sid,
        stripped_text,
        model=wire_model,
        mode=_MODE,
        message_id=norm_message_id,
        poll_ms=_POLL_MS,
        handoff_needle=_HANDOFF_NEEDLE,
    )

    if not callable(evaluate_js):
        ev = _null_evidence()
        ev["catalog"] = catalog_evidence
        ev["error"] = {"type": "TypeError", "message": "evaluate_js is not callable"}
        return _early_out(
            step="send_evaluation_failed",
            requested=req,
            evidence=ev,
            t0=t0,
            message_id=norm_message_id,
        )

    progress.delivery = "unknown"
    try:
        js_result = evaluate_js(expression)
    except Exception as exc:
        err_type, err_msg = _safe_exc_fields(exc)
        ev = _null_evidence()
        ev["catalog"] = catalog_evidence
        ev["error"] = {
            "type": err_type,
            "message": _sanitize_error_message(
                err_msg, text=stripped_text, needle=needle, prefix=prefix
            ),
        }
        return _early_out(
            step="send_evaluation_failed",
            requested=req,
            evidence=ev,
            t0=t0,
            message_id=norm_message_id,
        )

    try:
        js_ok = js_result.get("ok") if isinstance(js_result, dict) else None
        js_usable = isinstance(js_result, dict) and isinstance(js_ok, bool)
    except Exception as exc:
        err_type, err_msg = _safe_exc_fields(exc)
        ev = _null_evidence()
        ev["catalog"] = catalog_evidence
        ev["error"] = {
            "type": err_type,
            "message": _sanitize_error_message(
                err_msg, text=stripped_text, needle=needle, prefix=prefix
            ),
        }
        return _early_out(
            step="send_evaluation_failed",
            requested=req,
            evidence=ev,
            t0=t0,
            message_id=norm_message_id,
        )
    if not js_usable:
        ev = _null_evidence()
        ev["catalog"] = catalog_evidence
        ev["error"] = {
            "type": "ValueError",
            "message": "evaluate_js returned unusable value",
        }
        return _early_out(
            step="send_evaluation_failed",
            requested=req,
            evidence=ev,
            t0=t0,
            message_id=norm_message_id,
        )

    if js_ok is True:
        progress.delivery = "sent_confirmed"
        progress.reached = True

    send_ev = _send_evidence_from_js(
        js_result, text=stripped_text, needle=needle, prefix=prefix
    )
    progress.evidence_send = send_ev
    js_msg = send_ev.get("message_id")
    if isinstance(js_msg, str):
        progress.message_id = js_msg
    elif norm_message_id:
        progress.message_id = norm_message_id

    step, delivery = _classify_js_step(js_result)
    ok, delivery_fixed, reached = _delivery_table(step)
    if step == "send_not_accepted" and js_result.get("ok") is False:
        reason = js_result.get("reason")
        if isinstance(reason, str) and reason not in _SEND_NOT_ACCEPTED.union(
            _SENT_NOT_CONFIRMED
        ):
            delivery_fixed = "unknown"
            ok = False
            reached = False

    progress.delivery = delivery_fixed
    progress.reached = reached

    if js_result.get("ok") is not True:
        return _envelope(
            step=step,
            ok=ok,
            requested=req,
            observed=_observed(
                delivery=delivery_fixed, message_id=progress.message_id
            ),
            end_state=_end_state(reached=reached, elapsed_ms=_elapsed_ms_since(t0)),
            evidence={
                "send": send_ev,
                "catalog": catalog_evidence,
                "read_back": None,
                "error": None,
            },
        )

    progress.delivery = "sent_confirmed"
    progress.reached = True

    try:
        if not read_back_flag:
            return _envelope(
                step="turn_sent",
                ok=True,
                requested=req,
                observed=_observed(
                    delivery="sent_confirmed",
                    message_id=progress.message_id,
                    match="unknown",
                ),
                end_state=_end_state(reached=True, elapsed_ms=_elapsed_ms_since(t0)),
                evidence={
                    "send": send_ev,
                    "catalog": catalog_evidence,
                    "read_back": None,
                    "error": None,
                },
            )

        progress.evidence_read_back = {
            "selector": None,
            "baseline_generation_id": baseline_request_id,
            "binding_basis": None,
            "probe_step": None,
            "probe_evidence": None,
            "reason": None,
            "error": None,
            "confirm": None,
        }
        confirm = confirm_routed_model(
            sid,
            {"model": model_id},
            evaluate_js=evaluate_js,
            baseline_request_id=baseline_request_id,
            daemon_log=log_path,
        )
        out = map_send_outcome_from_confirm(
            confirm=confirm,
            requested=req,
            message_id=progress.message_id,
            baseline_request_id=baseline_request_id,
            send_evidence=send_ev,
            catalog_evidence=catalog_evidence,
            elapsed_ms=_elapsed_ms_since(t0),
        )
        rb = out.get("evidence", {}).get("read_back")
        if isinstance(rb, dict):
            progress.evidence_read_back = rb
        obs = out.get("observed") if isinstance(out.get("observed"), dict) else {}
        progress.generation_id = obs.get("generation_id")
        progress.routed_model = obs.get("routed_model")
        progress.match = obs.get("match", "unknown")
        return out
    except Exception as exc:
        rb_type, rb_msg = _safe_exc_fields(exc)
        return _post_send_read_back_unavailable(
            progress,
            elapsed_ms=_elapsed_ms_since(t0),
            reason="internal_error",
            error={
                "type": rb_type,
                "message": _sanitize_error_message(
                    rb_msg, text=stripped_text, needle=needle, prefix=prefix
                ),
            },
        )
