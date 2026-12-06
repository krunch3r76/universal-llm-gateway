"""Confirm which model the host routed for one Molten tab turn (routing-line join).

The caller must serialize sends on ``session_id`` for the entire baseline → turn →
confirm window (no overlapping or interleaved sends on that session). This verb
cannot verify that precondition; when it returns ``model_confirmed`` of
``"confirmed"`` or ``"mismatched"``, ``observed.evidence`` records
``serialization: "caller_asserted"`` as a literal reminder that confirmation
rests on the caller's guarantee.

``requested`` must carry exactly one of ``model`` (wire slug) or ``duty`` (duty key).
``resolve_duty`` is consulted only for ``duty``. A duty name written into ``model``
is a caller error this verb cannot detect, because detecting it would require
reading the model catalog, which this verb never does.

Reads ``daemon.log`` routing lines and ``conversation.latestRequestId`` via
injected ``evaluate_js`` only — no session store, no sqlite, no network.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Final

from cursor_bridge.molten_applied_settings import (
    _default_agent_host_daemon_root,
    _read_log_tail,
    _routing_lines_in_tail,
)
from cursor_bridge.molten_interactions_send_js import MOLTEN_LINK_BRIDGES_FN

_VERB: Final[str] = "molten-tab-confirm-model-v1"
_SURFACE: Final[str] = "molten.tab"
_END_STATE_NAME: Final[str] = "routed_model_confirmed"

_PRODUCTION_SUFFIX_TABLE: Final[tuple[str, ...]] = ()

_DECORATION_TAIL_MARKERS: Final[tuple[str, ...]] = (
    "-thinking-high",
    "-high-fast",
    "-high",
    "-low",
    "-medium",
    "-max",
    "-xhigh",
    "-fast",
)

_EVIDENCE_KEYS: Final[tuple[str, ...]] = (
    "daemon_log",
    "latest_request_id",
    "routing",
    "error",
)

_FALLBACK_INTERNAL_ERROR: Final[dict[str, Any]] = {
    "ok": False,
    "verb": _VERB,
    "surface": _SURFACE,
    "step": "internal_error",
    "requested": {
        "session_id": "<unrepresentable>",
        "requested_model": "<unrepresentable>",
        "baseline_request_id": None,
    },
    "observed": {
        "tab": None,
        "model_requested": {"alias": None, "slug": None},
        "model_observed": {"slug": None, "store": None},
        "model_confirmed": "unconfirmable",
        "confirmed_by": None,
        "request_id": None,
        "per_field": {
            "model": {"requested": None, "observed": None, "verdict": "unconfirmable", "source": None},
            "effort": {"requested": None, "observed": None, "verdict": "unconfirmable", "source": None},
            "fast": {"requested": None, "observed": None, "verdict": "unconfirmable", "source": None},
        },
        "evidence": None,
    },
    "end_state": {
        "name": _END_STATE_NAME,
        "reached": False,
        "elapsed_ms": 0,
        "attempts": 1,
    },
    "evidence": {
        "daemon_log": None,
        "latest_request_id": None,
        "routing": None,
        "error": {"type": "Exception", "message": "<envelope build failed>"},
    },
}


def _decoration_suffix_table() -> tuple[str, ...]:
    """Return the known-decoration suffix table (production default is empty)."""
    return _PRODUCTION_SUFFIX_TABLE


def _null_observed() -> dict[str, Any]:
    return {
        "tab": None,
        "model_requested": {"alias": None, "slug": None},
        "model_observed": {"slug": None, "store": None},
        "model_confirmed": "unconfirmable",
        "confirmed_by": None,
        "request_id": None,
        "per_field": _null_per_field(),
        "evidence": None,
    }


def _null_per_field() -> dict[str, Any]:
    return {
        "model": _field_slot(None, None, "unconfirmable", None),
        "effort": _field_slot(None, None, "unconfirmable", None),
        "fast": _field_slot(None, None, "unconfirmable", None),
    }


def _field_slot(
    requested: Any,
    observed: Any,
    verdict: str,
    source: str | None,
) -> dict[str, Any]:
    return {
        "requested": requested,
        "observed": observed,
        "verdict": verdict,
        "source": source,
    }


def _null_evidence() -> dict[str, Any]:
    return dict.fromkeys(_EVIDENCE_KEYS, None)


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


def _end_state(*, step: str, elapsed_ms: int) -> dict[str, Any]:
    return {
        "name": _END_STATE_NAME,
        "reached": _step_reached(step),
        "elapsed_ms": elapsed_ms,
        "attempts": 1,
    }


def _step_reached(step: str) -> bool:
    return step in {"confirmed_match", "confirmed_mismatch"}


def latest_request_id_expression(session_id: str) -> str:
    """Build an async IIFE that reads ``conversation.latestRequestId``."""
    payload = json.dumps({"sessionId": session_id})
    return (
        r"""
(async () => {
"""
        + MOLTEN_LINK_BRIDGES_FN
        + rf"""
  const args = {payload};
  const resolved = await moltenLinkBridges();
  if (!resolved.ok) return resolved;
  const bridges = resolved.bridges;
  const conversation = bridges && bridges.conversation;
  if (!conversation || typeof conversation.latestRequestId !== 'function') {{
    return {{ok: false, reason: 'no_latest_request_id'}};
  }}
  try {{
    const requestId = await conversation.latestRequestId({{sessionId: args.sessionId}});
    return {{ok: true, requestId}};
  }} catch (e) {{
    return {{ok: false, reason: 'latest_request_id_threw', detail: String(e && e.message || e)}};
  }}
}})();
"""
    )


def _invalid_session_id(session_id: Any) -> bool:
    try:
        if not isinstance(session_id, str):
            return True
        return not session_id.strip()
    except Exception:
        return True


def _normalize_daemon_log(daemon_log: str | Path | None) -> Path | None:
    if daemon_log is None:
        return None
    return Path(daemon_log)


def _has_unknown_decoration(slug: str, table: tuple[str, ...]) -> bool:
    for suffix in sorted(table, key=len, reverse=True):
        if slug.endswith(suffix) and len(slug) > len(suffix):
            return False
    for marker in _DECORATION_TAIL_MARKERS:
        if slug.endswith(marker) and len(slug) > len(marker):
            return True
    return False


def _strip_known_suffix(slug: str, table: tuple[str, ...]) -> str:
    for suffix in sorted(table, key=len, reverse=True):
        if slug.endswith(suffix) and len(slug) > len(suffix):
            return slug[: -len(suffix)]
    return slug


def _routing_row_for_generation(
    routing: list[dict[str, Any]],
    *,
    session_id: str,
    generation_id: str,
) -> dict[str, Any] | None:
    matches: list[dict[str, Any]] = []
    for row in routing:
        payload = row.get("payload")
        if not isinstance(payload, dict):
            continue
        if payload.get("conversationId") != session_id:
            continue
        gen = payload.get("generationUUID")
        if gen == generation_id:
            matches.append(row)
    return matches[-1] if matches else None


def _payload_model_id(payload: dict[str, Any]) -> str | None:
    val = payload.get("modelId")
    if isinstance(val, str) and val.strip():
        return val.strip()
    return None


def _parse_requested(
    requested: Any,
) -> tuple[dict[str, Any] | None, str | None]:
    """Return (echo_dict, error_step)."""
    if not isinstance(requested, dict):
        return None, "invalid_model_id"
    try:
        model_present = "model" in requested
        duty_present = "duty" in requested
        model_raw = requested.get("model") if model_present else None
        duty_raw = requested.get("duty") if duty_present else None
    except Exception:
        return None, "invalid_model_id"
    if model_present == duty_present:
        return None, "invalid_model_id"
    has_model = model_present and isinstance(model_raw, str) and bool(model_raw.strip())
    has_duty = duty_present and isinstance(duty_raw, str) and bool(duty_raw.strip())
    if not has_model and not has_duty:
        return None, "invalid_model_id"
    out: dict[str, Any] = {}
    if has_duty:
        assert isinstance(duty_raw, str)
        out["duty"] = duty_raw.strip()
    else:
        assert isinstance(model_raw, str)
        out["model"] = model_raw.strip()
    for key in ("effort", "fast"):
        if key in requested:
            out[key] = requested.get(key)
    return out, None


def _resolve_duty_slug(
    duty_key: str,
    *,
    resolve_duty: Callable[[str], dict] | None,
) -> tuple[str | None, str | None]:
    """Return (wire_slug, error_step). ``alias`` echo is the duty key itself."""
    if resolve_duty is None:
        return None, "alias_unresolved"
    try:
        resolved = resolve_duty(duty_key)
    except Exception:
        return None, "alias_unresolved"
    if not isinstance(resolved, dict):
        return None, "alias_unresolved"
    try:
        slug = resolved.get("slug")
    except Exception:
        return None, "alias_unresolved"
    if not isinstance(slug, str) or not slug.strip():
        return None, "alias_unresolved"
    return slug.strip(), None


def read_latest_request_id(
    evaluate_js: Callable[[str], dict[str, Any]],
    session_id: str,
) -> tuple[str | None, dict[str, Any]]:
    """Read the tab's latest request id. Returns (request_id or None, evidence)."""
    expr = latest_request_id_expression(session_id)
    if not callable(evaluate_js):
        return None, {"ok": False, "reason": "evaluate_js_not_callable"}
    try:
        js = evaluate_js(expr)
    except Exception as exc:
        err_type, err_msg = _safe_exc_fields(exc)
        return None, {
            "ok": False,
            "reason": "evaluate_js_raised",
            "error": {"type": err_type, "message": err_msg},
        }
    if not isinstance(js, dict):
        return None, {"ok": False, "reason": "evaluate_js_unusable"}
    try:
        if js.get("ok") is not True:
            return None, dict(js)
        req_id = js.get("requestId")
    except Exception:
        return None, {"ok": False, "reason": "evaluate_js_unusable"}
    if not isinstance(req_id, str) or not req_id.strip():
        return None, dict(js) if isinstance(js, dict) else {"ok": False}
    return req_id.strip(), dict(js)


def _read_post_request_id(
    evaluate_js: Callable[[str], dict[str, Any]],
    session_id: str,
) -> tuple[str | None, dict[str, Any]]:
    return read_latest_request_id(evaluate_js, session_id)


def _envelope(
    *,
    step: str,
    ok: bool,
    requested_block: dict[str, Any],
    observed: dict[str, Any],
    end_state: dict[str, Any],
    evidence: dict[str, Any],
) -> dict[str, Any]:
    return {
        "ok": ok,
        "verb": _VERB,
        "surface": _SURFACE,
        "step": step,
        "requested": requested_block,
        "observed": observed,
        "end_state": end_state,
        "evidence": evidence,
    }


def _unconfirmed_observed(
    *,
    tab: str,
    slug: str | None,
    alias: str | None,
    request_id: str | None = None,
    model_observed_slug: str | None = None,
) -> dict[str, Any]:
    return {
        "tab": tab,
        "model_requested": {"alias": alias, "slug": slug},
        "model_observed": {
            "slug": model_observed_slug,
            "store": "daemon_log.routing_line" if model_observed_slug else None,
        },
        "model_confirmed": "unconfirmable",
        "confirmed_by": None,
        "request_id": request_id,
        "per_field": _null_per_field(),
        "evidence": None,
    }


def _confirmed_observed(
    *,
    tab: str,
    alias: str | None,
    requested_slug: str,
    observed_slug: str,
    request_id: str,
    model_confirmed: str,
    model_verdict: str,
    effort_requested: Any,
    fast_requested: Any,
    include_serialization: bool,
) -> dict[str, Any]:
    store = "daemon_log.routing_line"
    per_field = {
        "model": _field_slot(
            requested_slug,
            observed_slug,
            model_verdict,
            store,
        ),
        "effort": _field_slot(
            effort_requested,
            None,
            "unconfirmable",
            f"{store}.modelId_silent",
        ),
        "fast": _field_slot(
            fast_requested,
            None,
            "unconfirmable",
            f"{store}.modelId_silent",
        ),
    }
    obs_evidence = (
        {"serialization": "caller_asserted"} if include_serialization else None
    )
    return {
        "tab": tab,
        "model_requested": {"alias": alias, "slug": requested_slug},
        "model_observed": {"slug": observed_slug, "store": store},
        "model_confirmed": model_confirmed,
        "confirmed_by": "daemon_log.routing_line.generationUUID",
        "request_id": request_id,
        "per_field": per_field,
        "evidence": obs_evidence,
    }


def confirm_routed_model(
    session_id: str,
    requested: dict,
    *,
    evaluate_js: Callable[[str], dict[str, Any]],
    baseline_request_id: str | None,
    daemon_log: str | Path | None = None,
    resolve_duty: Callable[[str], dict] | None = None,
) -> dict[str, Any]:
    """Join post-turn request id to a routing line model id; never raises."""
    t0 = time.time()
    try:
        return _confirm_body(
            session_id,
            requested,
            evaluate_js=evaluate_js,
            baseline_request_id=baseline_request_id,
            daemon_log=daemon_log,
            resolve_duty=resolve_duty,
            t0=t0,
        )
    except Exception as exc:
        try:
            err_type, err_msg = _safe_exc_fields(exc)
            req_block = {
                "session_id": _safe_echo(session_id),
                "requested_model": _safe_echo(requested),
                "baseline_request_id": baseline_request_id,
            }
            return _envelope(
                step="internal_error",
                ok=False,
                requested_block=req_block,
                observed=_null_observed(),
                end_state=_end_state(
                    step="internal_error", elapsed_ms=_elapsed_ms_since(t0)
                ),
                evidence={
                    **_null_evidence(),
                    "error": {"type": err_type, "message": err_msg},
                },
            )
        except Exception:
            return dict(_FALLBACK_INTERNAL_ERROR)


def _confirm_body(
    session_id: Any,
    requested: Any,
    *,
    evaluate_js: Callable[[str], dict[str, Any]],
    baseline_request_id: str | None,
    daemon_log: str | Path | None,
    resolve_duty: Callable[[str], dict] | None,
    t0: float,
) -> dict[str, Any]:
    def elapsed() -> int:
        return _elapsed_ms_since(t0)

    parsed_req, req_err = _parse_requested(requested)
    req_block = {
        "session_id": _safe_echo(session_id),
        "requested_model": _safe_echo(requested) if parsed_req is None else parsed_req,
        "baseline_request_id": baseline_request_id,
    }

    if _invalid_session_id(session_id):
        return _envelope(
            step="invalid_session_id",
            ok=False,
            requested_block=req_block,
            observed=_null_observed(),
            end_state=_end_state(step="invalid_session_id", elapsed_ms=elapsed()),
            evidence={**_null_evidence(), "error": None},
        )

    assert isinstance(session_id, str)
    sid = session_id.strip()

    if req_err:
        req_block["requested_model"] = _safe_echo(requested)
        return _envelope(
            step=req_err,
            ok=False,
            requested_block=req_block,
            observed=_null_observed(),
            end_state=_end_state(step=req_err, elapsed_ms=elapsed()),
            evidence={**_null_evidence(), "error": None},
        )

    assert parsed_req is not None
    effort_req = parsed_req.get("effort")
    fast_req = parsed_req.get("fast")
    alias_echo: str | None = None
    wire_slug: str | None

    if "duty" in parsed_req:
        duty_key = parsed_req["duty"]
        alias_echo = duty_key
        wire_slug, alias_err = _resolve_duty_slug(
            duty_key, resolve_duty=resolve_duty
        )
        if alias_err:
            return _envelope(
                step=alias_err,
                ok=False,
                requested_block=req_block,
                observed=_unconfirmed_observed(
                    tab=sid, slug=None, alias=alias_echo
                ),
                end_state=_end_state(step=alias_err, elapsed_ms=elapsed()),
                evidence={**_null_evidence(), "error": None},
            )
    else:
        wire_slug = parsed_req["model"]

    assert wire_slug is not None
    req_block["requested_model"] = dict(parsed_req)

    if not isinstance(baseline_request_id, str) or not baseline_request_id.strip():
        return _envelope(
            step="unconfirmed_no_baseline",
            ok=True,
            requested_block=req_block,
            observed=_unconfirmed_observed(
                tab=sid, slug=wire_slug, alias=alias_echo
            ),
            end_state=_end_state(step="unconfirmed_no_baseline", elapsed_ms=elapsed()),
            evidence={**_null_evidence(), "error": None},
        )

    table = _decoration_suffix_table()

    post_id, lri_evidence = _read_post_request_id(evaluate_js, sid)
    if post_id is None:
        return _envelope(
            step="unconfirmed_no_id",
            ok=True,
            requested_block=req_block,
            observed=_unconfirmed_observed(
                tab=sid, slug=wire_slug, alias=alias_echo
            ),
            end_state=_end_state(step="unconfirmed_no_id", elapsed_ms=elapsed()),
            evidence={
                **_null_evidence(),
                "latest_request_id": lri_evidence,
                "error": None,
            },
        )

    baseline_norm = (
        baseline_request_id.strip()
        if isinstance(baseline_request_id, str)
        else baseline_request_id
    )
    if post_id == baseline_norm:
        return _envelope(
            step="unconfirmed_stale_id",
            ok=True,
            requested_block=req_block,
            observed=_unconfirmed_observed(
                tab=sid,
                slug=wire_slug,
                alias=alias_echo,
                request_id=post_id,
            ),
            end_state=_end_state(step="unconfirmed_stale_id", elapsed_ms=elapsed()),
            evidence={
                **_null_evidence(),
                "latest_request_id": lri_evidence,
                "error": None,
            },
        )

    log_path = (
        _normalize_daemon_log(daemon_log)
        if daemon_log is not None
        else _default_agent_host_daemon_root() / "daemon.log"
    )

    daemon_log_evidence: dict[str, Any] = {
        "path": str(log_path),
        "tail_start_offset": None,
        "tail_bytes": None,
        "session_row_count": None,
        "byte_offset": None,
        "line": None,
    }

    if not log_path.is_file():
        return _envelope(
            step="unconfirmed_id_absent",
            ok=True,
            requested_block=req_block,
            observed=_unconfirmed_observed(
                tab=sid,
                slug=wire_slug,
                alias=alias_echo,
                request_id=post_id,
            ),
            end_state=_end_state(step="unconfirmed_id_absent", elapsed_ms=elapsed()),
            evidence={
                **_null_evidence(),
                "latest_request_id": lri_evidence,
                "daemon_log": daemon_log_evidence,
                "error": None,
            },
        )

    tail, tail_start = _read_log_tail(log_path)
    routing = _routing_lines_in_tail(tail, tail_start)
    daemon_log_evidence["tail_start_offset"] = tail_start
    daemon_log_evidence["tail_bytes"] = len(tail)
    session_rows = [
        r
        for r in routing
        if isinstance(r.get("payload"), dict)
        and r["payload"].get("conversationId") == sid
    ]
    daemon_log_evidence["session_row_count"] = len(session_rows)

    picked = _routing_row_for_generation(
        routing, session_id=sid, generation_id=post_id
    )
    if picked is None:
        return _envelope(
            step="unconfirmed_id_absent",
            ok=True,
            requested_block=req_block,
            observed=_unconfirmed_observed(
                tab=sid,
                slug=wire_slug,
                alias=alias_echo,
                request_id=post_id,
            ),
            end_state=_end_state(step="unconfirmed_id_absent", elapsed_ms=elapsed()),
            evidence={
                **_null_evidence(),
                "latest_request_id": lri_evidence,
                "daemon_log": daemon_log_evidence,
                "error": None,
            },
        )

    payload = picked.get("payload")
    assert isinstance(payload, dict)
    daemon_log_evidence["byte_offset"] = picked.get("byte_offset")
    daemon_log_evidence["line"] = picked.get("line")

    observed_model = _payload_model_id(payload)
    routing_evidence = {
        "generation_id": post_id,
        "model_id": observed_model,
        "byte_offset": picked.get("byte_offset"),
    }

    if observed_model is None:
        return _envelope(
            step="unconfirmed_id_absent",
            ok=True,
            requested_block=req_block,
            observed=_unconfirmed_observed(
                tab=sid,
                slug=wire_slug,
                alias=alias_echo,
                request_id=post_id,
            ),
            end_state=_end_state(step="unconfirmed_id_absent", elapsed_ms=elapsed()),
            evidence={
                **_null_evidence(),
                "latest_request_id": lri_evidence,
                "daemon_log": daemon_log_evidence,
                "routing": routing_evidence,
                "error": None,
            },
        )

    evidence_block = {
        "daemon_log": daemon_log_evidence,
        "latest_request_id": lri_evidence,
        "routing": routing_evidence,
        "error": None,
    }

    matches = wire_slug == observed_model or _strip_known_suffix(
        wire_slug, table
    ) == observed_model
    if matches:
        obs = _confirmed_observed(
            tab=sid,
            alias=alias_echo,
            requested_slug=wire_slug,
            observed_slug=observed_model,
            request_id=post_id,
            model_confirmed="confirmed",
            model_verdict="confirmed",
            effort_requested=effort_req,
            fast_requested=fast_req,
            include_serialization=True,
        )
        return _envelope(
            step="confirmed_match",
            ok=True,
            requested_block=req_block,
            observed=obs,
            end_state=_end_state(step="confirmed_match", elapsed_ms=elapsed()),
            evidence=evidence_block,
        )

    if _has_unknown_decoration(wire_slug, table):
        return _envelope(
            step="unconfirmed_unknown_decoration",
            ok=True,
            requested_block=req_block,
            observed=_unconfirmed_observed(
                tab=sid,
                slug=wire_slug,
                alias=alias_echo,
                request_id=post_id,
            ),
            end_state=_end_state(
                step="unconfirmed_unknown_decoration", elapsed_ms=elapsed()
            ),
            evidence=evidence_block,
        )

    obs = _confirmed_observed(
        tab=sid,
        alias=alias_echo,
        requested_slug=wire_slug,
        observed_slug=observed_model,
        request_id=post_id,
        model_confirmed="mismatched",
        model_verdict="mismatched",
        effort_requested=effort_req,
        fast_requested=fast_req,
        include_serialization=True,
    )
    return _envelope(
        step="confirmed_mismatch",
        ok=False,
        requested_block=req_block,
        observed=obs,
        end_state=_end_state(step="confirmed_mismatch", elapsed_ms=elapsed()),
        evidence=evidence_block,
    )
