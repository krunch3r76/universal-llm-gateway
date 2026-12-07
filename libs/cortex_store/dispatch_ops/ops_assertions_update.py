"""Assertion update + supersede + single-get ops.

Split from ops_assertions.py to keep individual modules under SLOC budget per
[quality]. The umbrella ops_assertions module re-exports these names so the
dispatcher import surface stays backward-compatible.
"""

from __future__ import annotations

from typing import Any

from universal_logging import get_logger

from ..routes.assertions import (
    _supersede_assertion_impl,
    _update_assertion_impl,
)
from ._assertions_shared import (
    _UNSET,
    _coerce_evidence_uris,
    _emit_predicate_form_normalize_events,
    _project_seeded_by,
)
from ._shared import record
from ._write_validation import (
    collect_missing_required,
    field_error,
    validation_error_response,
)

logger = get_logger("cortex-api.dispatch_ops.assertions")

_SQLITE_INT64_MIN = -(2**63)
_SQLITE_INT64_MAX = 2**63 - 1


def _assertion_id_out_of_sqlite_range(value: int) -> bool:
    return value < _SQLITE_INT64_MIN or value > _SQLITE_INT64_MAX


def _invalid_assertion_id_response(assertion_id: object, *, detail: str | None = None) -> dict[str, Any]:
    message = detail or (
        f"invalid assertion_id {assertion_id!r}; expected integer, digit "
        "string, 'a:N', or 'assertion:N'"
    )
    return validation_error_response(
        [
            field_error(
                "assertion_id",
                message,
                code="invalid_assertion_id",
            )
        ]
    )

_ASSERTION_UPDATE_ACCEPTED_KEYS: frozenset[str] = frozenset(
    {
        "superseded_by",
        "valid_from",
        "valid_until",
        "confidence",
        "confidence_score",
        "review_status",
        "reviewer",
        "reviewed_at",
        "review_notes",
        "evidence_uris",
        "reasoning_summary",
        "predicate_form",
        "prospective_summary",
        "events_json",
        "resolution_status",
        "fulfillment_assertion_id",
    }
)

_SUPERSEDE_ACCEPTED_KEYS: frozenset[str] = frozenset(
    {
        "evidence_uris",
        "valid_from",
        "derivation_type",
        "reasoning_summary",
        "seeded_by",
        "chunk_id",
        "confidence_score",
        "acknowledge_audit_gaps",
        "attributes",
        "predicate_form",
        "revision_type",
    }
)


def _dropped_dispatch_key_warnings(
    dropped_keys: list[str],
    *,
    op_name: str,
    accepted_keys: frozenset[str],
) -> list[dict[str, str]]:
    accepted = ", ".join(sorted(accepted_keys))
    return [
        {
            "category": "dispatch",
            "field": key,
            "message": (
                f"Key {key!r} is not accepted by {op_name} and was "
                f"discarded. Accepted keys: {accepted}."
            ),
        }
        for key in sorted(dropped_keys)
    ]


def _attach_dropped_key_warnings(
    result: dict[str, Any],
    dropped_keys: list[str],
    *,
    op_name: str = "assertion_update",
    accepted_keys: frozenset[str] = _ASSERTION_UPDATE_ACCEPTED_KEYS,
) -> dict[str, Any]:
    if not dropped_keys:
        return result
    existing = result.get("validation_warnings") or []
    result["validation_warnings"] = [
        *existing,
        *_dropped_dispatch_key_warnings(
            dropped_keys, op_name=op_name, accepted_keys=accepted_keys
        ),
    ]
    return result


def _resolve_assertion_get_id(
    assertion_id: int | str | None,
) -> tuple[int | None, dict[str, Any] | None]:
    """Normalize assertion_get id: int, digits, ``a:N``, or ``assertion:N``."""
    if assertion_id is None:
        return None, {"error": "assertion_id is required"}
    if isinstance(assertion_id, bool):
        return None, validation_error_response(
            [
                field_error(
                    "assertion_id",
                    f"invalid assertion_id {assertion_id!r}; expected integer, "
                    "digit string, 'a:N', or 'assertion:N'",
                    code="invalid_assertion_id",
                )
            ]
        )
    if isinstance(assertion_id, int):
        if _assertion_id_out_of_sqlite_range(assertion_id):
            return None, _invalid_assertion_id_response(
                assertion_id,
                detail=(
                    f"invalid assertion_id {assertion_id!r}; id must fit SQLite "
                    "signed 64-bit integer range"
                ),
            )
        return assertion_id, None
    if not isinstance(assertion_id, str):
        return None, validation_error_response(
            [
                field_error(
                    "assertion_id",
                    f"invalid assertion_id type {type(assertion_id).__name__!r}",
                    code="invalid_assertion_id",
                )
            ]
        )
    raw = assertion_id.strip()
    if not raw:
        return None, {"error": "assertion_id is required"}
    for prefix in ("assertion:", "a:"):
        if raw.startswith(prefix):
            raw = raw[len(prefix) :].strip()
            break
    if raw.isdigit():
        try:
            resolved = int(raw)
        except ValueError:
            return None, _invalid_assertion_id_response(assertion_id)
        if _assertion_id_out_of_sqlite_range(resolved):
            return None, _invalid_assertion_id_response(
                assertion_id,
                detail=(
                    f"invalid assertion_id {assertion_id!r}; id must fit SQLite "
                    "signed 64-bit integer range"
                ),
            )
        return resolved, None
    return None, _invalid_assertion_id_response(assertion_id)


def _op_assertion_get(
    assertion_id: int | str | None = None, **_: object
) -> dict[str, Any]:
    """Read a single assertion by id.

    Used by `pipelines/predicate_extract/` for the §6.7 idempotency check
    (predicate_form IS NULL sentinel) without forcing a list-and-filter
    round trip. Returns the same shape as `_create_assertion_impl`'s
    `item` field — `predicate_form` included.
    """
    resolved_id, shape_err = _resolve_assertion_get_id(assertion_id)
    if shape_err is not None:
        return shape_err
    assert resolved_id is not None
    from ..db import cortex_conn, decode_row, query
    from ..models import AssertionItem
    from ..routes.assertions import _ASSERTION_COLS, _JSON_FIELDS

    with cortex_conn() as conn:
        rows = query(
            conn,
            f"SELECT {_ASSERTION_COLS} FROM assertions WHERE id = ?",
            (resolved_id,),
        )
    if not rows:
        return {"error": f"Assertion not found: {resolved_id}"}
    return AssertionItem(**decode_row(rows[0], _JSON_FIELDS)).model_dump(mode="json")


def _op_assertion_update(
    assertion_id: int | None = None,
    superseded_by: int | None = None,
    valid_from: str | None = None,
    valid_until: str | None = None,
    confidence: str | None = None,
    confidence_score: float | None = None,
    review_status: str | None = None,
    reviewer: str | None = None,
    reviewed_at: str | None = None,
    review_notes: str | None = None,
    evidence_uris: list[str] | str | None = None,
    reasoning_summary: str | None = None,
    predicate_form: Any = _UNSET,
    prospective_summary: str | None = None,
    events_json: str | None = None,
    resolution_status: str | None = None,
    fulfillment_assertion_id: int | None = None,
    force: bool = False,
    session_id: str | None = None,
    **extra: object,
) -> dict[str, Any]:
    dropped_keys = sorted(extra.keys())
    if assertion_id is None:
        return {"error": "assertion_id is required"}
    if isinstance(evidence_uris, str):
        evidence_uris = _coerce_evidence_uris(evidence_uris)
    body: dict[str, Any] = {
        key: val
        for key, val in [
            ("superseded_by", superseded_by),
            ("valid_from", valid_from),
            ("valid_until", valid_until),
            ("confidence", confidence),
            ("confidence_score", confidence_score),
            ("review_status", review_status),
            ("reviewer", reviewer),
            ("reviewed_at", reviewed_at),
            ("review_notes", review_notes),
            ("evidence_uris", evidence_uris),
            ("reasoning_summary", reasoning_summary),
            ("prospective_summary", prospective_summary),
            ("events_json", events_json),
            ("resolution_status", resolution_status),
            ("fulfillment_assertion_id", fulfillment_assertion_id),
        ]
        if val is not None
    }
    # predicate_form: sentinel-default lets clear-to-null pass through.
    # When the agent sends {"predicate_form": null}, json-decode gives
    # predicate_form=None, distinct from "key omitted" (predicate_form=_UNSET).
    if predicate_form is not _UNSET:
        body["predicate_form"] = predicate_form  # may be None to clear
    if not body:
        return _attach_dropped_key_warnings(
            {"error": "No fields to update"},
            dropped_keys,
        )
    if force:
        body["force"] = True
    result = _update_assertion_impl(assertion_id, body)
    if "error" not in result:
        logger.info("cortex assertion_update: %d", assertion_id)
        record_kwargs: dict[str, Any] = {"assertion_id": assertion_id}
        if predicate_form is not _UNSET:
            record_kwargs["predicate_form_new"] = predicate_form
        record("mcp.cortex.assertion.updated", **record_kwargs)
        _emit_predicate_form_normalize_events(
            assertion_id=assertion_id,
            normalize_payload=result.get("predicate_form_normalize"),
            session_id=session_id,
        )
    return _attach_dropped_key_warnings(result, dropped_keys)


def _op_supersede(
    old_assertion_id: int | None = None,
    entity_id: str | None = None,
    claim: str | None = None,
    confidence: str | None = None,
    evidence: str | None = None,
    evidence_uris: list[str] | None = None,
    valid_from: str | None = None,
    derivation_type: str | None = None,
    reasoning_summary: str | None = None,
    seeded_by: str | None = None,
    chunk_id: str | None = None,
    confidence_score: float | None = None,
    session_id: str | None = None,
    agent: str | None = None,
    acknowledge_audit_gaps: list[str] | None = None,
    force: bool = False,
    attributes: dict | None = None,
    predicate_form: Any = _UNSET,
    revision_type: str | None = None,
    **extra: object,
) -> dict[str, Any]:
    dropped_keys = sorted(extra.keys())
    missing = collect_missing_required(
        {
            "old_assertion_id": old_assertion_id,
            "entity_id": entity_id,
            "claim": claim,
            "confidence": confidence,
            "evidence": evidence,
        }
    )
    if missing:
        return _attach_dropped_key_warnings(
            validation_error_response(missing),
            dropped_keys,
            op_name="supersede",
            accepted_keys=_SUPERSEDE_ACCEPTED_KEYS,
        )
    body: dict[str, Any] = {
        "old_assertion_id": old_assertion_id,
        "entity_id": entity_id,
        "claim": claim,
        "confidence": confidence,
        "evidence": evidence,
        "session_id": session_id,
        "agent": agent,
    }
    # Only include optional fields when explicitly provided — absent fields are
    # inherited from the superseded assertion at the route layer (model_fields_set
    # carryover).  This keeps the "simple rephrase" case ergonomic while allowing
    # callers to override or intentionally null-drop structured provenance fields.
    for key, val in [
        ("evidence_uris", evidence_uris),
        ("valid_from", valid_from),
        ("derivation_type", derivation_type),
        ("reasoning_summary", reasoning_summary),
        ("seeded_by", seeded_by),
        ("chunk_id", chunk_id),
        ("confidence_score", confidence_score),
    ]:
        if val is not None:
            body[key] = val
    if acknowledge_audit_gaps is not None:
        body["acknowledge_audit_gaps"] = acknowledge_audit_gaps
    # Omitted attributes stay off the body. The route inherits omitted fields
    # from the prior row; stuffing None here would clear that carryover.
    if attributes is not None:
        body["attributes"] = attributes
    if predicate_form is not _UNSET:
        body["predicate_form"] = predicate_form
    if revision_type is not None:
        body["revision_type"] = revision_type
    if force:
        body["force"] = True
    projection_tag = None
    if seeded_by is not None:
        body["seeded_by"], projection_tag = _project_seeded_by(seeded_by)
    result = _supersede_assertion_impl(body)
    if "error" not in result:
        if seeded_by is not None:
            result["seeded_by_input"] = seeded_by
            result["seeded_by"] = body["seeded_by"]
            result["seeded_by_projection"] = projection_tag
        new_id = result.get("new", {}).get("id")
        logger.info("cortex supersede: %d -> %s", old_assertion_id, new_id)
        record(
            "mcp.cortex.assertion.superseded",
            old_id=old_assertion_id,
            new_id=new_id,
        )
        _emit_predicate_form_normalize_events(
            assertion_id=new_id,
            normalize_payload=result.get("predicate_form_normalize"),
            session_id=session_id,
        )
        audit_warnings = [
            w
            for w in (result.get("validation_warnings") or [])
            if w.get("category") != "dispatch"
        ]
        if audit_warnings:
            result["_next"] = (
                "auditor-validatability warnings present on superseded assertion — "
                "review and fix or pass acknowledge_audit_gaps=[...] to suppress "
                "(see agent_skill:auditor-validatable-confidence)"
            )
    return _attach_dropped_key_warnings(
        result,
        dropped_keys,
        op_name="supersede",
        accepted_keys=_SUPERSEDE_ACCEPTED_KEYS,
    )


__all__ = ["_op_assertion_get", "_op_assertion_update", "_op_supersede"]
