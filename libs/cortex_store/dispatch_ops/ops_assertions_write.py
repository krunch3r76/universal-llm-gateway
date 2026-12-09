"""Assertion write ops — assert, observe, friction, friction_close.

Split from ops_assertions.py to keep individual modules under SLOC budget per
[quality]. The umbrella ops_assertions module re-exports these names so the
dispatcher import surface stays backward-compatible.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException
from universal_logging import get_logger

from ..belief_guard import take_staged_candidate_recall
from ..db import cortex_conn
from ..entity_aliases import resolve_entity_reference
from ..routes.assertions import _create_assertion_impl
from ..write_discipline_nudge import attach_write_discipline, build_assert_nudge
from ._assertions_shared import (
    _emit_predicate_form_normalize_events,
    _project_seeded_by,
)
from ._friction_close_impl import (
    _RESOLUTION_KIND_CATALOG,
    close_friction_assertion,
    validate_resolution_kind,
)
from ._related_edges import prepare_related_edges, write_related_edges
from ._shared import (
    _DEFAULT_USER_ENTITY,
    _VALID_CONFIDENCE,
    record,
)
from ._write_validation import (
    collect_missing_required,
    field_error,
    is_missing,
    validation_error_response,
)
from .ops_assertions_friction import _op_friction

logger = get_logger("cortex-api.dispatch_ops.assertions")


def _op_friction_close(
    assertion_id: int | None = None,
    resolution_kind: str | None = None,
    agent: str | None = None,
    session_id: str | None = None,
    evidence: str | None = None,
    resolution_note: str | None = None,
    changed_paths: list[str] | None = None,
    **_: object,
) -> dict[str, Any]:
    """Close an open friction by superseding it with a confirmed resolution row."""
    resolution_accepted = [form for form, _ in _RESOLUTION_KIND_CATALOG]
    missing = collect_missing_required(
        {"assertion_id": assertion_id, "resolution_kind": resolution_kind},
        message_for={
            "assertion_id": "assertion_id required for friction_close",
            "resolution_kind": "resolution_kind required for friction_close",
        },
        enum_accepted={"resolution_kind": resolution_accepted},
    )
    if missing:
        return validation_error_response(missing)
    assert resolution_kind is not None
    kind_err = validate_resolution_kind(resolution_kind)
    if kind_err:
        return {"error": kind_err}

    if not is_missing(resolution_note):
        note = str(resolution_note)
        if "Verified:" not in note and "unverified:" not in note:
            return validation_error_response(
                [
                    field_error(
                        "resolution_note",
                        "resolution_note must include Verified: or unverified: (K42 change record)",
                    )
                ]
            )

    return close_friction_assertion(
        assertion_id,
        resolution_kind,
        agent=agent or "unknown",
        session_id=session_id or "friction-close",
        evidence=evidence,
        resolution_note=resolution_note,
        changed_paths=changed_paths,
    )


def _op_assert(
    entity_id: str | None = None,
    claim: str | None = None,
    confidence: str | None = None,
    evidence: str | None = None,
    evidence_uris: list[str] | str | None = None,
    seeded_by: str | None = None,
    derivation_type: str | None = None,
    confidence_score: float | None = None,
    observed_at: str | None = None,
    valid_from: str | None = None,
    chunk_id: str | None = None,
    reasoning_summary: str | None = None,
    prospective_summary: str | None = None,
    events_json: str | None = None,
    artifact_uri: str | None = None,
    artifact_storage: str | None = None,
    predicate_form: str | None = None,
    force: bool = False,
    supersedes_id: int | None = None,
    acknowledge_audit_gaps: list[str] | None = None,
    dry_run: bool = False,
    attributes: dict[str, Any] | None = None,
    resolve_aliases: bool = True,
    raw_id: bool = False,
    session_id: str | None = None,
    related: list[dict[str, Any]] | None = None,
    agent: str | None = None,
    resolution_status: str | None = None,
    fulfillment_assertion_id: int | None = None,
    **_: object,
) -> dict[str, Any]:
    missing = collect_missing_required(
        {
            "entity_id": entity_id,
            "claim": claim,
            "confidence": confidence,
            "evidence": evidence,
        }
    )
    if missing:
        return validation_error_response(missing)
    assert entity_id is not None
    write_nudge = None
    staged_recall = None
    with cortex_conn() as conn:
        try:
            resolved = resolve_entity_reference(
                conn,
                entity_id,
                resolve_aliases=resolve_aliases,
                raw_id=raw_id,
                label="entity",
            )
        except HTTPException as exc:
            return {"error": exc.detail, "status_code": exc.status_code}
        canonical_entity_id = resolved.entity_id if not raw_id else entity_id
        try:
            write_nudge = build_assert_nudge(
                conn,
                canonical_entity_id,
                claim,
                confidence or "believed",
                predicate_form=predicate_form,
            )
        except Exception:  # noqa: BLE001 — advisory nudge must never block the write
            logger.warning(
                "build_assert_nudge failed for %s — proceeding without advisory",
                canonical_entity_id,
                exc_info=True,
            )
            write_nudge = None
        if isinstance(claim, str):
            staged_recall = take_staged_candidate_recall(canonical_entity_id, claim)
    entity_id = canonical_entity_id
    assert confidence is not None
    if confidence not in _VALID_CONFIDENCE:
        return {
            "error": f"Invalid confidence {confidence!r}. "
            f"Must be one of: {sorted(_VALID_CONFIDENCE)}"
        }
    prepared_related = None
    edge_agent: str | None = None
    if related is not None:
        from agent_seat.session_id import agent_slug_from_session_id

        explicit_agent = str(agent).strip() if agent and str(agent).strip() else None
        edge_agent = (
            explicit_agent
            if explicit_agent
            else (
                str(seeded_by).strip()
                if seeded_by and str(seeded_by).strip()
                else (agent_slug_from_session_id(session_id) if session_id else None)
            )
        )
        with cortex_conn() as conn:
            prepared_related, rel_err = prepare_related_edges(
                conn,
                related,
                session_id=session_id,
                agent=edge_agent,
            )
        if rel_err is not None:
            return rel_err
    body: dict[str, Any] = {
        "entity_id": entity_id,
        "claim": claim,
        "confidence": confidence,
        "evidence": evidence,
    }
    if evidence_uris:
        if isinstance(evidence_uris, str):
            evidence_uris = [evidence_uris]
        body["evidence_uris"] = [str(u) for u in evidence_uris]
    if observed_at is None:
        observed_at = datetime.now(UTC).isoformat()
    for key, val in [
        ("seeded_by", seeded_by),
        ("derivation_type", derivation_type),
        ("confidence_score", confidence_score),
        ("observed_at", observed_at),
        ("valid_from", valid_from),
        ("chunk_id", chunk_id),
        ("reasoning_summary", reasoning_summary),
        ("prospective_summary", prospective_summary),
        ("events_json", events_json),
        ("artifact_uri", artifact_uri),
        ("artifact_storage", artifact_storage),
        ("predicate_form", predicate_form),
        ("resolution_status", resolution_status),
        ("fulfillment_assertion_id", fulfillment_assertion_id),
    ]:
        if val is not None:
            body[key] = val
    if force:
        body["force"] = True
    if supersedes_id is not None:
        body["supersedes_id"] = supersedes_id
    if acknowledge_audit_gaps is not None:
        body["acknowledge_audit_gaps"] = acknowledge_audit_gaps
    if dry_run:
        body["dry_run"] = True
    if attributes is not None:
        body["attributes"] = attributes
    if derivation_type is None or confidence_score is None:
        logger.warning(
            "cortex assert: missing derivation_type=%s or confidence_score=%s — "
            "these will become mandatory in a future version",
            derivation_type,
            confidence_score,
        )
    projection_tag = None
    if seeded_by is not None:
        body["seeded_by"], projection_tag = _project_seeded_by(seeded_by)
    result = _create_assertion_impl(body, candidate_recall=staged_recall)
    if "error" not in result:
        if seeded_by is not None:
            result["seeded_by_input"] = seeded_by
            result["seeded_by"] = body["seeded_by"]
            result["seeded_by_projection"] = projection_tag
        if result.get("dry_run"):
            if prepared_related is not None:
                result["related_preview"] = [
                    {
                        "to_node": p.to_node,
                        "edge_type": p.edge_type,
                        "strength": p.strength,
                        "context": p.context,
                    }
                    for p in prepared_related
                ]
            if write_nudge is not None:
                attach_write_discipline(result, write_nudge)
            return result
        logger.info("cortex assert: %s — %s (%s)", entity_id, claim[:60], confidence)
        record(
            "mcp.cortex.assertion.seeded", entity_id=entity_id, confidence=confidence
        )
        _emit_predicate_form_normalize_events(
            assertion_id=(result.get("item") or {}).get("id"),
            normalize_payload=result.get("predicate_form_normalize"),
            session_id=session_id,
        )
        if prepared_related:
            assert session_id is not None and edge_agent is not None
            result.update(
                write_related_edges(
                    int(result["item"]["id"]),
                    prepared_related,
                    session_id=session_id,
                    agent=edge_agent,
                    seeded_by=seeded_by or edge_agent,
                )
            )
        if result.get("validation_warnings"):
            warnings = result["validation_warnings"]
            # category field on each warning is the canonical discriminator.
            # Legacy warnings (pre-category field) default to staging via the
            # ValidationDiagnostic dataclass default; raw dicts that omit
            # category are treated as staging here too for safety.
            has_staging = any(
                w.get("category", "staging") == "staging" for w in warnings
            )
            has_auditor = any(w.get("category") == "auditor" for w in warnings)
            hints = []
            if has_staging:
                aid = (result.get("item") or {}).get("id")
                staging_fields = [
                    w["field"]
                    for w in warnings
                    if w.get("category", "staging") == "staging" and w.get("field")
                ]
                field = staging_fields[0] if staging_fields else "reasoning_summary"
                hints.append(
                    "assertion routed to staging — graduate via "
                    f"assertion_update(assertion_id={aid}, {field}=...)"
                )
            if has_auditor:
                hints.append(
                    "auditor-validatability warnings present — review and fix or pass "
                    "acknowledge_audit_gaps=[...] to suppress (see agent_skill:auditor-validatable-confidence)"
                )
            if hints:
                result["_next"] = "; ".join(hints)
        if write_nudge:
            attach_write_discipline(result, write_nudge)
    return result


def _op_observe(
    entity_id: str | None = None,
    claim: str | None = None,
    confidence: str = "believed",
    agent: str | None = None,
    evidence: str | None = None,
    **_: object,
) -> dict[str, Any]:
    if not entity_id:
        entity_id = _DEFAULT_USER_ENTITY
    if not entity_id:
        return {
            "error": "entity_id is required (set CORTEX_DEFAULT_USER_ENTITY env var for a default)"
        }
    if not claim:
        return {"error": "claim is required"}
    if confidence not in _VALID_CONFIDENCE:
        return {
            "error": f"Invalid confidence {confidence!r}. "
            f"Must be one of: {sorted(_VALID_CONFIDENCE)}"
        }
    body: dict[str, Any] = {
        "entity_id": entity_id,
        "claim": claim,
        "confidence": confidence,
        "evidence": evidence or "Agent observation during session",
        "derivation_type": "agent_observation",
        "observed_at": datetime.now(UTC).isoformat(),
        "confidence_score": 0.8 if confidence == "believed" else 0.6,
    }
    if agent:
        body["seeded_by"] = agent
    result = _create_assertion_impl(body)
    if "error" not in result:
        logger.info(
            "cortex observe: %s — %s (%s, by %s)",
            entity_id,
            claim[:60],
            confidence,
            agent or "unknown",
        )
        record(
            "mcp.cortex.observation.seeded",
            entity_id=entity_id,
            confidence=confidence,
            agent=agent,
        )
    return result


__all__ = ["_op_assert", "_op_friction", "_op_friction_close", "_op_observe"]
