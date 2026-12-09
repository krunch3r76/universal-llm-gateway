"""PATCH /assertions/{id} — update metadata (supersession, confidence,
review status, predicate writeback)."""

from __future__ import annotations

import datetime as dt
from typing import Any

from fastapi import HTTPException, status
from openapi_mcp.binding import x_mcp
from pydantic import ValidationError

from ...assertion_quality import ValidationResult, validate_assertion
from ...db import WRITE_LOCK, cortex_conn, decode_row, json_encode, query
from ...enrichment import reindex_assertion_fts
from ...models import (
    AssertionCreate,
    AssertionItem,
    AssertionUpdate,
    AssertionUpdateResponse,
)
from ...status_trait_write import materialize_graduated_lifecycle
from ...transcript_evidence_validate import (
    http_detail_from_transcript_error,
    validate_transcript_evidence_uris,
)
from ...transcript_turn_resolve import TranscriptResolveError
from ._shared import (
    _ASSERTION_COLS,
    _JSON_FIELDS,
    _VALID_CONFIDENCE,
    _VALID_REVIEW_STATUS,
    _build_predicate_form_normalize,
    _embed_assertion_background,
    _flag_predicate_normalize_review,
    _normalize_predicate_form_for_write,
    _payload_validation_exception,
    logger,
    router,
)
from ._update_guards import (
    guard_predicate_class_change,
    guard_valid_from_fill_only,
    preserve_seeded_ledger,
)

_PATCHABLE_COLS = (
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
    "resolution_status",
    "fulfillment_assertion_id",
    "prospective_summary",
    "events_json",
)

# Columns in _PATCHABLE_COLS stored as JSON TEXT; the SET value must be encoded
# on the way in so decode_row's _JSON_FIELDS round-trip stays symmetric.
_PATCHABLE_JSON_COLS = frozenset({"evidence_uris"})

# Patch keys that trigger staged-row quality re-evaluation (validate_assertion inputs).
_QUALITY_REEVAL_PATCH_FIELDS = frozenset(
    {"reasoning_summary", "evidence_uris", "valid_from", "confidence_score"}
)

_SYSTEM_GRADUATION_REVIEWER = "system:staging-graduation"
_SYSTEM_GRADUATION_NOTES = (
    "Auto-graduated to committed after assertion_update quality re-evaluation."
)


def _explicit_review_status_in_patch(body: AssertionUpdate | dict[str, Any]) -> bool:
    if isinstance(body, dict):
        return "review_status" in body
    return "review_status" in body.model_fields_set


def _synthetic_create_from_row(merged: dict[str, object]) -> AssertionCreate:
    return AssertionCreate.model_validate(
        {
            "entity_id": merged["entity_id"],
            "claim": merged["claim"],
            "confidence": merged["confidence"],
            "evidence": merged["evidence"],
            "derivation_type": merged.get("derivation_type") or "inference",
            "chunk_id": merged.get("chunk_id"),
            "evidence_uris": merged.get("evidence_uris"),
            "valid_from": merged.get("valid_from"),
            "observed_at": merged.get("observed_at"),
            "reasoning_summary": merged.get("reasoning_summary"),
            "confidence_score": merged.get("confidence_score"),
            "attributes": merged.get("attributes"),
        }
    )


def _staging_graduation_next_hint(
    assertion_id: int,
    validation: ValidationResult,
    *,
    merged: dict[str, object] | None = None,
) -> str:
    fields: list[str] = []
    for d in validation.hard_reject:
        if d.field not in fields:
            fields.append(d.field)
    for d in validation.warnings:
        if d.field not in fields:
            fields.append(d.field)
    if fields:
        primary = fields[0]
    elif merged and merged.get("reasoning_summary"):
        # R7-only (score < 0.7) with reasoning already present — name a patchable field.
        primary = "evidence_uris"
    else:
        primary = "reasoning_summary"
    return (
        f"assertion still staged — graduate via "
        f"assertion_update(assertion_id={assertion_id}, {primary}=...)"
    )


def _validation_error_graduation_hint(assertion_id: int, exc: ValidationError) -> str:
    loc = exc.errors()[0].get("loc", ()) if exc.errors() else ()
    field = str(loc[0]) if loc else "reasoning_summary"
    return (
        f"assertion still staged — graduate via "
        f"assertion_update(assertion_id={assertion_id}, {field}=...)"
    )


def _apply_assertion_update(
    assertion_id: int,
    body: AssertionUpdate | dict[str, Any],
    *,
    graduation_hint_out: list[str] | None = None,
) -> AssertionUpdateResponse:
    """Core PATCH handler; ``graduation_hint_out`` is dispatch-only (not on HTTP route).

    Idempotency guard on superseded_by: when superseded_by is being set and
    the target row's superseded_by is already non-null, the PATCH returns
    409 Conflict; the lineage pointer is preserved. Pass force=true to
    widen the SQL CAS and overwrite a known-existing supersedence chain.
    See decision:cortex-api-write-serialization / assertion 9956 for the
    WRITE_LOCK-vs-SQL-CAS doctrine and friction 9825 for the C1 trigger.
    """
    with cortex_conn() as conn:
        existing = query(
            conn,
            "SELECT id, entity_id, claim, predicate_form, raw_predicate_form, "
            "valid_from FROM assertions WHERE id = ?",
            (assertion_id,),
        )
        if not existing:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Assertion not found: {assertion_id}",
            )

        if isinstance(body, dict):
            superseded_by = body.get("superseded_by")
            review_status = body.get("review_status")
            force = bool(body.get("force", False))
        else:
            superseded_by = body.superseded_by
            review_status = body.review_status
            force = bool(getattr(body, "force", False))
        if superseded_by is not None:
            target = query(
                conn, "SELECT id FROM assertions WHERE id = ?", (superseded_by,)
            )
            if not target:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Superseding assertion not found: {superseded_by}",
                )

        if review_status is not None and review_status not in _VALID_REVIEW_STATUS:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid review_status: {review_status!r}. "
                f"Must be one of {sorted(_VALID_REVIEW_STATUS)}",
            )

        confidence = (
            body.get("confidence")
            if isinstance(body, dict)
            else getattr(body, "confidence", None)
        )
        if confidence is not None and confidence not in _VALID_CONFIDENCE:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid confidence: {confidence!r}. "
                f"Must be one of {sorted(_VALID_CONFIDENCE)}",
            )

        old_predicate_form = existing[0].get("predicate_form")

        update_map: dict[str, object] = {}
        # predicate_form_explicitly_set: True when the caller explicitly
        # included predicate_form in the request (even as null = clearing intent).
        predicate_form_explicitly_set = False
        enrichment_fields_updated = False
        if isinstance(body, dict):
            for k in _PATCHABLE_COLS:
                if k in body and body[k] is not None:
                    update_map[k] = body[k]
                    if k in ("prospective_summary", "events_json"):
                        enrichment_fields_updated = True
            # predicate_form: explicit null in dict → clear the field
            if "predicate_form" in body:
                update_map["predicate_form"] = body["predicate_form"]
                predicate_form_explicitly_set = True
        else:
            for k in _PATCHABLE_COLS:
                val = getattr(body, k)
                if val is not None:
                    update_map[k] = val
                    if k in ("prospective_summary", "events_json"):
                        enrichment_fields_updated = True
            # predicate_form: use model_fields_set to detect explicit null (clearing)
            if "predicate_form" in body.model_fields_set:
                update_map["predicate_form"] = body.predicate_form
                predicate_form_explicitly_set = True
        incoming_predicate_form = update_map.get("predicate_form")
        guard_valid_from_fill_only(
            assertion_id=assertion_id,
            stored_valid_from=existing[0].get("valid_from"),
            incoming_valid_from=(
                str(update_map["valid_from"]) if update_map.get("valid_from") else None
            ),
            force=force,
        )
        guard_predicate_class_change(
            assertion_id=assertion_id,
            stored_predicate_form=old_predicate_form,
            incoming_predicate_form=(
                str(incoming_predicate_form) if incoming_predicate_form else None
            ),
            force=force,
        )

        # v1.3 Q5: normalize predicate_form before UPDATE.
        # Q5.4 always-re-normalize — runs even when value looks canonical.
        # Outside WRITE_LOCK (DBEntityResolver reads entities.id, no writes).
        normalize_result: dict | None = None
        predicate_form_in_for_event: str | None = None
        if (
            predicate_form_explicitly_set
            and update_map.get("predicate_form") is not None
        ):
            entity_id_for_norm = str(existing[0].get("entity_id") or "")
            claim_for_norm = str(existing[0].get("claim") or "")
            predicate_form_in_for_event = str(update_map["predicate_form"])
            canonical, normalize_result = _normalize_predicate_form_for_write(
                entity_id_for_norm,
                predicate_form_in_for_event,
                claim_for_norm,
                conn,
            )
            update_map["predicate_form"] = canonical
            update_map["raw_predicate_form"] = normalize_result.get(
                "raw_predicate_form"
            )
            update_map["normalization_decision"] = normalize_result.get(
                "normalization_decision"
            )
            update_map["candidate_set_fingerprint"] = normalize_result.get(
                "candidate_set_fingerprint"
            )
            update_map["normalizer_version"] = normalize_result.get(
                "normalizer_version"
            )
            preserve_seeded_ledger(
                update_map,
                stored_raw_predicate_form=existing[0].get("raw_predicate_form"),
            )

        if not update_map:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="No updatable fields provided",
            )

        if "evidence_uris" in update_map:
            try:
                validate_transcript_evidence_uris(
                    update_map.get("evidence_uris")  # type: ignore[arg-type]
                )
            except TranscriptResolveError as exc:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=http_detail_from_transcript_error(exc),
                ) from exc

        now = dt.datetime.now(tz=dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        staging_graduation_hint: str | None = None
        if not _explicit_review_status_in_patch(
            body
        ) and _QUALITY_REEVAL_PATCH_FIELDS.intersection(update_map):
            full_rows = query(
                conn,
                f"SELECT {_ASSERTION_COLS} FROM assertions WHERE id = ?",
                (assertion_id,),
            )
            merged_row = decode_row(full_rows[0], _JSON_FIELDS)
            if merged_row.get("review_status") == "staged":
                merged = {**merged_row, **update_map}
                try:
                    synthetic = _synthetic_create_from_row(merged)
                except ValidationError as exc:
                    staging_graduation_hint = _validation_error_graduation_hint(
                        assertion_id, exc
                    )
                else:
                    validation = validate_assertion(synthetic)
                    update_map["quality_score"] = validation.quality_score
                    if not validation.rejected and not validation.route_to_staging:
                        update_map["review_status"] = "committed"
                        update_map["reviewer"] = _SYSTEM_GRADUATION_REVIEWER
                        update_map["reviewed_at"] = now
                        update_map["review_notes"] = _SYSTEM_GRADUATION_NOTES
                    else:
                        staging_graduation_hint = _staging_graduation_next_hint(
                            assertion_id, validation, merged=merged
                        )

        sets: list[str] = []
        params: list[object] = []
        for col, val in update_map.items():
            sets.append(f"{col} = ?")
            params.append(json_encode(val) if col in _PATCHABLE_JSON_COLS else val)
        sets.append("updated_at = ?")
        params.append(now)
        params.append(assertion_id)

        # Atomic compare-and-swap when setting superseded_by: by tightening
        # the WHERE clause to require `superseded_by IS NULL`, two
        # concurrent writers cannot both clobber the lineage pointer — the
        # second update finds 0 rows and we surface a 409. The
        # `force=True` escape hatch widens the WHERE to permit
        # known-intentional chain rewrites. See
        # todo:cortex-superseded-by-overwrite-guards / friction 9825.
        where_clause = "WHERE id = ?"
        if superseded_by is not None and not force:
            where_clause += " AND superseded_by IS NULL"

        with WRITE_LOCK:
            cur = conn.execute(
                f"UPDATE assertions SET {', '.join(sets)} {where_clause}",
                tuple(params),
            )
            if cur.rowcount == 0 and superseded_by is not None and not force:
                conflict_rows = query(
                    conn,
                    "SELECT superseded_by FROM assertions WHERE id = ?",
                    (assertion_id,),
                )
                # Empty conflict_rows ⇒ row was deleted between the
                # pre-WRITE_LOCK 404 check and the CAS UPDATE. Surface 404,
                # not 409 — force=true would not recover a vanished row.
                if not conflict_rows:
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail=(
                            f"Assertion {assertion_id} no longer exists "
                            f"(deleted concurrently)"
                        ),
                    )
                existing_superseded_by = conflict_rows[0].get("superseded_by")
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        f"Assertion {assertion_id} is already superseded by "
                        f"{existing_superseded_by}; pass force=true to override"
                    ),
                )

            # Q5.2=(c): flag if normalize found review-worthy form.
            if normalize_result and normalize_result.get("requires_human_review"):
                _flag_predicate_normalize_review(conn, assertion_id, normalize_result)
            if update_map.get("review_status") == "committed":
                entity_id = str(existing[0].get("entity_id") or "")
                if entity_id:
                    materialize_graduated_lifecycle(conn, entity_id)
            conn.commit()

        if predicate_form_explicitly_set:
            new_predicate_form = (
                body.get("predicate_form")
                if isinstance(body, dict)
                else body.predicate_form
            )
            logger.info(
                "cortex assertion_update predicate_form delta: id=%d old=%r new=%r",
                assertion_id,
                old_predicate_form,
                new_predicate_form,
            )

        if enrichment_fields_updated:
            reindex_assertion_fts(assertion_id)

        rows = query(
            conn,
            f"SELECT {_ASSERTION_COLS} FROM assertions WHERE id = ?",
            (assertion_id,),
        )
        if enrichment_fields_updated:
            row_dict = decode_row(rows[0], _JSON_FIELDS)
            _embed_assertion_background(assertion_id, row_dict)

    item = AssertionItem(**decode_row(rows[0], _JSON_FIELDS))
    predicate_form_normalize_out = None
    if normalize_result is not None and predicate_form_in_for_event is not None:
        predicate_form_normalize_out = _build_predicate_form_normalize(
            predicate_form_in_for_event, normalize_result
        )
    if staging_graduation_hint and graduation_hint_out is not None:
        graduation_hint_out.append(staging_graduation_hint)
    return AssertionUpdateResponse(
        item=item,
        predicate_form_normalize=predicate_form_normalize_out,
    )


@router.patch(
    "/{assertion_id}",
    response_model=AssertionUpdateResponse,
    openapi_extra=x_mcp("assertion_update"),
)
def update_assertion(
    assertion_id: int, body: AssertionUpdate | dict[str, Any]
) -> AssertionUpdateResponse:
    """Update assertion metadata — supersession, confidence, review status.

    Idempotency guard on superseded_by: when superseded_by is being set and
    the target row's superseded_by is already non-null, the PATCH returns
    409 Conflict; the lineage pointer is preserved. Pass force=true to
    widen the SQL CAS and overwrite a known-existing supersedence chain.
    See decision:cortex-api-write-serialization / assertion 9956 for the
    WRITE_LOCK-vs-SQL-CAS doctrine and friction 9825 for the C1 trigger.
    """
    return _apply_assertion_update(assertion_id, body)


def _update_assertion_impl(
    assertion_id: int, payload: dict[str, object]
) -> dict[str, object]:
    try:
        body = AssertionUpdate.model_validate(payload)
    except ValidationError as exc:
        raise _payload_validation_exception(exc) from exc
    graduation_hints: list[str] = []
    result = _apply_assertion_update(
        assertion_id, body, graduation_hint_out=graduation_hints
    )
    # Flatten envelope at the impl boundary: dispatch_ops and existing
    # consumers read flat AssertionItem fields (id, claim, superseded_by,
    # …). The HTTP route exposes the envelope; the impl preserves the
    # flat shape with an additive sibling key. Q5.5 / dispatch packet
    # `cortex://notes/system/threads/cortex-api-event-emission-surface-dispatch.md`.
    item_dump = result.item.model_dump(mode="json")
    if result.predicate_form_normalize is not None:
        item_dump["predicate_form_normalize"] = (
            result.predicate_form_normalize.model_dump(mode="json", by_alias=True)
        )
    if graduation_hints:
        item_dump["_next"] = graduation_hints[0]
    return item_dump


__all__ = ["_update_assertion_impl", "update_assertion"]
